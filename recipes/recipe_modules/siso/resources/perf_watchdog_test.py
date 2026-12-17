#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Unit tests for perf_watchdog.py."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import os
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import perf_watchdog  # pylint: disable=wrong-import-position


class PerfWatchdogTest(unittest.TestCase):
  def setUp(self) -> None:
    self._tmpdir = tempfile.TemporaryDirectory()
    self.tmp = self._tmpdir.name
    for sig in (signal.SIGINT, signal.SIGTERM):
      self.addCleanup(signal.signal, sig, signal.getsignal(sig))
    if hasattr(perf_watchdog.os, 'nice'):
      nice_patcher = mock.patch.object(perf_watchdog.os, 'nice')
      nice_patcher.start()
      self.addCleanup(nice_patcher.stop)

  def tearDown(self) -> None:
    self._tmpdir.cleanup()

  def _write(
    self, rel_path: str, content: str, executable: bool = False
  ) -> str:
    full = os.path.join(self.tmp, rel_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, 'w', encoding='utf-8') as f:
      f.write(content)
    if executable:
      os.chmod(full, os.stat(full).st_mode | stat.S_IXUSR)
    return full

  def test_parse_proc_stat_ticks_handles_spaces_and_parens(self) -> None:
    # Fields after ') ': state ppid pgrp session tty tpgid flags
    # minflt cminflt majflt cmajflt utime stime
    line = '42 (my (siso) proc) R 1 2 3 4 5 6 7 8 9 10 12345 6789 0 0\n'
    self.assertEqual(perf_watchdog.parse_proc_stat_ticks(line), (12345, 6789))

  def test_find_target_pid_walks_children_across_time_wrapper(self) -> None:
    proc = os.path.join(self.tmp, 'proc')
    self._write('proc/100/comm', 'time\n')
    self._write('proc/100/task/100/children', '200 201\n')
    self._write('proc/200/comm', 'helper\n')
    self._write('proc/200/task/200/children', '\n')
    self._write('proc/201/comm', 'siso\n')
    self._write('proc/201/task/201/children', '\n')

    self.assertEqual(
      perf_watchdog.find_target_pid(100, target_comm='siso', proc_root=proc),
      201,
    )

  def test_find_target_pid_fallback_ppid_scan(self) -> None:
    proc = os.path.join(self.tmp, 'proc')
    self._write('proc/100/comm', 'time\n')
    self._write('proc/100/stat', '100 (time) S 1 1 1 0 0 0 0 0 0 0 1 1\n')
    self._write('proc/205/comm', 'siso\n')
    self._write('proc/205/stat', '205 (siso) R 100 1 1 0 0 0 0 0 0 0 10 20\n')

    self.assertEqual(
      perf_watchdog.find_target_pid(100, target_comm='siso', proc_root=proc),
      205,
    )

  def test_check_perf_usable_blocks_high_paranoid(self) -> None:
    proc = os.path.join(self.tmp, 'proc')
    fake_perf = self._write(
      'bin/perf', '#!/bin/sh\necho "perf version 7.0.0"\n', executable=True
    )
    self._write('proc/sys/kernel/perf_event_paranoid', '4\n')
    self._write('proc/sys/kernel/kptr_restrict', '1\n')

    perf_env, reason = perf_watchdog.check_perf_usable(
      fake_perf, proc_root=proc
    )
    self.assertIsNone(perf_env)
    self.assertIn('perf_event_paranoid=4', reason)

  def test_check_perf_usable_captures_version(self) -> None:
    proc = os.path.join(self.tmp, 'proc')
    fake_perf = self._write(
      'bin/perf', '#!/bin/sh\necho "perf version 7.0.0"\n', executable=True
    )
    self._write('proc/sys/kernel/perf_event_paranoid', '0\n')
    self._write('proc/sys/kernel/kptr_restrict', '0\n')

    perf_env, detail = perf_watchdog.check_perf_usable(
      fake_perf, proc_root=proc
    )
    self.assertIsNotNone(perf_env)
    assert perf_env is not None
    self.assertEqual(perf_env.perf_bin, fake_perf)
    self.assertEqual(perf_env.version, 'perf version 7.0.0')
    self.assertEqual(perf_env.paranoid, 0)
    self.assertEqual(perf_env.kptr_restrict, 0)
    self.assertIn("perf_version='perf version 7.0.0'", detail)

  def test_default_sustain_sec(self) -> None:
    args, cmd = perf_watchdog._parse_args(  # pylint: disable=protected-access
      ['--mode', 'stall', '--out-dir', self.tmp, '--', 'siso']
    )
    self.assertEqual(args.sustain_sec, 60.0)
    self.assertEqual(cmd, ['siso'])

  def test_postprocess_empty_kallsyms_and_deleted_target_exe(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    os.makedirs(out_dir)
    raw_path = os.path.join(out_dir, perf_watchdog.RAW_PERF_NAME)
    with open(raw_path, 'wb') as f:
      f.write(b'RAW_DATA')
    empty_kallsyms = self._write('proc/kallsyms', '')
    target_bin = self._write(
      'cipd/siso',
      '#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n',
      executable=True,
    )
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )
    capture = perf_watchdog.CaptureContext(
      mode='always',
      trigger='always after 10.0s',
      freq=99,
      duration_sec=20,
      target_bin=target_bin,
      target_exe='/b/siso dir/siso (deleted)',
    )
    stderr_buf = io.StringIO()
    with contextlib.redirect_stderr(stderr_buf):
      perf_watchdog.postprocess_perf_data(
        out_dir=out_dir,
        raw_perf_path=raw_path,
        perf_env=perf_env,
        capture=capture,
        kallsyms_src=empty_kallsyms,
      )

    self.assertFalse(os.path.exists(raw_path))
    self.assertFalse(
      os.path.exists(os.path.join(out_dir, perf_watchdog.KALLSYMS_GZ_NAME))
    )
    with gzip.open(
      os.path.join(out_dir, perf_watchdog.PERF_DATA_GZ_NAME), 'rb'
    ) as f:
      self.assertEqual(f.read(), b'RAW_DATA')
    with open(
      os.path.join(out_dir, perf_watchdog.META_NAME), 'r', encoding='utf-8'
    ) as f:
      meta = f.read()
    self.assertIn('kallsyms_gz_bytes: missing', meta)
    self.assertIn('target_exe: /b/siso dir/siso (deleted)', meta)
    self.assertIn('target_exe_warning:', meta)
    self.assertIn("mkdir -p 'symfs/b/siso dir'", meta)
    self.assertIn("cp /path/to/siso 'symfs/b/siso dir/siso (deleted)'", meta)
    self.assertNotIn('--kallsyms=', meta)
    self.assertIn('target_version:\n  (unavailable)', meta)
    self.assertIn('post-processing done in ', stderr_buf.getvalue())

  def test_postprocess_empty_raw_perf_warns_and_cleans_up(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    os.makedirs(out_dir)
    raw_path = os.path.join(out_dir, perf_watchdog.RAW_PERF_NAME)
    with open(raw_path, 'wb'):
      pass
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )
    capture = perf_watchdog.CaptureContext(
      mode='always',
      trigger='always after 10.0s',
      freq=99,
      duration_sec=20,
      perf_record_rc=0,
      perf_record_stderr='Error: permission denied',
    )
    stderr_buf = io.StringIO()
    with contextlib.redirect_stderr(stderr_buf):
      perf_watchdog.postprocess_perf_data(
        out_dir=out_dir,
        raw_perf_path=raw_path,
        perf_env=perf_env,
        capture=capture,
      )
    self.assertFalse(os.path.exists(raw_path))
    self.assertFalse(
      os.path.exists(os.path.join(out_dir, perf_watchdog.PERF_DATA_GZ_NAME))
    )
    self.assertFalse(
      os.path.exists(os.path.join(out_dir, perf_watchdog.KALLSYMS_GZ_NAME))
    )
    with open(
      os.path.join(out_dir, perf_watchdog.META_NAME), 'r', encoding='utf-8'
    ) as f:
      meta = f.read()
    self.assertIn('perf_data_gz_bytes: missing', meta)
    self.assertIn('Error: permission denied', meta)
    self.assertIn('Unavailable because siso_perf.data.gz is missing.', meta)
    self.assertIn('missing or empty', stderr_buf.getvalue())

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_end_to_end_always_mode_and_stale_cleanup(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    os.makedirs(out_dir)
    for stale_name in (
      perf_watchdog.PERF_DATA_GZ_NAME,
      perf_watchdog.KALLSYMS_GZ_NAME,
      perf_watchdog.META_NAME,
    ):
      with open(os.path.join(out_dir, stale_name), 'wb') as f:
        f.write(b'stale')

    proc = os.path.join(self.tmp, 'proc')
    self._write('proc/sys/kernel/perf_event_paranoid', '0\n')
    self._write('proc/sys/kernel/kptr_restrict', '0\n')
    self._write('proc/kallsyms', 'ffffffff81001000 T _raw_spin_lock\n')

    real_siso = self._write(
      'cipd/siso_real',
      '#!/usr/bin/env python3\n'
      'import sys\n'
      'assert sys.argv[1:] == ["version", "-online=false"], sys.argv\n'
      'print("siso v1.6.15")\n'
      'print("CIPD package name: build/siso/linux-amd64")\n'
      'print("CIPD instance ID: abcdef123456")\n',
      executable=True,
    )
    link_siso = os.path.join(self.tmp, 'cipd', 'siso')
    os.symlink(real_siso, link_siso)
    with open(real_siso, 'rb') as f:
      expected_sha256 = hashlib.sha256(f.read()).hexdigest()

    fake_perf = self._write(
      'bin/perf',
      '#!/usr/bin/env python3\n'
      'import sys\n'
      'if sys.argv[1] == "--version":\n'
      '  print("perf version 7.0.0")\n'
      'elif sys.argv[1] == "record":\n'
      '  assert "--call-graph=fp" in sys.argv, sys.argv\n'
      '  assert "-g" not in sys.argv, sys.argv\n'
      '  out = sys.argv[sys.argv.index("-o") + 1]\n'
      '  with open(out, "wb") as f:\n'
      '    f.write(b"FAKE_PERF_DATA")\n'
      '  sys.stderr.write("[ perf record: Captured 123 samples ]\\n")\n'
      'elif sys.argv[1] == "script":\n'
      '  raise AssertionError("perf script must not run on bot")\n',
      executable=True,
    )

    stderr_buf = io.StringIO()
    with contextlib.redirect_stderr(stderr_buf):
      rc = perf_watchdog.main(
        [
          '--mode',
          'always',
          '--out-dir',
          out_dir,
          '--target-bin',
          link_siso,
          '--poll-sec',
          '0.05',
          '--always-delay-sec',
          '0.05',
          '--duration-sec',
          '1',
          '--perf-bin',
          fake_perf,
          '--proc-root',
          proc,
          '--',
          sys.executable,
          '-c',
          'import time, sys; time.sleep(0.25); sys.exit(7)',
        ]
      )
    self.assertEqual(rc, 7)

    raw_path = os.path.join(out_dir, perf_watchdog.RAW_PERF_NAME)
    gz_path = os.path.join(out_dir, perf_watchdog.PERF_DATA_GZ_NAME)
    kallsyms_gz_path = os.path.join(out_dir, perf_watchdog.KALLSYMS_GZ_NAME)
    meta_path = os.path.join(out_dir, perf_watchdog.META_NAME)

    self.assertFalse(os.path.exists(raw_path))
    with gzip.open(gz_path, 'rb') as f:
      self.assertEqual(f.read(), b'FAKE_PERF_DATA')
    with gzip.open(kallsyms_gz_path, 'rt', encoding='utf-8') as f:
      self.assertIn('_raw_spin_lock', f.read())
    with open(meta_path, 'r', encoding='utf-8') as f:
      meta = f.read()
    self.assertIn('perf_version: perf version 7.0.0', meta)
    self.assertIn(f'target_bin: {link_siso}', meta)
    self.assertIn(f'target_bin_realpath: {os.path.realpath(real_siso)}', meta)
    self.assertIn('target_exe: unknown', meta)
    self.assertIn(f'target_sha256: {expected_sha256}', meta)
    self.assertIn('CIPD instance ID: abcdef123456', meta)
    self.assertIn('[ perf record: Captured 123 samples ]', meta)
    self.assertIn('offline_symbolize:', meta)
    self.assertIn(
      'perf script -i siso_perf.data --kallsyms=siso_perf_kallsyms.txt '
      + '--symfs=symfs',
      meta,
    )
    self.assertIn(os.path.realpath(real_siso).lstrip('/'), meta)

    stderr_text = stderr_buf.getvalue()
    self.assertIn("perf_version='perf version 7.0.0'", stderr_text)
    self.assertIn('post-processing done in ', stderr_text)

  def test_passthrough_when_perf_missing_removes_stale_files(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    os.makedirs(out_dir)
    stale = os.path.join(out_dir, perf_watchdog.PERF_DATA_GZ_NAME)
    with open(stale, 'wb') as f:
      f.write(b'stale')

    rc = perf_watchdog.main(
      [
        '--mode',
        'stall',
        '--out-dir',
        out_dir,
        '--perf-bin',
        os.path.join(self.tmp, 'nonexistent_perf'),
        '--',
        sys.executable,
        '-c',
        'import sys; sys.exit(3)',
      ]
    )
    self.assertEqual(rc, 3)
    self.assertFalse(os.path.exists(stale))

  def test_subprocess_cli_runs_cleanly(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    script = os.path.join(os.path.dirname(__file__), 'perf_watchdog.py')
    res = subprocess.run(
      [
        sys.executable,
        script,
        '--mode',
        'stall',
        '--out-dir',
        out_dir,
        '--perf-bin',
        os.path.join(self.tmp, 'missing_perf'),
        '--',
        sys.executable,
        '-c',
        'print("ok")',
      ],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      check=False,
    )
    self.assertEqual(res.returncode, 0)
    self.assertEqual(res.stdout.strip(), 'ok')

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_stall_mode_triggers_only_after_sustained_kernel_load(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    os.makedirs(out_dir)
    proc = os.path.join(self.tmp, 'proc')
    self._write('proc/sys/kernel/perf_event_paranoid', '0\n')
    self._write('proc/sys/kernel/kptr_restrict', '0\n')
    self._write('proc/kallsyms', 'ffffffff81001000 T _raw_spin_lock\n')

    fake_perf = self._write(
      'bin/perf',
      '#!/usr/bin/env python3\n'
      'import sys\n'
      'if sys.argv[1] == "--version":\n'
      '  print("perf version 7.0")\n'
      'elif sys.argv[1] == "record":\n'
      '  assert "--call-graph=fp" in sys.argv, sys.argv\n'
      '  assert "-g" not in sys.argv, sys.argv\n'
      '  out = sys.argv[sys.argv.index("-o") + 1]\n'
      '  with open(out, "wb") as f:\n'
      '    f.write(b"STALL_PERF_DATA")\n'
      'elif sys.argv[1] == "script":\n'
      '  raise AssertionError("perf script must not run on bot")\n',
      executable=True,
    )

    # Simulate a high, low, high, high tick sequence to verify resetting a
    # non-zero sustained counter before triggering at 2.0s.
    clk_tck = os.sysconf('SC_CLK_TCK')
    ticks = iter(
      [
        (0, 0),
        (150 * clk_tck, 150 * clk_tck),  # +300 total, +150 sys (1.0s)
        (160 * clk_tck, 155 * clk_tck),  # low CPU: resets sustained to 0.0s
        (310 * clk_tck, 305 * clk_tck),  # +300 total, +150 sys (1.0s)
        (460 * clk_tck, 455 * clk_tck),  # +300 total, +150 sys (2.0s -> fire)
        (610 * clk_tck, 605 * clk_tck),
      ]
    )
    fake_now = [100.0]

    def fake_monotonic() -> float:
      return fake_now[0]

    spawned_perf: list[subprocess.Popen] = []

    class FakeChild:
      pid = 999
      returncode: int | None = None

      def __init__(self) -> None:
        self._waits = 0

      def poll(self) -> int | None:
        return self.returncode

      def wait(self, timeout: float | None = None) -> int:
        self._waits += 1
        if timeout is not None and not spawned_perf and self._waits <= 10:
          fake_now[0] += timeout
          raise subprocess.TimeoutExpired(['dummy-siso'], timeout)
        if spawned_perf:
          spawned_perf[0].wait(timeout=10)
        self.returncode = 0
        return 0

    fake_child = FakeChild()
    stat_file = self._write(
      'proc/999/stat', '999 (siso) R 1 1 1 0 0 0 0 0 0 0 0 0\n'
    )
    self._write('proc/999/comm', 'siso\n')
    os.symlink('/b/builder/siso', os.path.join(proc, '999', 'exe'))

    def next_ticks(_text: str) -> tuple[int, int]:
      return next(ticks)

    orig_popen = subprocess.Popen

    def patched_popen(cmd, *args, **kwargs):
      if cmd == ['dummy-siso']:
        return fake_child
      proc_obj = orig_popen(cmd, *args, **kwargs)
      if len(cmd) > 1 and cmd[1] == 'record':
        spawned_perf.append(proc_obj)
      return proc_obj

    self.assertTrue(os.path.exists(stat_file))
    with contextlib.ExitStack() as stack:
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.subprocess, 'Popen', side_effect=patched_popen
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.time, 'monotonic', side_effect=fake_monotonic
        )
      )
      mock_parse = stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'parse_proc_stat_ticks', side_effect=next_ticks
        )
      )
      rc = perf_watchdog.main(
        [
          '--mode',
          'stall',
          '--out-dir',
          out_dir,
          '--poll-sec',
          '1.0',
          '--sustain-sec',
          '2.0',
          '--total-cores',
          '250',
          '--sys-cores',
          '100',
          '--duration-sec',
          '1',
          '--perf-bin',
          fake_perf,
          '--proc-root',
          proc,
          '--',
          'dummy-siso',
        ]
      )
    self.assertEqual(rc, 0)
    self.assertEqual(len(spawned_perf), 1)
    self.assertEqual(mock_parse.call_count, 5)
    with gzip.open(
      os.path.join(out_dir, perf_watchdog.PERF_DATA_GZ_NAME), 'rb'
    ) as f:
      self.assertEqual(f.read(), b'STALL_PERF_DATA')
    with open(
      os.path.join(out_dir, perf_watchdog.META_NAME), 'r', encoding='utf-8'
    ) as f:
      meta = f.read()
    self.assertIn(
      'trigger: stall pid=999 total_cores=300.0 sys_cores=150.0 sustained=2.0s',
      meta,
    )
    self.assertIn('target_exe: /b/builder/siso', meta)
    self.assertIn('cp /path/to/siso symfs/b/builder/siso', meta)

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_sigterm_forwarded_to_child(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    marker = os.path.join(self.tmp, 'got_term')
    script = os.path.join(os.path.dirname(__file__), 'perf_watchdog.py')
    child_code = (
      'import signal, sys, time\n'
      f'def h(s, f):\n  open({marker!r}, "w").write("yes")\n  sys.exit(42)\n'
      'signal.signal(signal.SIGTERM, h)\n'
      'print("ready", flush=True)\n'
      'time.sleep(30)\n'
    )
    proc = subprocess.Popen(
      [
        sys.executable,
        script,
        '--mode',
        'stall',
        '--out-dir',
        out_dir,
        '--perf-bin',
        os.path.join(self.tmp, 'missing_perf'),
        '--',
        sys.executable,
        '-c',
        child_code,
      ],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
    )
    assert proc.stdout is not None
    self.assertEqual(proc.stdout.readline().strip(), 'ready')
    proc.terminate()
    rc = proc.wait(timeout=10)
    proc.stdout.close()
    assert proc.stderr is not None
    proc.stderr.close()
    self.assertEqual(rc, 42)
    self.assertTrue(os.path.exists(marker))

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_forwarded_signal_marks_perf_stopped_early(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    proc = os.path.join(self.tmp, 'proc')
    os.makedirs(proc)
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )
    fake_now = [100.0]

    class FakePerf:
      returncode: int | None = None

      def poll(self) -> int | None:
        return self.returncode

      def send_signal(self, signum: int) -> None:
        self.returncode = -signum

      def wait(self, timeout: float | None = None) -> int:
        del timeout
        assert self.returncode is not None
        return self.returncode

    fake_perf = FakePerf()

    class FakeChild:
      pid = 999
      returncode: int | None = None

      def __init__(self) -> None:
        self.signals: list[int] = []

      def poll(self) -> int | None:
        return self.returncode

      def send_signal(self, signum: int) -> None:
        self.signals.append(signum)

      def wait(self, timeout: float | None = None) -> int:
        if timeout is not None:
          fake_now[0] += timeout
          raise subprocess.TimeoutExpired(['dummy-siso'], timeout)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        # perf exited from the forwarded SIGINT before child exited.
        self.returncode = -signal.SIGTERM
        return self.returncode

    fake_child = FakeChild()

    def patched_popen(cmd, *args, **kwargs):
      del args, kwargs
      if cmd == ['dummy-siso']:
        return fake_child
      return fake_perf

    stderr_buf = io.StringIO()
    with contextlib.ExitStack() as stack:
      stack.enter_context(contextlib.redirect_stderr(stderr_buf))
      stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'check_perf_usable', return_value=(perf_env, 'ok')
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.subprocess, 'Popen', side_effect=patched_popen
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.time, 'monotonic', side_effect=lambda: fake_now[0]
        )
      )
      rc = perf_watchdog.main(
        [
          '--mode',
          'always',
          '--out-dir',
          out_dir,
          '--poll-sec',
          '1.0',
          '--always-delay-sec',
          '1.0',
          '--proc-root',
          proc,
          '--',
          'dummy-siso',
        ]
      )
    self.assertEqual(rc, 128 + signal.SIGTERM)
    self.assertEqual(fake_child.signals, [signal.SIGTERM])
    self.assertNotIn('warning: perf record exited', stderr_buf.getvalue())
    with open(
      os.path.join(out_dir, perf_watchdog.META_NAME), 'r', encoding='utf-8'
    ) as f:
      meta = f.read()
    self.assertIn('stopped_early: True', meta)

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_tempfile_error_does_not_abort_child(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    proc = os.path.join(self.tmp, 'proc')
    os.makedirs(proc)
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )
    stderr_buf = io.StringIO()
    with contextlib.ExitStack() as stack:
      stack.enter_context(contextlib.redirect_stderr(stderr_buf))
      stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'check_perf_usable', return_value=(perf_env, 'ok')
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.tempfile,
          'TemporaryFile',
          side_effect=OSError('disk full'),
        )
      )
      rc = perf_watchdog.main(
        [
          '--mode',
          'always',
          '--out-dir',
          out_dir,
          '--poll-sec',
          '0.01',
          '--always-delay-sec',
          '0.0',
          '--proc-root',
          proc,
          '--',
          sys.executable,
          '-c',
          'import time, sys; time.sleep(0.1); sys.exit(5)',
        ]
      )
    self.assertEqual(rc, 5)
    self.assertIn(
      'failed to spawn perf record: disk full', stderr_buf.getvalue()
    )
    self.assertFalse(
      os.path.exists(os.path.join(out_dir, perf_watchdog.META_NAME))
    )

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_unexpected_error_terminates_child(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    proc = os.path.join(self.tmp, 'proc')
    os.makedirs(proc)
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )

    class FakeChild:
      pid = 999
      returncode: int | None = None

      def __init__(self) -> None:
        self.terminated = False

      def poll(self) -> int | None:
        return self.returncode

      def terminate(self) -> None:
        self.terminated = True

      def wait(self, timeout: float | None = None) -> int:
        if not self.terminated and timeout is not None:
          raise subprocess.TimeoutExpired(['dummy-siso'], timeout)
        self.returncode = -signal.SIGTERM
        return self.returncode

    fake_child = FakeChild()
    with contextlib.ExitStack() as stack:
      stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
      stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'check_perf_usable', return_value=(perf_env, 'ok')
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.subprocess, 'Popen', return_value=fake_child
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.time,
          'monotonic',
          side_effect=[100.0, RuntimeError('boom')],
        )
      )
      with self.assertRaisesRegex(RuntimeError, 'boom'):
        perf_watchdog.main(
          [
            '--mode',
            'always',
            '--out-dir',
            out_dir,
            '--poll-sec',
            '1.0',
            '--proc-root',
            proc,
            '--',
            'dummy-siso',
          ]
        )
    self.assertTrue(fake_child.terminated)
    self.assertEqual(fake_child.returncode, -signal.SIGTERM)

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_sigterm_accepts_perf_sigterm_without_warning(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    proc = os.path.join(self.tmp, 'proc')
    os.makedirs(proc)
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )
    fake_now = [100.0]

    class FakePerf:
      returncode: int | None = None

      def poll(self) -> int | None:
        return self.returncode

      def send_signal(self, signum: int) -> None:
        del signum
        raise AssertionError('perf already exited before _forward signaled it')

      def wait(self, timeout: float | None = None) -> int:
        del timeout
        assert self.returncode is not None
        return self.returncode

    fake_perf = FakePerf()

    class FakeChild:
      pid = 999
      returncode: int | None = None

      def poll(self) -> int | None:
        return self.returncode

      def send_signal(self, signum: int) -> None:
        del signum

      def wait(self, timeout: float | None = None) -> int:
        if timeout is not None:
          fake_now[0] += timeout
          raise subprocess.TimeoutExpired(['dummy-siso'], timeout)
        # Simulate killpg(SIGTERM) exiting perf before _forward runs.
        fake_perf.returncode = -signal.SIGTERM
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        self.returncode = -signal.SIGTERM
        return self.returncode

    fake_child = FakeChild()

    def patched_popen(cmd, *args, **kwargs):
      del args, kwargs
      if cmd == ['dummy-siso']:
        return fake_child
      return fake_perf

    stderr_buf = io.StringIO()
    with contextlib.ExitStack() as stack:
      stack.enter_context(contextlib.redirect_stderr(stderr_buf))
      stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'check_perf_usable', return_value=(perf_env, 'ok')
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.subprocess, 'Popen', side_effect=patched_popen
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.time, 'monotonic', side_effect=lambda: fake_now[0]
        )
      )
      rc = perf_watchdog.main(
        [
          '--mode',
          'always',
          '--out-dir',
          out_dir,
          '--poll-sec',
          '1.0',
          '--always-delay-sec',
          '1.0',
          '--proc-root',
          proc,
          '--',
          'dummy-siso',
        ]
      )
    self.assertEqual(rc, 128 + signal.SIGTERM)
    self.assertNotIn('warning: perf record exited', stderr_buf.getvalue())
    with open(
      os.path.join(out_dir, perf_watchdog.META_NAME), 'r', encoding='utf-8'
    ) as f:
      self.assertIn('stopped_early: True', f.read())

  def test_stop_perf_proc_sigterm_warning_flag(self) -> None:
    class ExitedPerf:
      def __init__(self, rc: int) -> None:
        self.returncode = rc

      def poll(self) -> int:
        return self.returncode

    with tempfile.TemporaryFile() as err_file:
      err_file.write(b'terminated')
      buf = io.StringIO()
      with contextlib.redirect_stderr(buf):
        perf_watchdog._stop_perf_proc(  # pylint: disable=protected-access
          ExitedPerf(-signal.SIGTERM),
          err_file,
          stopped_early=False,
          allow_sigterm=False,
        )
      self.assertIn('warning: perf record exited', buf.getvalue())

      buf = io.StringIO()
      with contextlib.redirect_stderr(buf):
        perf_watchdog._stop_perf_proc(  # pylint: disable=protected-access
          ExitedPerf(143),
          err_file,
          stopped_early=True,
          allow_sigterm=True,
        )
      self.assertEqual(buf.getvalue(), '')

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc watchdog')
  def test_unexpected_error_signals_wrapped_target_pid(self) -> None:
    out_dir = os.path.join(self.tmp, 'out')
    proc = os.path.join(self.tmp, 'proc')
    self._write('proc/999/comm', 'time\n')
    self._write('proc/999/task/999/children', '1000\n')
    self._write('proc/1000/comm', 'siso\n')
    perf_env = perf_watchdog.PerfEnv(
      perf_bin='/usr/bin/perf',
      version='perf version 7.0.0',
      paranoid=0,
      kptr_restrict=0,
    )

    class FakeChild:
      pid = 999
      returncode: int | None = None

      def __init__(self) -> None:
        self.terminated = False
        self.killed = False

      def poll(self) -> int | None:
        return self.returncode

      def terminate(self) -> None:
        self.terminated = True

      def kill(self) -> None:
        self.killed = True

      def wait(self, timeout: float | None = None) -> int:
        if timeout is not None:
          raise subprocess.TimeoutExpired(['/usr/bin/time'], timeout)
        self.returncode = -signal.SIGKILL
        return self.returncode

    fake_child = FakeChild()
    with contextlib.ExitStack() as stack:
      stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
      stack.enter_context(
        mock.patch.object(
          perf_watchdog, 'check_perf_usable', return_value=(perf_env, 'ok')
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.subprocess, 'Popen', return_value=fake_child
        )
      )
      stack.enter_context(
        mock.patch.object(
          perf_watchdog.time,
          'monotonic',
          side_effect=[100.0, RuntimeError('boom')],
        )
      )
      mock_kill = stack.enter_context(
        mock.patch.object(perf_watchdog.os, 'kill')
      )
      with self.assertRaisesRegex(RuntimeError, 'boom'):
        perf_watchdog.main(
          [
            '--mode',
            'always',
            '--out-dir',
            out_dir,
            '--poll-sec',
            '1.0',
            '--proc-root',
            proc,
            '--',
            '/usr/bin/time',
            'siso',
          ]
        )
    self.assertTrue(fake_child.terminated)
    self.assertTrue(fake_child.killed)
    self.assertEqual(
      mock_kill.call_args_list,
      [mock.call(1000, signal.SIGTERM), mock.call(1000, signal.SIGKILL)],
    )


if __name__ == '__main__':
  unittest.main()
