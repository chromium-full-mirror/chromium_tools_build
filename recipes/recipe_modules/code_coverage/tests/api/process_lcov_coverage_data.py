# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Tests for |process_lcov_coverage_data| API."""

from __future__ import annotations

from dataclasses import dataclass

from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import code_coverage
from RECIPE_MODULES.depot_tools import gclient
from RECIPE_MODULES.recipe_engine import buildbucket, json, path, raw_io


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  code_coverage: code_coverage.API
  gclient: gclient.API
  json: json.API
  path: path.API
  raw_io: raw_io.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  json: json.TEST_API
  path: path.TEST_API
  raw_io: raw_io.TEST_API


def RunSteps(api: DEPS):
  api.gclient.set_config('crossbench')
  source_dir = api.path.start_dir / 'crossbench'
  api.code_coverage.source_dir = source_dir
  lcov_file = api.path.mkdtemp('cov') / 'lcov.info'
  api.code_coverage.process_lcov_coverage_data(source_dir, lcov_file)


def GenTests(api: TEST_DEPS):
  def try_test(name, *steps):
    return api.test(
      name,
      api.buildbucket.try_build(
        project='crossbench',
        builder='e2e Linux x64 Try',
        git_repo='https://chromium.googlesource.com/crossbench',
      ),
      *steps,
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
    )

  yield api.test(
    'non_try_build_noop',
    api.post_process(post_process.DoesNotRun, 'Process coverage data'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'unsupported_project',
    api.buildbucket.try_build(
      project='other',
      git_repo='https://chromium.googlesource.com/unsupported/repo',
    ),
    api.post_process(
      post_process.MustRun,
      'skip processing coverage data, project(s) '
      'chromium-review.googlesource.com/unsupported/repo is(are) unsupported',
    ),
    api.post_process(post_process.DoesNotRun, 'Process coverage data'),
    api.post_process(post_process.DropExpectation),
  )

  yield try_test(
    'basic',
    api.step_data(
      'Process coverage data.get affected files for coverage',
      stdout=api.raw_io.output_text(
        'crossbench/cli.py\ntests/crossbench/test_cli.py\nREADME.md\n'
      ),
    ),
    api.post_process(
      post_process.StepCommandContains,
      'Process coverage data.generate line number mapping from bot to Gerrit',
      ['--project', 'crossbench', '--base-checkout-path', 'crossbench'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'Process coverage data.generate line number mapping from bot to Gerrit',
      ['--project-checkout-path', 'crossbench', 'crossbench/cli.py'],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'Process coverage data.generate line number mapping from bot to Gerrit',
      ['README.md'],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'Process coverage data.generate line number mapping from bot to Gerrit',
      ['tests/crossbench/test_cli.py'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'Process coverage data.Generate coverage metadata',
      ['--lcov-file', '[CLEANUP]/cov_tmp_1/lcov.info'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'Process coverage data.Generate coverage metadata',
      ['--source-files', 'crossbench/cli.py'],
    ),
    api.post_process(
      post_process.MustRun,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
    api.post_process(
      post_process.MustRun,
      'Process coverage data.Set builder output properties',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'coverage_gs_bucket',
      'code-coverage-data',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'mimic_builder_names',
      ['e2e Linux x64 Try'],
    ),
  )

  yield try_test(
    'no_eligible_files',
    api.step_data(
      'Process coverage data.get affected files for coverage',
      stdout=api.raw_io.output_text(
        'README.md\ntests/crossbench/test_cli.py\n'
      ),
    ),
    api.post_process(
      post_process.MustRun,
      'Process coverage data.'
      'skip processing lcov coverage data because '
      'no related source file changed',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.generate line number mapping from bot to Gerrit',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
  )

  yield try_test(
    'too_many_candidate_files',
    api.step_data(
      'Process coverage data.get affected files for coverage',
      stdout=api.raw_io.output_text(
        '\n'.join(f'crossbench/f{i}.py' for i in range(205)) + '\n'
      ),
    ),
    api.post_process(
      post_process.MustRun,
      'Process coverage data.'
      'skip processing coverage data because >200 files are modified',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.generate line number mapping from bot to Gerrit',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Set builder output properties',
    ),
  )

  yield try_test(
    'no_coverage_for_modified_files',
    api.step_data(
      'Process coverage data.Generate coverage metadata',
      api.json.output({'generated': False}),
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Set builder output properties',
    ),
  )

  yield try_test(
    'metadata_generation_failure',
    api.step_data(
      'Process coverage data.Generate coverage metadata',
      retcode=1,
    ),
    api.post_process(
      post_process.PropertyEquals,
      'process_coverage_data_failure',
      True,
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Set builder output properties',
    ),
  )

  yield try_test(
    'rebase_failure',
    api.step_data(
      'Process coverage data.generate line number mapping from bot to Gerrit',
      retcode=1,
    ),
    api.post_process(
      post_process.PropertyEquals,
      'process_coverage_data_failure',
      True,
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Generate coverage metadata',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Set builder output properties',
    ),
  )

  yield try_test(
    'upload_failure',
    api.step_data(
      'Process coverage data.gsutil Upload coverage artifacts',
      retcode=1,
    ),
    api.post_process(
      post_process.StepException,
      'Process coverage data.gsutil Upload coverage artifacts',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'process_coverage_data_failure',
      True,
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Process coverage data.Set builder output properties',
    ),
  )
