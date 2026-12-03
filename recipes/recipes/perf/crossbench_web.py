# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
'''
Recipe for running Crossbench's web tests.
'''

from dataclasses import dataclass

from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.depot_tools import bot_update, gclient
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  context,
  path,
  resultdb,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  bot_update: bot_update.API
  buildbucket: buildbucket.API
  context: context.API
  gclient: gclient.API
  path: path.API
  resultdb: resultdb.API
  step: step.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API


_RUNNER = 'crossbench/tests/web/runner.py'


def _wrap_resultdb(api: DEPS, cmd):
  if api.resultdb.enabled:
    return api.resultdb.wrap(cmd)
  return cmd


def RunSteps(api: DEPS):
  api.gclient.set_config('crossbench')
  api.bot_update.ensure_checkout()
  api.gclient.runhooks()

  env = {
    # This doesn't handle packaging of node or npm: crossbench pulls those via
    # DEPS. This just ensures npm packages aren't unnecessarily redownloaded
    # across bot runs.
    'npm_config_cache': api.path.cache_dir / 'npmcache' / 'npm',
    # Workaround for Linux io_uring issues on GCE bots (b/409370331).
    'UV_USE_IO_URING': '0',
  }
  with api.context(env=env):
    api.step('Run Web Tests', _wrap_resultdb(api, ['vpython3', _RUNNER]))


def GenTests(api: TEST_DEPS):
  yield api.test(
    'basic',
    api.buildbucket.try_build(
      project='crossbench', builder='web Linux x64 Try'
    ),
  )
  yield api.test(
    'no-resultdb',
    api.post_process(
      post_process.StepCommandEquals,
      'Run Web Tests',
      ['vpython3', _RUNNER],
    ),
    api.post_process(post_process.DropExpectation),
  )
  yield api.test(
    'failure',
    api.buildbucket.try_build(
      project='crossbench', builder='web Linux x64 Try'
    ),
    api.step_data('Run Web Tests', retcode=1),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )
