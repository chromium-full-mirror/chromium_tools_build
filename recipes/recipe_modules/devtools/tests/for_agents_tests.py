# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from recipe_engine import post_process
from RECIPE_MODULES.build.devtools.commons import SwarmingTrigger
from RECIPE_MODULES.build.devtools.for_agents_tests_runner import (
  ForAgentsTests,
  LAST_PRE_FOR_AGENTS_BRANCH,
)

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium, chromium_swarming, devtools
from RECIPE_MODULES.depot_tools import tryserver
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  file,
  path,
  platform,
  properties,
  raw_io,
  resultdb,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  chromium: chromium.API
  chromium_swarming: chromium_swarming.API
  devtools: devtools.API
  file: file.API
  path: path.API
  platform: platform.API
  properties: properties.API
  raw_io: raw_io.API
  resultdb: resultdb.API
  step: step.API
  tryserver: tryserver.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  properties: properties.TEST_API


def RunSteps(api: DEPS):
  builder_config = api.properties.get('builder_config', 'Release')
  api.devtools.configure(builder_config, is_official_build=False)
  api.devtools.update()

  trigger = SwarmingTrigger(api, '1234567/890')
  runner = ForAgentsTests(
    api,
    trigger,
    builder_config,
    step_name='For Agents Tests',
  )

  if not runner.skip():
    runner.trigger()
    runner.process_results()

  if 'test_names' in api.properties:
    test_names = api.properties['test_names']
    runner.trigger_exoneration(test_names)
    runner.process_exoneration_results(test_names)

  if 'touched_tests' in api.properties:
    touched = api.properties['touched_tests']
    runner.trigger_flake_detection(touched)
    runner.process_flake_detection_results(touched)

  api.step.empty(str(runner.owns_test('for_agents/tests/foo.test.ts')))
  return runner.results.raw_result()


def GenTests(api: TEST_DEPS):
  git_repo = 'https://chromium.googlesource.com/devtools/devtools-frontend'

  def try_build(builder='linux'):
    return api.buildbucket.try_build(
      project='devtools',
      builder=builder,
      git_repo=git_repo,
      change_number=91827,
      patch_set=1,
    )

  yield api.test('basic', try_build())

  yield api.test(
    'skip_debug',
    try_build(),
    api.properties(builder_config='Debug'),
    api.post_process(post_process.DoesNotRun, 'Trigger For Agents Tests'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'skip_old_release_branch',
    api.buildbucket.ci_build(
      project='devtools',
      builder='Stand-alone Linux',
      git_repo=git_repo,
      git_ref='refs/branch-heads/8154',
    ),
    api.post_process(post_process.DoesNotRun, 'Trigger For Agents Tests'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'run_new_release_branch',
    api.buildbucket.ci_build(
      project='devtools',
      builder='Stand-alone Linux',
      git_repo=git_repo,
      git_ref=f'refs/heads/chromium/{LAST_PRE_FOR_AGENTS_BRANCH + 1}',
    ),
    api.post_process(post_process.MustRun, 'Trigger For Agents Tests'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'exonerate',
    try_build(),
    api.properties(
      test_names={'for_agents_tests': ['for_agents/tests/foo.test.ts:test1']}
    ),
    api.post_process(
      post_process.MustRun,
      'Trigger For Agents Tests (rerun)',
      'For Agents Tests (rerun)',
    ),
    api.post_process(
      post_process.DoesNotRun,
      (
        'Trigger For Agents Tests (rerun).'
        '[trigger] For Agents Tests (rerun) (Shard #1) on Ubuntu-22.04'
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'flake_detection',
    try_build(),
    api.properties(touched_tests=['for_agents/tests/foo.test.ts']),
    api.post_process(
      post_process.MustRun,
      'Trigger For Agents Tests (flake detection)',
      'For Agents Tests (flake detection)',
    ),
    api.post_process(post_process.DropExpectation),
  )
