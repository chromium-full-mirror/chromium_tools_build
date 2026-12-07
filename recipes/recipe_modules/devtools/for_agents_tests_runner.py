# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import re

from .test_runner_base import ExonerableTests

# for_agents/tests was wired into the root GN build and DEPS after
# chromium/8206 branched.
LAST_PRE_FOR_AGENTS_BRANCH = 8206
_RELEASE_BRANCH_RE = re.compile(
  r'^refs/(?:heads/chromium|branch-heads)/([0-9]+)(?:_[0-9]+)*$'
)


class ForAgentsTests(ExonerableTests):
  """Runs Node.js tests for for_agents (chrome-devtools-mcp) on Swarming."""

  def __init__(self, api, trigger, builder_config, step_name):
    super().__init__(
      api, trigger, builder_config, False, step_name, shard_count=4
    )

  def skip(self):
    if self.api.devtools.is_debug(self.builder_config):
      return True
    target_ref = (
      self.api.tryserver.gerrit_change_target_ref
      or self.api.buildbucket.gitiles_commit.ref
    )
    match = _RELEASE_BRANCH_RE.match(target_ref or '')
    if match and int(match.group(1)) <= LAST_PRE_FOR_AGENTS_BRANCH:
      return True
    return False

  @property
  def test_patterns(self):
    return ['for_agents/tests']

  def owns_test(self, test: str) -> bool:
    return test.startswith('for_agents/tests/') and test.endswith('.test.ts')

  @property
  def test_type_tag(self):
    return 'for_agents_tests'
