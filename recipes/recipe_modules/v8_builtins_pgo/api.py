# Copyright 2024 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import re

from recipe_engine import recipe_api

from .builders import (
  V8CiBuilder,
  V8PerfTryBuilder,
  V8TryBuilder,
  V8VersionTagBuilder,
)

V8_GITILES_HOST = 'chromium.googlesource.com'
V8_GITILES_PROJECT = 'v8/v8'
COMMIT_HASH_RE = re.compile(r'[0-9a-f]{40}')


class V8BuiltinsPgoApi(recipe_api.RecipeApi):
  def run(
    self,
    max_parallel_versions=None,
    version_number_cutoff=None,
    compilators=None,
    swarming_service_account=None,
  ):
    max_parallel_versions = max_parallel_versions or 5
    # Versions before 15.0 are not profiled anymore. Their tags are being
    # deleted (b/590785132), which must not trigger regenerating profiles.
    version_number_cutoff = version_number_cutoff or (15, 0)

    builder = self.get_builder(
      max_parallel_versions,
      version_number_cutoff,
      compilators,
      swarming_service_account,
    )
    return builder.run()

  def get_builder(
    self,
    max_parallel_versions,
    version_number_cutoff,
    compilators,
    swarming_service_account,
  ):
    bucket = self.m.buildbucket.build.builder.bucket
    if bucket == 'ci-hp':
      # The highly-privileged builder either creates the profiles for new
      # versions or takes the CI path for a requested commit, which doesn't
      # upload or tag anything. It never supports patches or revision
      # overrides. Those are for the try builders.
      self.m.v8.reject_checkout_overrides(allow_input_commit=True)
      self._reject_unexpected_input_commit()

    commit_id = self.m.buildbucket.gitiles_commit.id
    if commit_id:
      return V8CiBuilder(
        self.m, compilators, commit_id, swarming_service_account
      )

    changes = self.m.buildbucket.build.input.gerrit_changes
    if changes and changes[0].project == 'v8/v8':
      return V8TryBuilder(
        self.m, compilators, changes[0], swarming_service_account
      )

    if changes and changes[0].project == 'v8/v8-perf':
      return V8PerfTryBuilder(
        self.m, compilators, changes[0], swarming_service_account
      )

    if bucket == 'ci-hp':
      return V8VersionTagBuilder(
        self.m,
        compilators,
        max_parallel_versions,
        version_number_cutoff,
        swarming_service_account,
      )

    assert False, f'Invalid builder config for bucket {bucket}'

  def _reject_unexpected_input_commit(self):
    """Fails the build if the input commit is not a commit hash in V8.

    The commit is passed on as revision to the compilators. Any ref, like
    the ref of an unreviewed change, would be fetched and built there.
    """
    commit = self.m.buildbucket.gitiles_commit
    if not commit.id:
      return
    if (
      commit.host != V8_GITILES_HOST
      or commit.project != V8_GITILES_PROJECT
      or not COMMIT_HASH_RE.fullmatch(commit.id)
    ):
      self.m.step.empty(
        'invalid build input',
        status=self.m.step.FAILURE,
        step_text=(
          'This builder only supports a full commit hash of '
          f'{V8_GITILES_HOST}/{V8_GITILES_PROJECT} as gitiles_commit.'
        ),
      )
