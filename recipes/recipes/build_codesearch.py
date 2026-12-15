# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

import datetime
import re
import textwrap

from recipe_engine.post_process import (
  DoesNotRun,
  DropExpectation,
  MustRun,
  StatusFailure,
  StatusSuccess,
  StepCommandContains,
  StepCwdEquals,
  StepEnvContains,
)
from packaging.version import parse

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium
from RECIPE_MODULES.infra import codesearch
from RECIPE_MODULES.depot_tools import (
  bot_update,
  gclient,
  git,
  gsutil,
)
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  cipd,
  context,
  file,
  golang,
  path,
  platform,
  properties,
  step,
  time,
)


@dataclass
class DEPS(RecipeScriptApi):
  bot_update: bot_update.API
  buildbucket: buildbucket.API
  chromium: chromium.API
  codesearch: codesearch.API
  context: context.API
  cipd: cipd.API
  file: file.API
  gclient: gclient.API
  git: git.API
  golang: golang.API
  gsutil: gsutil.API
  path: path.API
  platform: platform.API
  properties: properties.API
  step: step.API
  time: time.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  file: file.TEST_API
  path: path.TEST_API
  platform: platform.TEST_API


MODULE_RE = re.compile(r'^module\s+([^\s#]+)', re.MULTILINE)
GO_VERSION_RE = re.compile(r'^go (\d+\.\d+(?:\.\d+)?)$', re.MULTILINE)


def RunSteps(api: DEPS):
  kythe_bin = api.codesearch.ensure_kythe().joinpath(
    'extractors', 'go_extractor'
  )
  c = api.gclient.make_config()
  soln = c.solutions.add()
  soln.name = 'build'
  soln.url = 'https://chromium.googlesource.com/build.git'
  soln.revision = 'HEAD'
  api.gclient.c = c

  checkout_dir = api.path.cache_dir / 'builder'
  api.file.ensure_directory('ensure builder dir', checkout_dir)

  with api.context(cwd=checkout_dir):
    result = api.bot_update.ensure_checkout()
    kzip_name = '%s.kzip' % result.properties['got_revision']

  build_dir = checkout_dir / 'build'
  go_mod_files = api.file.glob_paths(
    'find go.mod files',
    build_dir,
    '*/go.mod',
  )
  if not go_mod_files:
    raise api.step.StepFailure('No go.mod files found in the repository.')

  modules = []
  go_version = '1.26'
  for mod_file in go_mod_files:
    mod_text = api.file.read_text('read %s' % mod_file, mod_file)
    match = MODULE_RE.search(mod_text)
    if not match:
      raise api.step.StepFailure('Did not detect Modules for %s' % mod_file)
    mod_dir = api.path.dirname(mod_file)
    modules.append(
      (mod_dir, api.path.basename(mod_dir), match.group(1) + '/...')
    )
    match = GO_VERSION_RE.search(mod_text)
    if not match:
      raise api.step.StepFailure('Did not detect Go version for %s' % mod_file)
    go_version = max(go_version, match.group(1), key=parse)

  # Download pre-built 3pp static libseccomp for linux-amd64,
  # needed for siso-tap
  seccomp_dir = api.path.mkdtemp('libseccomp')
  seccomp_ensure = build_dir / 'siso-tap' / 'libseccomp.ensure'
  api.cipd.ensure(seccomp_dir, seccomp_ensure)
  base_env = {
    'KYTHE_ROOT_DIRECTORY': build_dir,
    'GOWORK': 'off',
    'CGO_ENABLED': '1',
    'CGO_CFLAGS': f'-I{seccomp_dir}/include',
    'CGO_LDFLAGS': f'-L{seccomp_dir}/lib -lseccomp',
    'GODEBUG': 'http2client=0',
  }
  env_prefixes = {
    'PKG_CONFIG_PATH': [seccomp_dir / 'lib' / 'pkgconfig'],
  }

  kzip_dir = api.path.mkdtemp('go_kzips')

  @api.time.exponential_retry(retries=2, delay=datetime.timedelta(seconds=5))
  def _generate_go_kzip(mod_name, target, mod_kzip):
    api.step(
      f'generate go kzip ({mod_name})',
      [
        kythe_bin,
        '--corpus',
        'chromium.googlesource.com/build//main',
        '--use_default_corpus_for_stdlib=true',
        '--use_default_corpus_for_deps=true',
        '--output',
        mod_kzip,
        target,
      ],
    )

  # Extract each module against its own go.mod rather than creating a repo-wide
  # go.work. KYTHE_ROOT_DIRECTORY keeps extracted paths relative to build_dir.
  mod_kzips = []
  with (
    api.golang(version=go_version),
    api.context(env=base_env, env_prefixes=env_prefixes),
  ):
    for mod_dir, mod_name, target in modules:
      mod_kzip = kzip_dir / f'{mod_name}.kzip'
      with api.context(cwd=mod_dir):
        _generate_go_kzip(mod_name, target, mod_kzip)
      mod_kzips.append(mod_kzip)

  kzip_loc = api.codesearch.run_kzip_merge(*mod_kzips)

  api.gsutil.upload(
    name='upload kythe index pack',
    source=kzip_loc,
    bucket='chrome-codesearch',
    dest='build/%s' % kzip_name,
  )


def GenTests(api: TEST_DEPS):
  yield api.test(
    'basic',
    api.buildbucket.try_build(
      project='infra',
      builder='generic tester',
      git_repo='https://chromium.googlesource.com/build',
    ),
    api.platform('linux', 64),
    api.path.exists(api.path.cache_dir / 'builder' / 'build'),
    api.step_data(
      'find go.mod files',
      api.file.glob_paths(['siso/go.mod', 'kajiya/go.mod', 'bench/go.mod']),
    ),
    api.step_data(
      'read [CACHE]/builder/build/bench/go.mod',
      api.file.read_text(
        textwrap.dedent('''
              module go.chromium.org/build/bench
              go 1.25.9

              tool (
                google.golang.org/a/foo
                google.golang.org/b/bar
              )''')
      ),
    ),
    api.step_data(
      'read [CACHE]/builder/build/siso/go.mod',
      api.file.read_text(
        textwrap.dedent('''
              module go.chromium.org/build/siso
              go 1.26.2

              tool (
                google.golang.org/a/foo
                google.golang.org/b/bar
              )''')
      ),
    ),
    api.step_data(
      'read [CACHE]/builder/build/kajiya/go.mod',
      api.file.read_text(
        textwrap.dedent('''
              module go.chromium.org/build/kajiya
              go 1.26.1

              tool (
                google.golang.org/a/foo
                google.golang.org/b/bar
              )''')
      ),
    ),
    api.step_data('generate go kzip (siso)', retcode=1),
    api.post_process(
      StepCommandContains,
      'ensure_installed (2)',
      [
        '-root',
        '[CLEANUP]/libseccomp_tmp_1',
        '-ensure-file',
        '[CACHE]/builder/build/siso-tap/libseccomp.ensure',
      ],
    ),
    api.post_process(
      StepCommandContains,
      'ensure_installed (3)',
      ['infra/3pp/tools/go/${platform} version:3@1.26.2'],
    ),
    api.post_process(
      DoesNotRun,
      'remove existing go.work',
      'remove existing go.work.sum',
      'init go modules',
    ),
    *[
      check
      for mod in ('bench', 'kajiya', 'siso')
      for check in (
        api.post_process(
          StepCwdEquals,
          f'generate go kzip ({mod})',
          f'[CACHE]/builder/build/{mod}',
        ),
        api.post_process(
          StepEnvContains,
          f'generate go kzip ({mod})',
          {
            'KYTHE_ROOT_DIRECTORY': '[CACHE]/builder/build',
            'GOWORK': 'off',
          },
        ),
        api.post_process(
          StepCommandContains,
          f'generate go kzip ({mod})',
          [
            '--output',
            f'[CLEANUP]/go_kzips_tmp_1/{mod}.kzip',
            f'go.chromium.org/build/{mod}/...',
          ],
        ),
      )
    ],
    api.post_process(MustRun, 'generate go kzip (siso) (2)'),
    api.post_process(
      StepCommandContains,
      'merge kzips',
      [
        'merge',
        '--encoding',
        'PROTO',
        '--output',
        '[CLEANUP]/tmp_tmp_1',
        '[CLEANUP]/go_kzips_tmp_1/bench.kzip',
        '[CLEANUP]/go_kzips_tmp_1/kajiya.kzip',
        '[CLEANUP]/go_kzips_tmp_1/siso.kzip',
      ],
    ),
    api.post_process(
      StepCommandContains,
      'gsutil upload kythe index pack',
      ['[CLEANUP]/tmp_tmp_1'],
    ),
    api.post_process(StatusSuccess),
    api.post_process(DropExpectation),
  )

  yield api.test(
    'no_mod_files',
    api.buildbucket.try_build(
      project='infra',
      builder='generic tester',
      git_repo='https://chromium.googlesource.com/build',
    ),
    api.platform('linux', 64),
    api.post_process(StatusFailure),
    api.expect_status('FAILURE'),
    api.post_process(DropExpectation),
  )

  yield api.test(
    'malformed_mod_files',
    api.buildbucket.try_build(
      project='infra',
      builder='generic tester',
      git_repo='https://chromium.googlesource.com/build',
    ),
    api.platform('linux', 64),
    api.path.exists(api.path.cache_dir / 'builder' / 'build'),
    api.step_data(
      'find go.mod files',
      api.file.glob_paths(
        [
          'siso/go.mod',
        ]
      ),
    ),
    api.step_data(
      'read [CACHE]/builder/build/siso/go.mod',
      api.file.read_text(
        textwrap.dedent('''
              go 1.26.1

              tool (
                google.golang.org/a/foo
                google.golang.org/b/bar
              )''')
      ),
    ),
    api.post_process(StatusFailure),
    api.expect_status('FAILURE'),
    api.post_process(DropExpectation),
  )

  yield api.test(
    'malformed_mod_version',
    api.buildbucket.try_build(
      project='infra',
      builder='generic tester',
      git_repo='https://chromium.googlesource.com/build',
    ),
    api.platform('linux', 64),
    api.path.exists(api.path.cache_dir / 'builder' / 'build'),
    api.step_data(
      'find go.mod files',
      api.file.glob_paths(
        [
          'siso/go.mod',
        ]
      ),
    ),
    api.step_data(
      'read [CACHE]/builder/build/siso/go.mod',
      api.file.read_text(
        textwrap.dedent('''
              module go.chromium.org/build/kajiya

              tool (
                google.golang.org/a/foo
                google.golang.org/b/bar
              )''')
      ),
    ),
    api.post_process(StatusFailure),
    api.expect_status('FAILURE'),
    api.post_process(DropExpectation),
  )
