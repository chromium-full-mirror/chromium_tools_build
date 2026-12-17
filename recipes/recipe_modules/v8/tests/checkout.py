# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Tests which revision api.v8.checkout passes to bot_update."""

from __future__ import annotations

from recipe_engine.post_process import DropExpectation, StepCommandContains

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import v8
from RECIPE_MODULES.depot_tools import gclient
from RECIPE_MODULES.recipe_engine import buildbucket, properties


@dataclass
class DEPS(RecipeScriptApi):
  gclient: gclient.API
  properties: properties.API
  v8: v8.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  properties: properties.TEST_API
  v8: v8.TEST_API


INPUT_REVISION = 'a' * 40
EXPLICIT_REVISION = 'b' * 40
RELEASE_BRANCH = 'refs/branch-heads/1.2'


def RunSteps(api: DEPS):
  api.gclient.set_config('v8')
  api.v8.checkout(
    api.properties.get('explicit_revision'),
    ignore_input_commit=api.properties.get('ignore_input_commit', False),
  )


def GenTests(api: TEST_DEPS):

  def test(name, expected_revision, *checks, **props):
    return api.test(
      name,
      # A build with an input commit on a release branch.
      api.buildbucket.ci_build(
        project='v8',
        git_repo='https://chromium.googlesource.com/v8/v8',
        git_ref=RELEASE_BRANCH,
        revision=INPUT_REVISION,
      ),
      api.properties(**props),
      api.post_process(
        StepCommandContains,
        'bot_update',
        ['--revision', f'v8@{expected_revision}'],
      ),
      *checks,
      api.post_process(DropExpectation),
    )

  # By default, the revision and the branch come from the input commit.
  yield test('input_commit', f'{RELEASE_BRANCH}:{INPUT_REVISION}')

  # An explicit revision has precedence, but is still qualified with the
  # branch of the input commit.
  yield test(
    'explicit_revision',
    f'{RELEASE_BRANCH}:{EXPLICIT_REVISION}',
    explicit_revision=EXPLICIT_REVISION,
  )

  def test_ignoring_input_commit(name, expected_revision, **props):
    return test(
      name,
      expected_revision,
      # Nothing from the input commit is passed to bot_update.
      api.v8.check_not_in_any_arg('bot_update', INPUT_REVISION),
      api.v8.check_not_in_any_arg('bot_update', RELEASE_BRANCH),
      ignore_input_commit=True,
      **props,
    )

  # When ignoring the input commit, HEAD is checked out by default.
  yield test_ignoring_input_commit('ignore_input_commit', 'HEAD')

  # When ignoring the input commit, an explicit revision is used as is. It is
  # not qualified with the branch of the input commit.
  yield test_ignoring_input_commit(
    'ignore_input_commit_explicit_revision',
    EXPLICIT_REVISION,
    explicit_revision=EXPLICIT_REVISION,
  )
