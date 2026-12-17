# Copyright 2024 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

from recipe_engine.post_process import (
  DoesNotRunRE,
  DropExpectation,
  MustRun,
)

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import v8_builtins_pgo
from RECIPE_MODULES.recipe_engine import buildbucket, properties


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  v8_builtins_pgo: v8_builtins_pgo.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  properties: properties.TEST_API


def RunSteps(api: DEPS):
  return api.v8_builtins_pgo.run(compilators=['x64'])


def GenTests(api: TEST_DEPS):
  yield api.test(
    'unsupported-bucket',
    api.buildbucket.ci_build(bucket='unsupported-bucket', revision=None),
    api.expect_exception('AssertionError'),
    api.post_process(DropExpectation),
  )

  # Builders are identified by project and bucket. A known bucket name in an
  # unknown project must not silently fall back to another project's setup.
  yield api.test(
    'unsupported-project',
    api.buildbucket.ci_build(
      project='unsupported-project', bucket='ci', revision='c0ffee15'
    ),
    api.expect_exception('AssertionError'),
    api.post_process(DropExpectation),
  )

  # The highly-privileged builder only builds what landed in V8. It supports
  # neither patches nor revision overrides. Those are for the try builders.
  # An input commit must be a full commit hash in the V8 repository.
  def rejected_on_highly_privileged_builder(name, *test_data):
    return api.test(
      name,
      *test_data,
      api.post_process(MustRun, 'invalid build input'),
      api.post_process(DoesNotRunRE, r'trigger compilators.*'),
      api.post_process(DoesNotRunRE, r'download benchmark code.*'),
      api.post_process(DropExpectation),
      api.expect_status('FAILURE'),
    )

  def ci_hp_build(**kwargs):
    kwargs.setdefault('git_repo', 'https://chromium.googlesource.com/v8/v8')
    return api.buildbucket.ci_build(
      project='v8-internal', bucket='ci-hp', **kwargs
    )

  yield rejected_on_highly_privileged_builder(
    'patch-on-highly-privileged-builder',
    api.buildbucket.try_build(
      project='v8-internal',
      bucket='ci-hp',
      git_repo='https://chromium.googlesource.com/v8/v8',
    ),
  )

  yield rejected_on_highly_privileged_builder(
    'revision-overrides-on-highly-privileged-builder',
    ci_hp_build(revision=None),
    api.properties(deps_revision_overrides={'v8': 'refs/changes/12/3456/1'}),
  )

  yield rejected_on_highly_privileged_builder(
    'ref-as-commit-on-highly-privileged-builder',
    ci_hp_build(revision='refs/changes/12/3456/1'),
  )

  yield rejected_on_highly_privileged_builder(
    'short-commit-on-highly-privileged-builder',
    ci_hp_build(revision='c0ffee15'),
  )

  yield rejected_on_highly_privileged_builder(
    'other-repo-on-highly-privileged-builder',
    ci_hp_build(
      git_repo='https://chromium.googlesource.com/v8/other',
      revision='c0ffee15' + '0' * 32,
    ),
  )

  yield rejected_on_highly_privileged_builder(
    'other-host-on-highly-privileged-builder',
    ci_hp_build(
      git_repo='https://example.googlesource.com/v8/v8',
      revision='c0ffee15' + '0' * 32,
    ),
  )
