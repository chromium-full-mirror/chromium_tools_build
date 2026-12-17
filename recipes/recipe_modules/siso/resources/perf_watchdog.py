#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Out-of-process Linux perf watchdog wrapper for Siso builds.

Wraps the build command (outside /usr/bin/time so perf and gzip are excluded
from child rusage totals), monitors Siso's CPU and kernel-time usage via
/proc/<pid>/stat, and captures a single bounded system-wide
`perf record -a -e cpu-clock` sample when Siso hits a sustained kernel-heavy
stall (or unconditionally in "always" mode).
After the build exits, it gzips perf.data and /proc/kallsyms and writes
siso_perf_meta.txt for offline symbolization without running `perf script` on
the bot.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import gzip
import hashlib
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

RAW_PERF_NAME = 'siso_perf.data'
PERF_DATA_GZ_NAME = 'siso_perf.data.gz'
KALLSYMS_GZ_NAME = 'siso_perf_kallsyms.txt.gz'
META_NAME = 'siso_perf_meta.txt'

_STALE_ARTIFACTS = (
  RAW_PERF_NAME,
  PERF_DATA_GZ_NAME,
  KALLSYMS_GZ_NAME,
  META_NAME,
)

_COPY_CHUNK_BYTES = 1024 * 1024
_VERSION_MAX_BYTES = 4096
_STDERR_TAIL_BYTES = 4096


@dataclass(frozen=True)
class PerfEnv:
  """Verified perf binary, version banner, and kernel sysctl state."""

  perf_bin: str
  version: str
  paranoid: int | None
  kptr_restrict: int | None


@dataclass(frozen=True)
class CaptureContext:
  """Metadata captured when triggering and stopping a perf recording."""

  mode: str
  trigger: str
  freq: int
  duration_sec: int
  trigger_utc: str = ''
  stopped_early: bool = False
  perf_record_rc: int | None = None
  perf_record_stderr: str = ''
  target_bin: str | None = None
  target_pid: int | None = None
  target_exe: str | None = None


def _log(msg: str) -> None:
  sys.stderr.write(f'perf_watchdog: {msg}\n')
  sys.stderr.flush()


def cleanup_stale_artifacts(out_dir: str) -> None:
  """Removes stale perf artifacts from out_dir before a new Siso step."""
  for name in _STALE_ARTIFACTS:
    path = os.path.join(out_dir, name)
    try:
      os.unlink(path)
    except FileNotFoundError:
      pass
    except OSError as exc:
      _log(f'warning: could not remove stale {path}: {exc}')


def parse_proc_stat_ticks(stat_text: str) -> tuple[int, int]:
  """Extracts (utime, stime) clock ticks from /proc/<pid>/stat text."""
  rparen = stat_text.rfind(')')
  if rparen < 0:
    raise ValueError(f'malformed /proc stat line: {stat_text!r}')
  fields = stat_text[rparen + 2 :].split()
  if len(fields) < 13:
    raise ValueError(f'truncated /proc stat line: {stat_text!r}')
  # Field 3 (state) is fields[0]; fields 14 (utime) and 15 (stime) are 11, 12.
  return int(fields[11]), int(fields[12])


def _read_comm(pid: int, proc_root: str) -> str | None:
  path = os.path.join(proc_root, str(pid), 'comm')
  try:
    with open(path, 'r', encoding='utf-8') as f:
      return f.read().strip()
  except OSError:
    return None


def _child_pids_from_proc_children(
  pid: int, proc_root: str
) -> tuple[list[int], bool]:
  """Returns (child_pids, saw_children_file) from task/*/children."""
  task_dir = os.path.join(proc_root, str(pid), 'task')
  try:
    tids = os.listdir(task_dir)
  except OSError:
    return [], False

  children: list[int] = []
  saw_file = False
  for tid in tids:
    children_path = os.path.join(task_dir, tid, 'children')
    try:
      with open(children_path, 'r', encoding='utf-8') as f:
        saw_file = True
        for tok in f.read().split():
          try:
            children.append(int(tok))
          except ValueError:
            pass
    except OSError:
      continue
  return children, saw_file


def _child_pids_from_proc_scan(parent_pid: int, proc_root: str) -> list[int]:
  """Fallback child discovery by scanning ppid in /proc/<pid>/stat."""
  children: list[int] = []
  try:
    entries = os.listdir(proc_root)
  except OSError:
    return children
  for name in entries:
    if not name.isdigit():
      continue
    stat_path = os.path.join(proc_root, name, 'stat')
    try:
      with open(stat_path, 'r', encoding='utf-8') as f:
        text = f.read()
      rparen = text.rfind(')')
      if rparen < 0:
        continue
      fields = text[rparen + 2 :].split()
      if len(fields) >= 2 and int(fields[1]) == parent_pid:
        children.append(int(name))
    except (OSError, ValueError):
      continue
  return children


def find_target_pid(
  root_pid: int,
  target_comm: str = 'siso',
  proc_root: str = '/proc',
  max_depth: int = 4,
) -> int | None:
  """Locates target_comm at root_pid or among its descendant processes."""
  visited: set[int] = set()
  queue: deque[tuple[int, int]] = deque([(root_pid, 0)])
  while queue:
    pid, depth = queue.popleft()
    if pid in visited:
      continue
    visited.add(pid)
    comm = _read_comm(pid, proc_root)
    if comm == target_comm:
      return pid
    if depth >= max_depth:
      continue
    children, saw_file = _child_pids_from_proc_children(pid, proc_root)
    if not saw_file:
      children = _child_pids_from_proc_scan(pid, proc_root)
    for child_pid in children:
      if child_pid not in visited:
        queue.append((child_pid, depth + 1))
  return None


def read_sysctl_int(path: str) -> int | None:
  try:
    with open(path, 'r', encoding='utf-8') as f:
      return int(f.read().strip())
  except (OSError, ValueError):
    return None


def _first_non_empty_line(*texts: str | None) -> str | None:
  for text in texts:
    for line in (text or '').splitlines():
      stripped = line.strip()
      if stripped:
        return stripped
  return None


def check_perf_usable(
  perf_cmd: str = 'perf', proc_root: str = '/proc'
) -> tuple[PerfEnv | None, str]:
  """Verifies perf binary works for the running kernel and sysctls allow -a."""
  perf_bin = shutil.which(perf_cmd)
  if not perf_bin:
    return None, f'{perf_cmd!r} not found in PATH'

  try:
    res = subprocess.run(
      [perf_bin, '--version'],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      encoding='utf-8',
      errors='replace',
      timeout=5,
      check=False,
    )
  except (OSError, subprocess.SubprocessError) as exc:
    return None, f'failed to run {perf_bin} --version: {exc}'
  if res.returncode != 0:
    detail = (
      _first_non_empty_line(res.stderr, res.stdout) or f'exit {res.returncode}'
    )
    return None, f'{perf_bin} --version failed ({detail})'
  version = _first_non_empty_line(res.stdout, res.stderr) or 'unknown'

  paranoid_path = os.path.join(proc_root, 'sys/kernel/perf_event_paranoid')
  kptr_path = os.path.join(proc_root, 'sys/kernel/kptr_restrict')
  paranoid = read_sysctl_int(paranoid_path)
  kptr = read_sysctl_int(kptr_path)
  if paranoid is not None and paranoid > 0:
    return (
      None,
      f'kernel.perf_event_paranoid={paranoid} (need <= 0 for perf record -a)',
    )
  env = PerfEnv(
    perf_bin=perf_bin,
    version=version,
    paranoid=paranoid,
    kptr_restrict=kptr,
  )
  return (
    env,
    f'perf={perf_bin} perf_version={version!r} '
    f'perf_event_paranoid={paranoid} kptr_restrict={kptr}',
  )


def gzip_file(src_path: str, dst_path: str) -> tuple[int, int] | None:
  """Streams src_path (including procfs files) into a gzip file at dst_path.

  Returns (raw_bytes, gz_bytes), or None on error or empty input (removing any
  empty or partial output file).
  """
  raw_bytes = 0
  try:
    with open(src_path, 'rb') as src:
      with gzip.open(dst_path, 'wb', compresslevel=1) as dst:
        while True:
          chunk = src.read(_COPY_CHUNK_BYTES)
          if not chunk:
            break
          dst.write(chunk)
          raw_bytes += len(chunk)
    if raw_bytes == 0:
      _log(f'warning: {src_path} is empty; skipping {dst_path}')
      try:
        os.unlink(dst_path)
      except OSError:
        pass
      return None
    return raw_bytes, os.path.getsize(dst_path)
  except OSError as exc:
    _log(f'warning: failed to gzip {src_path}: {exc}')
    try:
      os.unlink(dst_path)
    except OSError:
      pass
    return None


def _read_target_exe(pid: int, proc_root: str) -> str | None:
  try:
    return os.readlink(os.path.join(proc_root, str(pid), 'exe'))
  except OSError:
    return None


def _sha256_file(path: str) -> str | None:
  digest = hashlib.sha256()
  try:
    with open(path, 'rb') as f:
      while True:
        chunk = f.read(_COPY_CHUNK_BYTES)
        if not chunk:
          break
        digest.update(chunk)
    return digest.hexdigest()
  except OSError as exc:
    _log(f'warning: failed to hash {path}: {exc}')
    return None


def _read_target_version(target_bin: str) -> str | None:
  try:
    res = subprocess.run(
      [target_bin, 'version', '-online=false'],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      encoding='utf-8',
      errors='replace',
      timeout=5,
      check=False,
    )
  except (OSError, subprocess.SubprocessError) as exc:
    _log(f'warning: failed to run {target_bin} version -online=false: {exc}')
    return None
  if res.returncode != 0:
    detail = (
      _first_non_empty_line(res.stderr, res.stdout) or f'exit {res.returncode}'
    )
    _log(
      f'warning: {target_bin} version -online=false exited '
      f'{res.returncode}: {detail}'
    )
    return None
  output = (res.stdout or '').strip()
  if not output:
    return None
  if len(output) > _VERSION_MAX_BYTES:
    return output[:_VERSION_MAX_BYTES] + '\n... (truncated)'
  return output


def _format_meta_text(
  perf_env: PerfEnv,
  capture: CaptureContext,
  perf_gz: tuple[int, int] | None,
  kallsyms_gz: tuple[int, int] | None,
  target_bin_realpath: str | None,
  target_sha256: str | None,
  target_version: str | None,
  postprocess_sec: float,
) -> str:
  lines = [
    f'mode: {capture.mode}',
    f'trigger: {capture.trigger}',
    f'trigger_utc: {capture.trigger_utc or "unknown"}',
    f'freq_hz: {capture.freq}',
    f'duration_sec: {capture.duration_sec}',
    f'stopped_early: {capture.stopped_early}',
    f'perf_record_rc: {capture.perf_record_rc}',
    f'perf_bin: {perf_env.perf_bin}',
    f'perf_version: {perf_env.version}',
    f'perf_event_paranoid: {perf_env.paranoid}',
    f'kptr_restrict: {perf_env.kptr_restrict}',
    f'kernel_release: {platform.release() or "unknown"}',
    f'machine: {platform.machine() or "unknown"}',
    f'target_pid: {capture.target_pid}',
    f'target_bin: {capture.target_bin or "none"}',
    f'target_bin_realpath: {target_bin_realpath or "unknown"}',
    f'target_exe: {capture.target_exe or "unknown"}',
    f'target_sha256: {target_sha256 or "unknown"}',
  ]
  if (
    capture.target_exe is not None
    and target_bin_realpath is not None
    and capture.target_exe != target_bin_realpath
  ):
    lines.append(
      'target_exe_warning: target_exe differs from target_bin_realpath; '
      'target_sha256 and target_version reflect target_bin on disk after exit'
    )
  if perf_gz is not None:
    lines.append(f'perf_data_raw_bytes: {perf_gz[0]}')
    lines.append(f'perf_data_gz_bytes: {perf_gz[1]}')
  else:
    lines.append('perf_data_raw_bytes: missing')
    lines.append('perf_data_gz_bytes: missing')
  if kallsyms_gz is not None:
    lines.append(f'kallsyms_raw_bytes: {kallsyms_gz[0]}')
    lines.append(f'kallsyms_gz_bytes: {kallsyms_gz[1]}')
  else:
    lines.append('kallsyms_raw_bytes: missing')
    lines.append('kallsyms_gz_bytes: missing')
  lines.append(f'postprocess_sec: {postprocess_sec:.2f}')

  lines.append('perf_record_stderr:')
  if capture.perf_record_stderr:
    for err_line in capture.perf_record_stderr.splitlines():
      lines.append(f'  {err_line}')
  else:
    lines.append('  (empty)')

  lines.append('target_version:')
  if target_version:
    for ver_line in target_version.splitlines():
      lines.append(f'  {ver_line}')
  else:
    lines.append('  (unavailable)')

  # Keep any trailing " (deleted)" suffix because perf records it verbatim in
  # the synthesized MMAP2 filename and looks up symfs/<long_name> unchanged.
  candidate = (
    capture.target_exe
    if capture.target_exe is not None
    else target_bin_realpath
  )
  symfs_rel = None
  if candidate and os.path.isabs(candidate):
    norm = os.path.normpath(candidate).lstrip('/')
    if norm and norm != '.':
      symfs_rel = norm

  lines.append('offline_symbolize:')
  if perf_gz is None:
    lines.append(f'  # Unavailable because {PERF_DATA_GZ_NAME} is missing.')
  else:
    gzip_inputs = [PERF_DATA_GZ_NAME]
    kallsyms_flag = ''
    if kallsyms_gz is not None:
      gzip_inputs.append(KALLSYMS_GZ_NAME)
      kallsyms_flag = ' --kallsyms=siso_perf_kallsyms.txt'

    lines.extend(
      [
        '  # perf record runs with -B -N (no build-IDs), so perf resolves siso',
        '  # by its recorded MMAP path under --symfs.',
        '  # Fetch the matching binary using the CIPD package/instance ID',
        '  # in target_version and verify',
        '  # target_sha256 before symbolizing.',
        f'  gzip -dk {" ".join(gzip_inputs)}',
      ]
    )
    if symfs_rel is not None:
      symfs_dst = os.path.join('symfs', symfs_rel)
      symfs_dir = os.path.dirname(symfs_dst)
      lines.append(f'  mkdir -p {shlex.quote(symfs_dir)}')
      lines.append(f'  cp /path/to/siso {shlex.quote(symfs_dst)}')
    else:
      lines.append(
        '  # Place the matching siso binary at symfs/<recorded-mmap-path>.'
      )
    lines.append(
      f'  perf script -i {RAW_PERF_NAME}{kallsyms_flag} --symfs=symfs'
    )
    lines.append(
      '  # Optional: add --comms=siso --no-inline to speed up large captures.'
    )
  return '\n'.join(lines) + '\n'


def _format_size_pair(pair: tuple[int, int] | None) -> str:
  if pair is None:
    return 'missing'
  return f'{pair[1]}B (raw {pair[0]}B)'


def postprocess_perf_data(
  out_dir: str,
  raw_perf_path: str,
  perf_env: PerfEnv,
  capture: CaptureContext,
  kallsyms_src: str = '/proc/kallsyms',
) -> None:
  """Gzips perf.data and kallsyms and writes metadata for offline lookup."""
  t0 = time.monotonic()
  kallsyms_dst = os.path.join(out_dir, KALLSYMS_GZ_NAME)
  perf_gz_dst = os.path.join(out_dir, PERF_DATA_GZ_NAME)
  meta_dst = os.path.join(out_dir, META_NAME)

  try:
    kallsyms_gz: tuple[int, int] | None = None
    perf_gz: tuple[int, int] | None = None
    if not os.path.exists(raw_perf_path) or os.path.getsize(raw_perf_path) == 0:
      _log(f'warning: raw perf data missing or empty at {raw_perf_path}')
    else:
      kallsyms_gz = gzip_file(kallsyms_src, kallsyms_dst)
      perf_gz = gzip_file(raw_perf_path, perf_gz_dst)

    target_bin_realpath = None
    target_sha256 = None
    target_version = None
    if capture.target_bin:
      if os.path.exists(capture.target_bin):
        target_bin_realpath = os.path.realpath(capture.target_bin)
      target_sha256 = _sha256_file(capture.target_bin)
      target_version = _read_target_version(capture.target_bin)

    meta_text = _format_meta_text(
      perf_env=perf_env,
      capture=capture,
      perf_gz=perf_gz,
      kallsyms_gz=kallsyms_gz,
      target_bin_realpath=target_bin_realpath,
      target_sha256=target_sha256,
      target_version=target_version,
      postprocess_sec=time.monotonic() - t0,
    )
    meta_desc = 'missing'
    try:
      with open(meta_dst, 'w', encoding='utf-8') as f:
        f.write(meta_text)
      meta_desc = f'{os.path.getsize(meta_dst)}B'
    except OSError as exc:
      _log(f'warning: failed to write {meta_dst}: {exc}')

    elapsed = time.monotonic() - t0
    _log(
      f'post-processing done in {elapsed:.2f}s: '
      f'{PERF_DATA_GZ_NAME}={_format_size_pair(perf_gz)} '
      f'{KALLSYMS_GZ_NAME}={_format_size_pair(kallsyms_gz)} '
      f'{META_NAME}={meta_desc}'
    )
  except Exception as exc:  # pylint: disable=broad-except
    _log(f'warning: post-processing failed: {exc}')
  finally:
    try:
      os.unlink(raw_perf_path)
    except OSError:
      pass


def _exit_code_from_wait(returncode: int) -> int:
  if returncode < 0:
    return 128 + (-returncode)
  return returncode


def _stop_perf_proc(
  perf_proc: subprocess.Popen[bytes],
  err_file,
  stopped_early: bool,
  allow_sigterm: bool = False,
) -> tuple[int | None, str]:
  if perf_proc.poll() is None:
    try:
      perf_proc.send_signal(signal.SIGINT)
    except ProcessLookupError:
      pass
    try:
      perf_proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
      perf_proc.terminate()
      try:
        perf_proc.wait(timeout=5)
      except subprocess.TimeoutExpired:
        perf_proc.kill()
        perf_proc.wait()

  err_file.seek(0, os.SEEK_END)
  err_size = err_file.tell()
  err_file.seek(max(0, err_size - _STDERR_TAIL_BYTES))
  err_msg = (
    err_file.read(_STDERR_TAIL_BYTES).decode('utf-8', errors='replace').strip()
  )
  rc = perf_proc.returncode
  expected_rcs = {0}
  if stopped_early:
    expected_rcs.update((-signal.SIGINT, 130))
  if allow_sigterm:
    expected_rcs.update((-signal.SIGTERM, 143))
  if rc not in expected_rcs:
    _log(f'warning: perf record exited {rc}: {err_msg}')
  return rc, err_msg


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
  if '--' in argv:
    sep = argv.index('--')
    flag_argv = argv[:sep]
    cmd = argv[sep + 1 :]
  else:
    flag_argv = argv
    cmd = []

  parser = argparse.ArgumentParser(
    description='Out-of-process Linux perf stall watchdog for Siso.'
  )
  parser.add_argument(
    '--mode',
    choices=('stall', 'always'),
    required=True,
    help='Capture mode: trigger on sustained kernel stall or always capture.',
  )
  parser.add_argument(
    '--out-dir',
    required=True,
    help='Directory (ninja -C dir) where siso_perf.* artifacts are written.',
  )
  parser.add_argument('--poll-sec', type=float, default=2.0)
  parser.add_argument('--duration-sec', type=int, default=20)
  parser.add_argument('--freq', type=int, default=99)
  parser.add_argument('--total-cores', type=float, default=250.0)
  parser.add_argument('--sys-cores', type=float, default=100.0)
  parser.add_argument('--sustain-sec', type=float, default=60.0)
  parser.add_argument('--always-delay-sec', type=float, default=10.0)
  parser.add_argument('--target-comm', default='siso')
  parser.add_argument(
    '--target-bin',
    default=None,
    help='Path to the target Siso binary, recorded for offline symbolization.',
  )
  parser.add_argument('--perf-bin', default='perf')
  parser.add_argument('--proc-root', default='/proc')
  args = parser.parse_args(flag_argv)
  if not cmd:
    parser.error('missing wrapped command after --')
  return args, cmd


def _run_passthrough(cmd: list[str]) -> int:
  child_ref: list[subprocess.Popen[bytes] | None] = [None]

  def _forward(signum: int, _frame) -> None:
    proc = child_ref[0]
    if proc is not None:
      try:
        proc.send_signal(signum)
      except ProcessLookupError:
        pass

  signal.signal(signal.SIGTERM, _forward)
  signal.signal(signal.SIGINT, _forward)
  child = subprocess.Popen(cmd)
  child_ref[0] = child
  return _exit_code_from_wait(child.wait())


def main(argv: list[str] | None = None) -> int:
  args, cmd = _parse_args(sys.argv[1:] if argv is None else argv)
  os.makedirs(args.out_dir, exist_ok=True)
  cleanup_stale_artifacts(args.out_dir)

  perf_env, detail = check_perf_usable(args.perf_bin, proc_root=args.proc_root)
  if perf_env is None:
    _log(f'perf unavailable ({detail}); running without perf')
    return _run_passthrough(cmd)

  _log(f'mode={args.mode} {detail}')
  raw_perf_path = os.path.join(args.out_dir, RAW_PERF_NAME)
  clk_tck = os.sysconf('SC_CLK_TCK')

  child_ref: list[subprocess.Popen[bytes] | None] = [None]
  perf_proc: subprocess.Popen[bytes] | None = None
  perf_err_file = None
  perf_signaled = False
  saw_sigterm = False

  def _forward(signum: int, _frame) -> None:
    nonlocal perf_signaled, saw_sigterm
    if signum == signal.SIGTERM:
      saw_sigterm = True
    proc = child_ref[0]
    if proc is not None:
      try:
        proc.send_signal(signum)
      except ProcessLookupError:
        pass
    if perf_proc is not None and perf_proc.poll() is None:
      try:
        perf_proc.send_signal(signal.SIGINT)
        perf_signaled = True
      except ProcessLookupError:
        pass

  signal.signal(signal.SIGTERM, _forward)
  signal.signal(signal.SIGINT, _forward)
  child = subprocess.Popen(cmd)
  child_ref[0] = child

  start_time = time.monotonic()
  trigger_reason = ''
  trigger_utc = ''
  target_pid: int | None = None
  target_exe: str | None = None
  prev_sample: tuple[float, int, int] | None = None
  sustained = 0.0
  stopped_early = False
  perf_record_rc: int | None = None
  perf_record_stderr = ''

  try:
    while child.poll() is None:
      try:
        child.wait(timeout=args.poll_sec)
        break
      except subprocess.TimeoutExpired:
        pass

      now = time.monotonic()
      should_trigger = False
      if args.mode == 'always':
        elapsed = now - start_time
        if elapsed >= args.always_delay_sec:
          should_trigger = True
          trigger_reason = f'always after {elapsed:.1f}s'
          _log(f'triggering always capture after {elapsed:.1f}s')
      else:
        if target_pid is None:
          target_pid = find_target_pid(
            child.pid, target_comm=args.target_comm, proc_root=args.proc_root
          )
          prev_sample = None
          sustained = 0.0
        if target_pid is not None:
          stat_path = os.path.join(args.proc_root, str(target_pid), 'stat')
          try:
            with open(stat_path, 'r', encoding='utf-8') as f:
              utime, stime = parse_proc_stat_ticks(f.read())
          except (OSError, ValueError):
            target_pid = None
            prev_sample = None
            sustained = 0.0
          else:
            if prev_sample is not None:
              prev_t, prev_u, prev_s = prev_sample
              dt = now - prev_t
              if dt > 0:
                du = max(0, utime - prev_u)
                ds = max(0, stime - prev_s)
                total_cores = (du + ds) / (clk_tck * dt)
                sys_cores = ds / (clk_tck * dt)
                if (
                  total_cores >= args.total_cores
                  and sys_cores >= args.sys_cores
                ):
                  sustained += dt
                else:
                  sustained = 0.0
                if sustained >= args.sustain_sec:
                  should_trigger = True
                  trigger_reason = (
                    f'stall pid={target_pid} total_cores={total_cores:.1f} '
                    f'sys_cores={sys_cores:.1f} sustained={sustained:.1f}s'
                  )
                  _log(
                    f'triggering stall capture pid={target_pid} '
                    f'total_cores={total_cores:.1f} sys_cores={sys_cores:.1f} '
                    f'sustained={sustained:.1f}s'
                  )
            prev_sample = (now, utime, stime)

      if should_trigger:
        trigger_utc = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        if target_pid is None:
          target_pid = find_target_pid(
            child.pid, target_comm=args.target_comm, proc_root=args.proc_root
          )
        if target_pid is not None:
          target_exe = _read_target_exe(target_pid, args.proc_root)
        perf_cmd = [
          perf_env.perf_bin,
          'record',
          '-a',
          '-e',
          'cpu-clock',
          '-F',
          str(args.freq),
          '--call-graph=fp',
          '-B',
          '-N',
          '-o',
          raw_perf_path,
          '--',
          'sleep',
          str(args.duration_sec),
        ]
        try:
          perf_err_file = tempfile.TemporaryFile()
          perf_proc = subprocess.Popen(
            perf_cmd,
            stdout=subprocess.DEVNULL,
            stderr=perf_err_file,
          )
        except OSError as exc:
          _log(f'warning: failed to spawn perf record: {exc}')
          if perf_err_file is not None:
            perf_err_file.close()
            perf_err_file = None
        break

    child_rc = _exit_code_from_wait(child.wait())
  finally:
    try:
      if child.poll() is None:
        # GNU time exits on SIGTERM without forwarding it to siso, so also
        # signal the wrapped target pid while staying in the same process group.
        orphan_pid = find_target_pid(
          child.pid, target_comm=args.target_comm, proc_root=args.proc_root
        )
        if orphan_pid is None and target_pid is not None:
          if _read_comm(target_pid, args.proc_root) == args.target_comm:
            orphan_pid = target_pid
        if orphan_pid == child.pid:
          orphan_pid = None
        try:
          child.terminate()
        except ProcessLookupError:
          pass
        if orphan_pid is not None:
          try:
            os.kill(orphan_pid, signal.SIGTERM)
          except ProcessLookupError:
            pass
        try:
          child.wait(timeout=10)
        except subprocess.TimeoutExpired:
          try:
            child.kill()
          except ProcessLookupError:
            pass
          if (
            orphan_pid is not None
            and _read_comm(orphan_pid, args.proc_root) == args.target_comm
          ):
            try:
              os.kill(orphan_pid, signal.SIGKILL)
            except ProcessLookupError:
              pass
          child.wait()
    finally:
      if perf_proc is not None and perf_err_file is not None:
        perf_rc = perf_proc.poll()
        stopped_early = (
          perf_signaled
          or perf_rc is None
          or (saw_sigterm and perf_rc in (-signal.SIGTERM, 143))
        )
        try:
          perf_record_rc, perf_record_stderr = _stop_perf_proc(
            perf_proc,
            perf_err_file,
            stopped_early=stopped_early,
            allow_sigterm=saw_sigterm,
          )
        finally:
          perf_err_file.close()
      elif perf_err_file is not None:
        perf_err_file.close()

  if perf_proc is not None:
    try:
      os.nice(19)
    except OSError:
      pass
    postprocess_perf_data(
      out_dir=args.out_dir,
      raw_perf_path=raw_perf_path,
      perf_env=perf_env,
      capture=CaptureContext(
        mode=args.mode,
        trigger=trigger_reason,
        freq=args.freq,
        duration_sec=args.duration_sec,
        trigger_utc=trigger_utc,
        stopped_early=stopped_early,
        perf_record_rc=perf_record_rc,
        perf_record_stderr=perf_record_stderr,
        target_bin=args.target_bin,
        target_pid=target_pid,
        target_exe=target_exe,
      ),
      kallsyms_src=os.path.join(args.proc_root, 'kallsyms'),
    )

  return child_rc


if __name__ == '__main__':
  sys.exit(main())
