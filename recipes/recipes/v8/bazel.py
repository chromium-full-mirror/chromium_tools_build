# Copyright 2021 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""
Recipe for building V8 with bazel.
"""

from __future__ import annotations

from dataclasses import dataclass

from PB.recipes.build.v8.bazel import InputProperties
from recipe_engine import post_process
from recipe_engine.config_types import Path
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium, v8
from RECIPE_MODULES.depot_tools import gclient
from RECIPE_MODULES.recipe_engine import (
  context,
  file,
  path,
  properties,
  step,
)

# Bump to force a recipe-side cache invalidation (e.g. when changing recipe-set
# environment variables, Bazel flags, or the target).
_STAMP_VERSION = 'v1'

# Inputs that Bazel does not reliably track across incremental runs because
# MODULE.bazel exposes toolchain/libc++/sysroot headers via absolute
# cxx_builtin_include_directories and local/configure repository rules
# (see https://crbug.com/42203461 and https://crbug.com/42203686).
_STAMP_INPUTS = (
  'DEPS',
  'third_party/llvm-build/Release+Asserts/cr_build_revision',
  'tools/bazel/bazel.sha1',
  'MODULE.bazel',
  '.bazelrc',
  'bazel/requirements.txt',
  'bazel/toolchain',
)

# Convenience symlinks Bazel creates in the workspace root.
_CONVENIENCE_SYMLINKS = (
  'bazel-bin',
  'bazel-out',
  'bazel-testlogs',
  'bazel-v8',
)


@dataclass
class DEPS(RecipeScriptApi):
  chromium: chromium.API
  context: context.API
  file: file.API
  gclient: gclient.API
  path: path.API
  properties: properties.API
  step: step.API
  v8: v8.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  file: file.TEST_API
  path: path.TEST_API
  properties: properties.TEST_API
  step: step.TEST_API


PROPERTIES = InputProperties


def _clobber(
  api: DEPS,
  source_dir: Path,
  cache_dir: Path,
  legacy_cache: Path | None = None,
) -> None:
  api.file.rmtree('Clobber bazel cache', cache_dir)
  # Use `remove` (os.remove) rather than `rmtree` so convenience symlinks are
  # unlinked directly without walking live targets or leaving dangling links.
  for link in _CONVENIENCE_SYMLINKS:
    api.file.remove(f'Remove {link}', source_dir / link)
  api.file.remove('Remove MODULE.bazel.lock', source_dir / 'MODULE.bazel.lock')
  if legacy_cache and api.path.exists(legacy_cache):
    api.file.rmtree('Clobber legacy bazel cache', legacy_cache)


def _run_bazel_build(
  api: DEPS,
  bazel_cmd: list[Path | str],
  bazel_root: Path,
  in_progress_file: Path,
) -> None:
  api.file.ensure_directory('Ensure bazel cache dir', bazel_root)
  api.file.write_text('Mark bazel cache in progress', in_progress_file, '1')
  infra_failed = False
  try:
    api.step(
      'Bazel build', bazel_cmd + ['build', '--verbose_failures', ':v8ci']
    )
  except api.step.InfraFailure:
    infra_failed = True
    raise
  finally:
    try:
      api.step('Bazel shutdown', bazel_cmd + ['shutdown'])
    except api.step.StepFailure:
      # Do not let a shutdown failure mask an InfraFailure (e.g. cancellation)
      # and trigger a retry; leave `in_progress_file` so the next run clobbers.
      if not infra_failed:
        raise
    else:
      # Only clear the marker if shutdown completed cleanly; otherwise the next
      # build will treat the cache as potentially corrupted and clobber it.
      api.file.remove('Clear bazel cache in progress', in_progress_file)


def _cleanup_sandbox_trash(api: DEPS, bazel_root: Path) -> None:
  # `bazel shutdown` interrupts Bazel's async sandbox tree deletion threads,
  # leaving `_moved_trash_dir` behind; remove it so it cannot grow across runs.
  trash_dirs = api.file.glob_paths(
    'Find bazel sandbox trash', bazel_root, '*/sandbox/_moved_trash_dir'
  )
  for i, trash_dir in enumerate(trash_dirs):
    suffix = f' ({i + 1})' if len(trash_dirs) > 1 else ''
    api.file.rmtree(f'Remove bazel sandbox trash{suffix}', trash_dir)


def _run_incremental(
  api: DEPS,
  bazel: Path,
  source_dir: Path,
  cache_dir: Path,
  legacy_cache: Path,
) -> None:
  # Keep Bazel's output_user_root inside the per-builder cache (a sibling of
  # `v8/`) so branches/builders sharing a bot do not collide on ~/.cache/bazel
  # and Swarming tracks the disk usage.
  bazel_root = cache_dir / 'root'
  stamp_file = cache_dir / 'stamp'
  in_progress_file = cache_dir / 'in_progress'
  bazel_cmd: list[Path | str] = [bazel, f'--output_user_root={bazel_root}']

  stamp_paths = [source_dir.joinpath(*p.split('/')) for p in _STAMP_INPUTS]
  # `compute_hash` silently skips nonexistent paths; fail safe by warning and
  # clobbering if a stamp input is renamed or absent (e.g. on older branches).
  missing_inputs = [
    rel
    for rel, full in zip(_STAMP_INPUTS, stamp_paths)
    if not api.path.exists(full)
  ]
  stamp = ''
  clobber_reason: str | None = None
  if missing_inputs:
    api.step.empty(
      'Missing bazel cache stamp inputs',
      status=api.step.WARNING,
      step_text=', '.join(missing_inputs),
      raise_on_failure=False,
    )
    clobber_reason = 'missing stamp inputs'
  else:
    raw_stamp = api.file.compute_hash(
      'Compute bazel cache stamp',
      stamp_paths,
      source_dir,
      test_data='stamp-new',
    )
    stamp = f'{_STAMP_VERSION}:{raw_stamp}'
    if api.path.exists(in_progress_file):
      clobber_reason = 'previous build did not shut down cleanly'
    elif not api.path.exists(stamp_file):
      clobber_reason = 'missing cache stamp'
    else:
      prev_stamp = api.file.read_text(
        'Read bazel cache stamp',
        stamp_file,
        test_data=f'{_STAMP_VERSION}:stamp-new',
      ).strip()
      if prev_stamp != stamp:
        clobber_reason = 'cache stamp changed'

  clobbered = clobber_reason is not None
  if clobbered:
    with api.step.nest(f'Clobber bazel ({clobber_reason})'):
      _clobber(api, source_dir, cache_dir, legacy_cache)

  infra_failed = False
  try:
    try:
      _run_bazel_build(api, bazel_cmd, bazel_root, in_progress_file)
    except api.step.InfraFailure:
      raise
    except api.step.StepFailure:
      if clobbered:
        raise
      # Retry once from a clean cache so stale incremental state cannot block
      # CQ.
      clobbered = True
      with api.step.nest('Retry after clobber'):
        _clobber(api, source_dir, cache_dir, legacy_cache)
        _run_bazel_build(api, bazel_cmd, bazel_root, in_progress_file)
  except api.step.InfraFailure:
    infra_failed = True
    raise
  finally:
    # Skip post-build bookkeeping on InfraFailure (e.g. cancellation) or if
    # shutdown did not finish cleanly (the next run will clobber `cache_dir`).
    if not infra_failed and not api.path.exists(in_progress_file):
      # Persist the stamp after a clean shutdown on cold/retried builds even on
      # a normal StepFailure, so a broken CL does not force the next healthy CL
      # to rebuild from scratch.
      if clobbered and not missing_inputs:
        api.file.write_text('Write bazel cache stamp', stamp_file, stamp)
      if api.path.exists(bazel_root):
        _cleanup_sandbox_trash(api, bazel_root)


def RunSteps(api: DEPS, props: InputProperties) -> None:
  api.gclient.set_config('v8_with_bazel')
  api.chromium.set_config('v8')
  update_result = api.v8.checkout()
  source_dir = update_result.source_root.path
  build_dir = api.v8.build_dir(source_dir)
  api.v8.runhooks(source_dir, build_dir)

  bazel = source_dir.joinpath('tools', 'bazel', 'bazel')
  clang = source_dir.joinpath(
    'third_party', 'llvm-build', 'Release+Asserts', 'bin'
  )
  clang_bin = clang / 'clang'
  clang_xx_bin = clang / 'clang++'
  cache_dir = source_dir.parent / 'bazel_cache'
  legacy_cache = api.path.home_dir.joinpath('.cache', 'bazel')
  with api.context(
    cwd=source_dir,
    env={'BAZEL_COMPILER': 'clang', 'CC': clang_bin, 'CXX': clang_xx_bin},
    env_prefixes={'PATH': [clang, api.v8.depot_tools_path(source_dir)]},
  ):
    if props.incremental_cache:
      _run_incremental(api, bazel, source_dir, cache_dir, legacy_cache)
      return

    # TODO(https://crbug.com/42203461): Keep full clobber as the default (e.g.
    # for CI canary builds) while incremental caching rolls out on trybots.
    api.file.rmtree('Clobber bin dir', source_dir / 'bazel-bin')
    api.file.rmtree('Clobber out dir', source_dir / 'bazel-out')
    api.file.rmtree('Clobber bazel cache', legacy_cache)
    # Clean up leftovers if a builder is rolled back from incremental_cache.
    if api.path.exists(cache_dir):
      api.file.rmtree('Clobber incremental bazel cache', cache_dir)
    lockfile = source_dir / 'MODULE.bazel.lock'
    if api.path.exists(lockfile):
      api.file.remove('Remove MODULE.bazel.lock', lockfile)

    try:
      api.step('Bazel build', [bazel, 'build', '--verbose_failures', ':v8ci'])
    finally:
      api.step('Bazel shutdown', [bazel, 'shutdown'])


def GenTests(api: TEST_DEPS):
  source_dir = api.path.cache_dir / 'builder' / 'v8'
  cache_dir = api.path.cache_dir / 'builder' / 'bazel_cache'
  stamp_file = cache_dir / 'stamp'
  in_progress_file = cache_dir / 'in_progress'
  legacy_cache = api.path.home_dir / '.cache' / 'bazel'
  stamp_inputs = [source_dir.joinpath(*p.split('/')) for p in _STAMP_INPUTS]

  yield api.test(
    'basic',
    api.post_process(
      post_process.Filter(
        'Bazel build', 'Bazel shutdown', 'Clobber bazel cache'
      )
    ),
    status='SUCCESS',
  )

  yield api.test(
    'basic_rollback_cleanup',
    api.path.exists(cache_dir, source_dir / 'MODULE.bazel.lock'),
    api.post_process(
      post_process.MustRun,
      'Clobber incremental bazel cache',
      'Remove MODULE.bazel.lock',
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_cold_with_legacy_cache',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, legacy_cache),
    api.override_step_data(
      'Find bazel sandbox trash',
      api.file.glob_paths(['abc123/sandbox/_moved_trash_dir']),
    ),
    api.post_process(
      post_process.MustRun,
      'Clobber bazel (missing cache stamp).Clobber bazel cache',
      'Clobber bazel (missing cache stamp).Remove bazel-bin',
      'Clobber bazel (missing cache stamp).Remove bazel-out',
      'Clobber bazel (missing cache stamp).Remove bazel-testlogs',
      'Clobber bazel (missing cache stamp).Remove bazel-v8',
      'Clobber bazel (missing cache stamp).Remove MODULE.bazel.lock',
      'Clobber bazel (missing cache stamp).Clobber legacy bazel cache',
      'Write bazel cache stamp',
      'Remove bazel sandbox trash',
    ),
    api.post_process(
      post_process.LogEquals, 'Write bazel cache stamp', 'stamp', 'v1:stamp-new'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'Bazel build',
      ['--output_user_root=[CACHE]/builder/bazel_cache/root'],
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_warm_hit',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file),
    api.override_step_data(
      'Find bazel sandbox trash',
      api.file.glob_paths(
        [
          'abc123/sandbox/_moved_trash_dir',
          'def456/sandbox/_moved_trash_dir',
        ]
      ),
    ),
    api.post_process(post_process.DoesNotRunRE, r'^Clobber bazel'),
    api.post_process(
      post_process.MustRunInOrder,
      'Mark bazel cache in progress',
      'Bazel build',
      'Bazel shutdown',
      'Clear bazel cache in progress',
    ),
    api.post_process(post_process.DoesNotRun, 'Write bazel cache stamp'),
    api.post_process(
      post_process.MustRun,
      'Remove bazel sandbox trash (1)',
      'Remove bazel sandbox trash (2)',
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_stamp_changed',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file),
    api.override_step_data(
      'Read bazel cache stamp', api.file.read_text('v1:stamp-old')
    ),
    api.post_process(
      post_process.MustRun,
      'Clobber bazel (cache stamp changed).Clobber bazel cache',
      'Write bazel cache stamp',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Clobber bazel (cache stamp changed).Clobber legacy bazel cache',
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_missing_stamp_input',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs[1:], stamp_file),
    api.post_process(
      post_process.StepWarning, 'Missing bazel cache stamp inputs'
    ),
    api.post_process(
      post_process.StepTextEquals, 'Missing bazel cache stamp inputs', 'DEPS'
    ),
    api.post_process(
      post_process.MustRun,
      'Clobber bazel (missing stamp inputs).Clobber bazel cache',
    ),
    api.post_process(post_process.DoesNotRun, 'Write bazel cache stamp'),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_unclean_previous_run',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file, in_progress_file),
    api.post_process(
      post_process.MustRun,
      'Clobber bazel (previous build did not shut down cleanly)'
      '.Clobber bazel cache',
      'Write bazel cache stamp',
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_warm_failure_retry_succeeds',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file),
    api.step_data('Bazel build', retcode=1),
    api.post_process(
      post_process.MustRun,
      'Retry after clobber.Clobber bazel cache',
      'Retry after clobber.Bazel build',
      'Retry after clobber.Bazel shutdown',
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='SUCCESS',
  )

  yield api.test(
    'incremental_warm_failure_retry_fails',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file),
    api.step_data('Bazel build', retcode=1),
    api.step_data('Retry after clobber.Bazel build', retcode=1),
    api.post_process(
      post_process.MustRun,
      'Retry after clobber.Clobber bazel cache',
      'Retry after clobber.Bazel build',
      'Retry after clobber.Bazel shutdown',
      'Retry after clobber.Clear bazel cache in progress',
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='FAILURE',
  )

  yield api.test(
    'incremental_cold_failure_no_retry',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs),
    api.step_data('Bazel build', retcode=1),
    api.post_process(post_process.DoesNotRunRE, r'^Retry after clobber'),
    api.post_process(
      post_process.DoesNotRun,
      'Clobber bazel (missing cache stamp).Clobber legacy bazel cache',
    ),
    api.post_process(
      post_process.MustRun,
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='FAILURE',
  )

  yield api.test(
    'incremental_cold_shutdown_failure',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs),
    api.step_data('Bazel shutdown', retcode=1),
    api.post_process(post_process.MustRun, 'Mark bazel cache in progress'),
    api.post_process(
      post_process.DoesNotRun,
      'Clear bazel cache in progress',
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='FAILURE',
  )

  yield api.test(
    'incremental_cold_infra_failure_no_stamp',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs),
    api.step_data('Bazel build', cancel=True),
    api.post_process(
      post_process.DoesNotRun,
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='INFRA_FAILURE',
  )

  yield api.test(
    'incremental_warm_infra_failure_shutdown_failure_no_retry',
    api.properties(InputProperties(incremental_cache=True)),
    api.path.exists(*stamp_inputs, stamp_file),
    api.step_data('Bazel build', cancel=True),
    api.step_data('Bazel shutdown', retcode=1),
    api.post_process(post_process.DoesNotRunRE, r'^Retry after clobber'),
    api.post_process(
      post_process.DoesNotRun,
      'Clear bazel cache in progress',
      'Write bazel cache stamp',
      'Find bazel sandbox trash',
    ),
    api.post_process(post_process.DropExpectation),
    status='INFRA_FAILURE',
  )
