# Copyright 2021 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import base64

from recipe_engine import post_process
from PB.recipe_modules.build.chromium_orchestrator.properties import (
  InputProperties,
)

from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb
from RECIPE_MODULES.build import chromium_tests_builder_config as ctbc
from RECIPE_MODULES.depot_tools.tryserver import api as tryserver
from RECIPE_MODULES.build.chromium_tests_builder_config import try_spec  # noqa: F401
from RECIPE_MODULES.build.chromium_orchestrator.api import (
  COMPILATOR_SWARMING_TASK_COLLECT_STEP,
)
from RECIPE_MODULES.build.chromium_orchestrator.api import (
  BUILD_CANCELED_SUMMARY,
)

from PB.go.chromium.org.luci.resultdb.proto.v1 import common as resultdb_common
from PB.go.chromium.org.luci.resultdb.proto.v1 import resultdb as rdb_pb2
from PB.go.chromium.org.luci.resultdb.proto.v1 import (
  test_result as test_result_pb2,
)
from PB.go.chromium.org.luci.analysis.proto.v1 import test_history  # noqa: F401

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import (
  chromium,
  chromium_orchestrator,
  chromium_swarming,
  chromium_tests,
  chromium_tests_builder_config,
  code_coverage,
  filter as filter_module,
  flakiness,
  profiles,
  skylab,
  test_utils,
)
from RECIPE_MODULES.depot_tools import (
  gclient,
  gitiles,
  tryserver as tryserver_module,
)
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  cq,
  cv,
  file,
  json,
  luci_analysis,
  path,
  properties,
  raw_io,
  resultdb,
  runtime,
  step,
  swarming,
)


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  chromium: chromium.API
  chromium_orchestrator: chromium_orchestrator.API
  chromium_swarming: chromium_swarming.API
  chromium_tests: chromium_tests.API
  chromium_tests_builder_config: chromium_tests_builder_config.API
  code_coverage: code_coverage.API
  cq: cq.API
  cv: cv.API
  file: file.API
  filter: filter_module.API
  flakiness: flakiness.API
  gclient: gclient.API
  gitiles: gitiles.API
  json: json.API
  luci_analysis: luci_analysis.API
  path: path.API
  profiles: profiles.API
  properties: properties.API
  raw_io: raw_io.API
  resultdb: resultdb.API
  runtime: runtime.API
  skylab: skylab.API
  step: step.API
  swarming: swarming.API
  test_utils: test_utils.API
  tryserver: tryserver_module.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  chromium: chromium.TEST_API
  chromium_orchestrator: chromium_orchestrator.TEST_API
  chromium_swarming: chromium_swarming.TEST_API
  chromium_tests: chromium_tests.TEST_API
  chromium_tests_builder_config: chromium_tests_builder_config.TEST_API
  code_coverage: code_coverage.TEST_API
  cq: cq.TEST_API
  cv: cv.TEST_API
  file: file.TEST_API
  flakiness: flakiness.TEST_API
  json: json.TEST_API
  luci_analysis: luci_analysis.TEST_API
  path: path.TEST_API
  properties: properties.TEST_API
  raw_io: raw_io.TEST_API
  resultdb: resultdb.TEST_API
  runtime: runtime.TEST_API
  skylab: skylab.TEST_API
  swarming: swarming.TEST_API
  test_utils: test_utils.TEST_API
  tryserver: tryserver_module.TEST_API


def RunSteps(api: DEPS):
  assert api.tryserver.is_tryserver
  api.path.mock_add_paths(
    api.profiles.profile_dir().joinpath('overall-merged.profdata')
  )
  api.chromium_swarming.set_default_dimension('os', 'Linux')
  return api.chromium_orchestrator.trybot_steps()


def GenTests(api: TEST_DEPS):
  ctbc_api = api.chromium_tests_builder_config

  def ctbc_properties(**kwargs):
    return ctbc_api.properties(
      ctbc_api.properties_assembler_for_try_builder(**kwargs)
      .with_mirrored_builder(
        builder_group='fake-group',
        builder='fake-builder',
      )
      .with_mirrored_tester(
        builder_group='fake-group',
        builder='fake-tester',
      )
      .assemble()
    )

  def get_try_build(builder='fake-orchestrator'):
    return api.chromium.try_build(
      builder_group='fake-try-group',
      builder=builder,
      revision='d3advegg13',
      tags=api.buildbucket.tags(
        cq_equivalent_cl_group_key='12345', cq_attempt_key='67890'
      ),
    )

  yield api.test(
    'basic',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.StepCommandContains,
      'install infra/chromium/compilator_watcher.ensure_installed',
      [
        '-ensure-file',
        'infra/chromium/compilator_watcher/${platform} git_revision:e841fc',
      ],
    ),
    api.post_process(post_process.MustRun, 'set_output_gitiles_commit'),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.post_process(post_process.MustRun, 'ensure clang coverage tools'),
    api.post_process(post_process.MustRun, 'download src-side deps'),
    api.post_process(
      post_process.StepTextContains,
      'read test spec (fake-group.json)',
      ['[CLEANUP]/src/testing/buildbot/fake-group.json'],
    ),
    api.post_process(
      post_process.LogDoesNotContain,
      'trigger compilator (with patch)',
      'request',
      ['rts_model'],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'compilator steps (with patch)',
      ['-compilator-polling-timeout-sec'],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'compilator steps (with patch) (2)',
      ['-compilator-polling-timeout-sec'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'compilator_watcher_polling_timeout_sec',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
          compilator_watcher_polling_timeout_sec=10000,
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.StepCommandContains,
      'compilator steps (with patch)',
      ['-compilator-polling-timeout-sec', '10000'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'basic_branch',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.tryserver.gerrit_change_target_ref('refs/branch-heads/4472'),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'non_src_CL',
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium.try_build(
      builder='fake-orchestrator',
      git_repo='https://chromium.googlesource.com/v8/v8',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'basic_with_skylab',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      include_swarming_props=False,
      include_skylab_props=True,
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      skylab_tests=['lacros_all_tast_tests'],
    ),
    api.skylab.mock_wait_on_suites('lacros_all_tast_tests (with patch)', 1),
    api.override_step_data(
      'lacros_all_tast_tests results',
      stdout=api.raw_io.output_text(
        api.test_utils.rdb_results(
          'lacros_all_tast_tests', passing_tests=['Test.Two']
        )
      ),
    ),
    api.post_process(post_process.MustRun, 'set_output_gitiles_commit'),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(
      post_process.MustRun,
      ('test_pre_run (with patch).lacros_all_tast_tests (with patch).schedule'),
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.post_process(post_process.MustRun, 'download src-side deps'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'without_patch_compilator',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'without patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(post_process.DropExpectation),
  )

  base_cmd = ['./browser_tests']
  rts_filter = '--test-launcher-filter-file=gen/rts/browser_tests.filter'
  # Different from rts_filter so a stale with patch command line fails.
  wo_rts_filter = '--test-launcher-filter-file=gen/rts/wo/browser_tests.filter'
  yield api.test(
    'without_patch_compilator_rts',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_tests.read_targets_spec(
      'fake-group',
      {
        'fake-tester': {
          'gtest_tests': [
            {
              'name': 'browser_tests',
              'swarming': {'dimensions': {'os': 'Linux'}},
              'enable_rts_filtering': True,
            }
          ],
        },
      },
    ),
    api.chromium_orchestrator.override_compilator_steps(include_rts_props=True),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=False, include_rts_props=True
    ),
    api.step_data(
      'read command lines', api.file.read_json({'browser_tests': base_cmd})
    ),
    api.step_data(
      'read rts command lines',
      api.file.read_json({'browser_tests': base_cmd + [rts_filter]}),
    ),
    # The without patch run resets raw_cmd to the base command line first.
    api.step_data(
      'read command lines (2)', api.file.read_json({'browser_tests': base_cmd})
    ),
    api.step_data(
      'read rts command lines (2)',
      api.file.read_json({'browser_tests': base_cmd + [wo_rts_filter]}),
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'without patch', failures=['Test.One']
    ),
    api.post_check(
      api.swarming.check_triggered_request,
      'test_pre_run (with patch).[trigger] browser_tests (with patch)',
      lambda check, req: check(rts_filter in req[0].command),
    ),
    api.post_check(
      api.swarming.check_triggered_request,
      'test_pre_run (without patch).[trigger] browser_tests (without patch)',
      lambda check, req: check(wo_rts_filter in req[0].command),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'without_patch_compilator_skylab',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      include_swarming_props=False,
      include_skylab_props=True,
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_compilator_steps(
      include_swarming_props=False,
      include_skylab_props=True,
      with_patch=False,
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      skylab_tests=['lacros_all_tast_tests'],
    ),
    api.skylab.mock_wait_on_suites('lacros_all_tast_tests (with patch)', 1),
    api.skylab.mock_wait_on_suites('lacros_all_tast_tests (without patch)', 1),
    # with patch
    api.override_step_data(
      'lacros_all_tast_tests results',
      stdout=api.raw_io.output_text(
        api.test_utils.rdb_results(
          'lacros_all_tast_tests', failing_tests=['Test.Two']
        )
      ),
    ),
    # retry with patch
    api.override_step_data(
      'lacros_all_tast_tests results (2)',
      stdout=api.raw_io.output_text(
        api.test_utils.rdb_results(
          'lacros_all_tast_tests', failing_tests=['Test.Two']
        )
      ),
    ),
    # without patch
    api.override_step_data(
      'lacros_all_tast_tests results (3)',
      stdout=api.raw_io.output_text(
        api.test_utils.rdb_results(
          'lacros_all_tast_tests', failing_tests=['Test.Two']
        )
      ),
    ),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.MustRun,
      ('test_pre_run (with patch).lacros_all_tast_tests (with patch).schedule'),
    ),
    api.post_process(
      post_process.MustRun,
      (
        'test_pre_run (without patch).'
        'lacros_all_tast_tests (without patch).schedule'
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'without_patch_compilator_non_src_CL',
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium.try_build(
      builder='fake-orchestrator',
      git_repo='https://chromium.googlesource.com/v8/v8',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.chromium_orchestrator.override_compilator_steps(
      include_override_deps=True
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False, include_override_deps=True
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'without patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (without patch)',
      'request',
      ['deps_revision_overrides', 'src/v8'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'coverage_not_enabled',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.post_process(
      post_process.DoesNotRun, 'run tools/clang/scripts/update.py'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'clang_coverage_not_enabled',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_java_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(
      post_process.DoesNotRun, 'run tools/clang/scripts/update.py'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_builder_to_trigger_passed_in',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.post_process(
      post_process.DoesNotRun, 'trigger compilator (with patch)'
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'depend_on_footer_failure',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.step_data(
      'parse description',
      api.json.output(
        {tryserver.constants.CQ_DEPEND_FOOTER: 'chromium:123456'}
      ),
    ),
    api.expect_status('FAILURE'),
    api.post_process(
      post_process.SummaryMarkdownRE,
      r'Commit message footer Cq-Depend is not supported.*',
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'missing_compilator_watcher_git_revision',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.StepCommandContains,
      'install infra/chromium/compilator_watcher.ensure_installed',
      ['-ensure-file', 'infra/chromium/compilator_watcher/${platform} latest'],
    ),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'missing_compilator',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator_watcher_git_revision='e841fc'
        ),
      }
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'sub_build_canceled_status_and_in_global_shutdown',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.runtime.global_shutdown_on_step('get_invocation_instructions'),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.CANCELED, empty_props=True
    ),
    api.post_process(post_process.SummaryMarkdownRE, BUILD_CANCELED_SUMMARY),
    api.expect_status('CANCELED'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'dont_fetch_comp_build_if_canceled',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.runtime.global_shutdown_on_step('compilator gitiles_commit missing'),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.INFRA_FAILURE,
      empty_props=True,
      empty_gitiles_commit=True,
    ),
    api.post_process(post_process.DoesNotRun, 'fetch compilator build proto'),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'dont_collect_comp_task_if_not_ended',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.runtime.global_shutdown_on_step('download command lines'),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.DoesNotRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('CANCELED'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_full_run',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.chromium_tests_builder_config.try_build(
      builder_group='fake-group',
      builder='fake-tester',
      builder_db=ctbc.BuilderDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.BuilderSpec.create(
              chromium_config='chromium',
              gclient_config='chromium',
            ),
          }
        }
      ),
      try_db=ctbc.TryDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.TrySpec.create(
              mirrors=[
                ctbc.TryMirror.create(
                  builder_group='fake-group',
                  buildername='fake-tester',
                  tester='fake-tester',
                ),
              ]
            ),
          }
        }
      ),
      experiments=['chromium_rts.filter_file_analysis'],
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.cv(run_mode='FULL_RUN', top_level=True),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['$recipe_engine/cq', 'FULL_RUN', 'chromium_rts.filter_file_analysis'],
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.DropExpectation),
    api.expect_status('INFRA_FAILURE'),
  )

  yield api.test(
    'rts_skip_tests_forwarded',
    api.chromium_tests_builder_config.try_build(
      builder_group='fake-group',
      builder='fake-tester',
      builder_db=ctbc.BuilderDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.BuilderSpec.create(
              chromium_config='chromium',
              gclient_config='chromium',
            ),
          }
        }
      ),
      try_db=ctbc.TryDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.TrySpec.create(
              mirrors=[
                ctbc.TryMirror.create(
                  builder_group='fake-group',
                  buildername='fake-tester',
                  tester='fake-tester',
                ),
              ]
            ),
          }
        }
      ),
      experiments=['chromium_rts.filter_file_analysis'],
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.cv(run_mode='FULL_RUN', top_level=True),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests'], include_rts_props=True
    ),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['$recipe_engine/cq', 'FULL_RUN', 'chromium_rts.filter_file_analysis'],
    ),
    api.post_process(post_process.MustRun, 'download rts command lines'),
    api.post_process(post_process.DropExpectation),
    api.expect_status('INFRA_FAILURE'),
  )

  yield api.test(
    'rts_full_run_not_used',
    api.chromium_tests_builder_config.try_build(
      builder_group='fake-group',
      builder='fake-tester',
      builder_db=ctbc.BuilderDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.BuilderSpec.create(
              chromium_config='chromium',
              gclient_config='chromium',
            ),
          }
        }
      ),
      try_db=ctbc.TryDatabase.create(
        {
          'fake-group': {
            'fake-tester': ctbc.TrySpec.create(
              mirrors=[
                ctbc.TryMirror.create(
                  builder_group='fake-group',
                  buildername='fake-tester',
                  tester='fake-tester',
                ),
              ],
            ),
          }
        }
      ),
      experiments=['chromium_rts.filter_file_analysis'],
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.cq(run_mode='FULL_RUN', top_level=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.post_process(post_process.DoesNotRun, 'RTS was used'),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['$recipe_engine/cq', 'FULL_RUN'],
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_was_used'),
    api.post_process(post_process.DropExpectation),
    api.expect_status('INFRA_FAILURE'),
  )

  yield api.test(
    'rts_experimental_model_forwarded',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      revision='d3advegg13',
      experiments=['chromium_rts.experimental_model'],
      tags=api.buildbucket.tags(
        cq_equivalent_cl_group_key='12345', cq_attempt_key='67890'
      ),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['chromium_rts.experimental_model'],
    ),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_tests_to_trigger',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_steps(empty_props=True),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.DoesNotRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['fake-try-group', 'fake-compilator'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_shards',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(
      post_process.DoesNotRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(post_process.MustRun, 'Test statistics'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_shards_skip_without_patch',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
      experiments=['chromium.pre_retry_shards_without_patch_compile'],
    ),
    ctbc_properties(retry_without_patch=False),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(
      post_process.DoesNotRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(post_process.DropExpectation),
  )

  # without patch fails so failure is not due to CL
  yield api.test(
    'retry_shards_without_patch_fails_tryjob_succeeds',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'content_unittests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'without patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.post_process(
      post_process.DoesNotRun, 'content_unittests (without patch)'
    ),
    api.post_process(post_process.DropExpectation),
  )

  def CheckTestStatus(check, step_odict, test_target, expected):
    target_status = (
      post_process.GetBuildProperties(step_odict)
      .get('test_status', '')
      .get(test_target, '')
    )
    check(target_status == expected)

  # without patch passes so failure is due to CL
  yield api.test(
    'retry_without_patch_passes_tryjob_fails',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'content_unittests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.post_process(post_process.MustRun, 'record test suite statuses'),
    api.post_process(CheckTestStatus, 'browser_tests', 'Failure'),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_shards_invalid',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.override_step_data(
      'browser_tests (with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.gtest_results(test_results_json='', retcode=1),
        failure=True,
      ),
    ),
    api.override_step_data(
      'browser_tests (retry shards with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.canned_gtest_output(passing=True), failure=False
      ),
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(post_process.DoesNotRun, 'browser_tests (without patch)'),
    api.post_process(post_process.MustRun, 'record test suite statuses'),
    api.post_process(CheckTestStatus, 'browser_tests', 'Success'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'skips_successful_tests',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      revision='d3advegg13',
      tags=api.buildbucket.tags(
        cq_equivalent_cl_group_key='12345', cq_attempt_key='67890'
      ),
    ),
    api.cq(run_mode='FULL_RUN'),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'unit_tests']
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      tests=['browser_tests', 'unit_tests'],
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_tests.simulate_previous_build(
      test_statuses={'unit_tests': 'Success'}
    ),
    api.post_process(post_process.MustRun, 'unit_tests (with patch)'),
    api.post_process(
      post_process.StepTextEquals,
      'unit_tests (with patch)',
      (
        'This test is not being run because it has passed in the last 24 '
        'hours with the equivalent patchset'
      ),
    ),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'skips_all_tests_from_reuse',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      revision='d3advegg13',
      tags=api.buildbucket.tags(
        cq_equivalent_cl_group_key='12345', cq_attempt_key='67890'
      ),
    ),
    api.cq(run_mode='FULL_RUN'),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      tests=['unit_tests'],
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_tests.simulate_previous_build(
      test_statuses={'unit_tests': 'Success'}
    ),
    api.post_process(post_process.MustRun, 'unit_tests (with patch)'),
    api.post_process(
      post_process.StepTextEquals,
      'unit_tests (with patch)',
      (
        'This test is not being run because it has passed in the last 24 '
        'hours with the equivalent patchset'
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_shards_invalid_retry',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_shards_all_invalid_results',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.override_step_data(
      'browser_tests (with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.gtest_results('invalid', retcode=1), failure=True
      ),
    ),
    api.override_step_data(
      'browser_tests (retry shards with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.gtest_results('invalid', retcode=1), failure=True
      ),
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(post_process.DoesNotRun, 'browser_tests (without patch)'),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'skip_without_patch_local_tests_failed',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(
      affected_files=['src/testing/buildbot/fake-group.json']
    ),
    api.chromium_orchestrator.override_compilator_steps(
      is_compile_phase=False,
      sub_build_summary=(
        "1 Test Suite(s) failed.\n\n**headless_python_unittests** failed."
      ),
      sub_build_status=common_pb.FAILURE,
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.DoesNotRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.MustRun, 'browser_tests (retry shards with patch)'
    ),
    api.post_process(
      post_process.SummaryMarkdownRE, '.*headless_python_unittests.*'
    ),
    api.post_process(post_process.DoesNotRun, 'browser_tests (without patch)'),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'retry_without_patch_passes_local_tests_failed',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(
      is_compile_phase=False,
      sub_build_summary=(
        "1 Test Suite(s) failed.\n\n**headless_python_unittests** failed."
      ),
      sub_build_status=common_pb.FAILURE,
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'content_unittests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.post_process(
      post_process.DoesNotRun, 'content_unittests (without patch)'
    ),
    api.post_process(
      post_process.SummaryMarkdownRE, '.*headless_python_unittests.*'
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'compilator_skipping_coverage',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(skipping_coverage=True),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.DoesNotRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(post_process.MustRun, 'download src-side deps'),
    api.post_process(
      # Only generates coverage data for the with patch step.
      post_process.DoesNotRun,
      'process clang code coverage data for overall test '
      'coverage.generate metadata for overall test coverage in 1 '
      'tests',
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'code_coverage_trybot_with_patch',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.path.dirs_exist(
      api.path.cleanup_dir.joinpath(
        'src', 'out', 'd109-fake-orchestrat', 'out'
      ),
      api.path.cleanup_dir.joinpath(
        'src', 'out', 'd109-fake-orchestrat', 'out', '06ce-linux-rel-compi'
      ),
    ),
    api.step_data(
      'relocate downloaded CAS test binaries.list out dir',
      api.file.listdir(['06ce-linux-rel-compi', 'readme.txt']),
    ),
    api.step_data(
      'relocate downloaded CAS test binaries.list comp build dir',
      api.file.listdir(['wm_unittests', 'net_unittests']),
    ),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(
      # Only generates coverage data for the with patch step.
      post_process.MustRun,
      'process clang code coverage data for overall test '
      'coverage.generate metadata for overall test coverage in 1 '
      'tests',
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'code_coverage_trybot_retry_shards_with_patch',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.override_step_data(
      'browser_tests (with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.canned_gtest_output(False), failure=True
      ),
    ),
    api.override_step_data(
      'browser_tests (retry shards with patch)',
      api.chromium_swarming.canned_summary_output(
        api.test_utils.canned_gtest_output(True), failure=False
      ),
    ),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(
      # Only generates coverage data for the with patch step.
      post_process.MustRun,
      'process clang code coverage data for overall test '
      'coverage.generate metadata for overall test coverage in 2 '
      'tests',
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'code_coverage_trybot_without_patch',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.post_process(
      # Generates coverage data for the with patch and retry shards with
      # patch steps. Without patch steps are always ignored.
      post_process.MustRun,
      'process clang code coverage data for overall test coverage.generate '
      'metadata for overall test coverage in 2 tests',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  def StepTextDoesNotContain(check, step_odict, step, unexpected_substrs):
    for unexpected in unexpected_substrs:
      check(unexpected not in step_odict[step].step_text)

  yield api.test(
    'retry_without_patch_fails_tests_and_local_tests',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(
      is_compile_phase=False,
      sub_build_summary=(
        "1 Test Suite(s) failed.\n\n**headless_python_unittests** failed."
      ),
      sub_build_status=common_pb.FAILURE,
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests',
      'without patch',
      failures=['Test.One'],
      expected_skips=['Test.Two'],
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'content_unittests', 'with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.SummaryMarkdownRE, '.*headless_python_unittests.*'
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      StepTextDoesNotContain, 'browser_tests (without patch)', ['Test.Two']
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'without_patch_compilator_missing_swarming_props',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=False, empty_props=True
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(post_process.DoesNotRun, 'browser_tests (without patch)'),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'failed_compilator_while_waiting_for_swarming_props',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(
      status=common_pb.FAILURE
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.FAILURE,
      empty_props=True,
      sub_build_summary='Step compile (with patch) failed.',
    ),
    api.post_process(
      post_process.SummaryMarkdown, 'Step compile (with patch) failed.'
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'failed_wo_patch_compilator',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(
      step_name='trigger compilator (with patch)',
      build_id=12345,
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(
      step_name='trigger compilator (without patch)',
      build_id=54321,
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(
      build_id=54321, status=common_pb.FAILURE
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=False, empty_props=True, sub_build_status=common_pb.FAILURE
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'infra_failed_compilator_while_waiting_for_swarming_props',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(
      status=common_pb.INFRA_FAILURE
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.INFRA_FAILURE,
      empty_props=True,
      sub_build_summary='Timeout waiting for compilator build',
    ),
    api.post_process(
      post_process.SummaryMarkdown, 'Timeout waiting for compilator build'
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'canceled_compilator_while_waiting_for_swarming_props',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.CANCELED,
      empty_props=True,
      sub_build_summary='Canceled',
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'failed_compilator_local_test',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(
      status=common_pb.FAILURE
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      is_compile_phase=False,
      sub_build_status=common_pb.FAILURE,
      sub_build_summary=(
        "1 Test Suite(s) failed.\n\n**headless_python_unittests** failed."
      ),
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'compilator_canceled_at_local_test_phase',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.CANCELED,
      is_compile_phase=False,
      sub_build_summary='Canceled',
    ),
    api.chromium_orchestrator.override_compilator_steps(),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'sub_build_infra_failed',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.chromium_orchestrator.override_compilator_steps(
      sub_build_status=common_pb.INFRA_FAILURE
    ),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(
      post_process.DoesNotRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  fake_command_lines = {
    'browser_tests': [
      './%s' % 'browser_tests',
      '--fake-without-patch-flag',
      '--fake-log-file',
      '$ISOLATED_OUTDIR/fake.log',
    ]
  }

  def is_subsequence(containing, contained):
    containing_str = ' '.join(containing)
    contained_str = ' '.join(contained)
    return contained_str in containing_str

  yield api.test(
    'without_patch_tests_contain_command_lines_from_without_patch_compilator',
    api.chromium.try_build(
      builder_group='fake-try-group',
      builder='fake-orchestrator',
      tags=api.buildbucket.tags(cq_attempt_key='fake-cq-attempt-key'),
    ),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests']
    ),
    api.chromium_orchestrator.override_compilator_steps(
      with_patch=True, is_compile_phase=False
    ),
    api.chromium_orchestrator.override_compilator_steps(with_patch=False),
    api.step_data('read command lines', api.file.read_json(fake_command_lines)),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'content_unittests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'retry shards with patch', failures=['Test.One']
    ),
    api.chromium_tests.gen_swarming_and_rdb_results(
      'browser_tests', 'without patch', failures=['Test.One']
    ),
    api.post_process(
      post_process.MustRun, 'trigger compilator (without patch)'
    ),
    api.post_process(post_process.MustRun, 'browser_tests (without patch)'),
    api.post_process(
      api.swarming.check_triggered_request,
      'test_pre_run (without patch).[trigger] browser_tests (without patch)',
      lambda check, req: check(
        is_subsequence(req[0].command, fake_command_lines['browser_tests'])
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  def _generate_test_result(
    test_id, test_variant, status=test_result_pb2.PASS, tags=None
  ):

    vd = getattr(test_variant, 'def')
    vh = base64.b64encode(
      ('\n'.join('{}:{}'.format(k, v) for k, v in sorted(vd.items()))).encode(
        'utf-8'
      )
    ).decode('utf-8')
    tr = test_result_pb2.TestResult(
      test_id=test_id,
      variant=test_variant,
      variant_hash=vh,
      expected=False,
      status=status,
    )
    if tags:
      all_tags = getattr(tr, 'tags')
      all_tags.append(tags)
    return tr

  correct_variant = resultdb_common.Variant()
  variant_def = getattr(correct_variant, 'def')
  variant_def['os'] = 'Ubuntu-18'
  variant_def['test_suite'] = 'browser_tests'

  tags = resultdb_common.StringPair(key='test_name', value='Test:Test1')

  test_id = 'ninja://browser_tests/Test:Test1'
  inv = 'invocations/build:8945511751514863184'
  current_patchset_invocations = {
    inv: api.resultdb.Invocation(
      test_results=[_generate_test_result(test_id, correct_variant, tags=tags)]
    )
  }

  yield api.test(
    'new_flaky_test',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(
      affected_files=['src/chrome/test.cc', 'src/components/file2.cc']
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.resultdb.query(
      current_patchset_invocations,
      ('collect tasks (with patch).browser_tests results'),
    ),
    api.flakiness(check_for_flakiness=True),
    api.resultdb.query_new_test_variants(
      rdb_pb2.QueryNewTestVariantsResponse(
        is_baseline_ready=True,
        new_test_variants=[
          rdb_pb2.QueryNewTestVariantsResponse.NewTestVariant(
            test_id='ninja://browser_tests/Test:Test1',
            variant_hash='b3M6VWJ1bnR1LTE4CnRlc3Rfc3VpdGU6YnJvd3Nlcl90ZXN0cw==',
          )
        ],
      ),
      step_name='searching_for_new_tests with ResultDB.query_new_test_variants',
    ),
    api.resultdb.query(
      {
        'invocations/build:8945511751514863184': api.resultdb.Invocation(
          test_results=[
            _generate_test_result(
              'ninja://browser_tests/Test:Test1',
              correct_variant,
              status=test_result_pb2.FAIL,
              tags=tags,
            )
          ]
        )
      },
      (
        'test new tests for flakiness.'
        'collect tasks (check flakiness shard #0).'
        'browser_tests results'
      ),
    ),
    api.post_process(
      post_process.MustRun,
      'test new tests for flakiness.update invocation instructions',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'flaky_swarming_and_local_test_failure',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests'],
      affected_files=['src/chrome/test.cc', 'src/components/file2.cc'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      is_compile_phase=False,
      sub_build_status=common_pb.FAILURE,
      sub_build_summary=(
        "1 Test Suite(s) failed.\n\n**headless_python_unittests** failed."
      ),
    ),
    api.resultdb.query(
      current_patchset_invocations,
      ('collect tasks (with patch).browser_tests results'),
    ),
    api.flakiness(check_for_flakiness=True),
    api.resultdb.query_new_test_variants(
      rdb_pb2.QueryNewTestVariantsResponse(
        is_baseline_ready=True,
        new_test_variants=[
          rdb_pb2.QueryNewTestVariantsResponse.NewTestVariant(
            test_id='ninja://browser_tests/Test:Test1',
            variant_hash='b3M6VWJ1bnR1LTE4CnRlc3Rfc3VpdGU6YnJvd3Nlcl90ZXN0cw==',
          )
        ],
      ),
      step_name='searching_for_new_tests with ResultDB.query_new_test_variants',
    ),
    api.resultdb.query(
      {
        'invocations/build:8945511751514863184': api.resultdb.Invocation(
          test_results=[
            _generate_test_result(
              'ninja://browser_tests/Test:Test1',
              correct_variant,
              status=test_result_pb2.FAIL,
              tags=tags,
            )
          ]
        )
      },
      (
        'test new tests for flakiness.'
        'collect tasks (check flakiness shard #0).'
        'browser_tests results'
      ),
    ),
    api.post_process(
      post_process.SummaryMarkdownRE, '.*headless_python_unittests.*'
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_flaky_tests',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
      tests=['browser_tests', 'content_unittests'],
    ),
    api.chromium_orchestrator.override_compilator_steps(
      tests=['browser_tests', 'content_unittests'],
      affected_files=['src/chrome/test.cc', 'src/components/file2.cc'],
    ),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.resultdb.query(
      current_patchset_invocations,
      ('collect tasks (with patch).browser_tests results'),
    ),
    api.flakiness(check_for_flakiness=True),
    api.resultdb.query_new_test_variants(
      rdb_pb2.QueryNewTestVariantsResponse(
        is_baseline_ready=True,
        new_test_variants=[
          rdb_pb2.QueryNewTestVariantsResponse.NewTestVariant(
            test_id='ninja://browser_tests/Test:Test1',
            variant_hash='b3M6VWJ1bnR1LTE4CnRlc3Rfc3VpdGU6YnJvd3Nlcl90ZXN0cw==',
          )
        ],
      ),
      step_name='searching_for_new_tests with ResultDB.query_new_test_variants',
    ),
    api.resultdb.query(
      current_patchset_invocations,
      (
        'test new tests for flakiness.'
        'collect tasks (check flakiness shard #0).browser_tests results'
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'basic_with_buildbucket_backend',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(
      backend=True
    ),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.StepCommandContains,
      'install infra/chromium/compilator_watcher.ensure_installed',
      [
        '-ensure-file',
        'infra/chromium/compilator_watcher/${platform} git_revision:e841fc',
      ],
    ),
    api.post_process(post_process.MustRun, 'set_output_gitiles_commit'),
    api.post_process(post_process.MustRun, 'trigger compilator (with patch)'),
    api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    api.post_process(
      post_process.MustRun, 'downloading cas digest all_test_binaries'
    ),
    api.post_process(
      post_process.MustRun, COMPILATOR_SWARMING_TASK_COLLECT_STEP
    ),
    api.post_process(post_process.MustRun, 'ensure clang coverage tools'),
    api.post_process(post_process.MustRun, 'download src-side deps'),
    api.post_process(
      post_process.StepTextContains,
      'read test spec (fake-group.json)',
      ['[CLEANUP]/src/testing/buildbot/fake-group.json'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'propagate-properties-to-compilator',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.post_process(
      post_process.LogContains,
      'trigger compilator (with patch)',
      'request',
      ['$build/chromium_tests_builder_config', '$build/code_coverage'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'compilator_file_conflict',
    get_try_build(),
    ctbc_properties(),
    api.properties(
      **{
        '$build/chromium_orchestrator': InputProperties(
          compilator='fake-compilator',
          compilator_watcher_git_revision='e841fc',
        ),
      }
    ),
    api.code_coverage(use_clang_coverage=True),
    api.chromium_orchestrator.override_compilator_build_proto_fetch(),
    api.chromium_orchestrator.override_schedule_compilator_build(),
    api.chromium_orchestrator.override_compilator_steps(),
    api.chromium_orchestrator.override_compilator_steps(is_compile_phase=False),
    api.chromium_orchestrator.override_test_spec(
      builder_group='fake-group',
      builder='fake-builder',
      tester='fake-tester',
    ),
    api.path.dirs_exist(
      api.path.cleanup_dir.joinpath(
        'src', 'out', 'd109-fake-orchestrat', 'out'
      ),
      api.path.cleanup_dir.joinpath(
        'src', 'out', 'd109-fake-orchestrat', 'out', '06ce-linux-rel-compi'
      ),
    ),
    api.step_data(
      'relocate downloaded CAS test binaries.list out dir',
      api.file.listdir(['06ce-linux-rel-compi', 'readme.txt']),
    ),
    api.step_data(
      'relocate downloaded CAS test binaries.list comp build dir',
      api.file.listdir(['browser_tests', 'net_unittests']),
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath(
        'src', 'out', 'd109-fake-orchestrat', 'browser_tests'
      )
    ),
    api.post_process(
      post_process.MustRun,
      (
        'relocate downloaded CAS test binaries.'
        'unexpected conflicting binaries browser_tests from compilator'
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )

  def location_filters_test(name, *, test_is_isolated, **compilator_kwargs):
    isolated_tests = ['browser_tests']
    if test_is_isolated:
      isolated_tests.append('filtered_tests')
    swarming = {'dimensions': {'os': 'Linux'}}
    return api.test(
      name,
      get_try_build(),
      ctbc_properties(),
      api.properties(
        **{
          '$build/chromium_orchestrator': InputProperties(
            compilator='fake-compilator',
            compilator_watcher_git_revision='e841fc',
          ),
        }
      ),
      api.chromium_orchestrator.override_compilator_build_proto_fetch(),
      api.chromium_orchestrator.override_schedule_compilator_build(),
      api.chromium_orchestrator.override_compilator_steps(
        tests=isolated_tests, **compilator_kwargs
      ),
      api.chromium_orchestrator.override_compilator_steps(
        is_compile_phase=False
      ),
      api.chromium_tests.read_targets_spec(
        'fake-group',
        {
          'fake-tester': {
            'gtest_tests': [
              {'name': 'browser_tests', 'swarming': swarming},
              {
                'name': 'filtered_tests',
                'location_filters': ['third_party/chromium-bidi/.+'],
                'swarming': swarming,
              },
            ],
          },
        },
      ),
      api.post_process(post_process.MustRun, 'browser_tests (with patch)'),
    )

  # The compilator did not isolate the test and the orchestrator shows the
  # reason.
  yield (
    location_filters_test(
      'location_filters_no_match',
      test_is_isolated=False,
      affected_files=['src/chrome/test.cc'],
    )
    + api.post_process(
      post_process.StepCommandEmpty, 'filtered_tests (with patch)'
    )
    + api.post_process(
      post_process.StepTextContains,
      'filtered_tests (with patch)',
      [
        'This test is not being run because no file affected by the CL'
        ' matches its location_filters:'
        '<ul><li>third_party/chromium-bidi/.+</li></ul>'
        'Add the following CL footer to override: <code>'
        'Include-Ci-Only-Tests: fake-group:fake-tester|filtered_tests</code>'
      ],
    )
    + api.post_process(post_process.DropExpectation)
  )

  yield (
    location_filters_test(
      'location_filters_match',
      test_is_isolated=True,
      affected_files=['src/third_party/chromium-bidi/BUILD.gn'],
    )
    + api.post_process(
      post_process.MustRun,
      'test_pre_run (with patch).[trigger] filtered_tests (with patch)',
    )
    + api.post_process(post_process.DropExpectation)
  )

  # The orchestrator receives a maximum of 100 affected files. The matching
  # file is not in the truncated list, but the compilator isolated the test.
  yield (
    location_filters_test(
      'location_filters_truncated_affected_files',
      test_is_isolated=True,
      affected_files=['src/chrome/test.cc'],
      affected_files_total_count=101,
    )
    + api.post_process(
      post_process.MustRun,
      'test_pre_run (with patch).[trigger] filtered_tests (with patch)',
    )
    + api.post_process(post_process.DropExpectation)
  )

  # The affected files are unknown and the compilator did not isolate the
  # test. The orchestrator has no step for the test.
  yield (
    location_filters_test(
      'location_filters_truncated_affected_files_not_isolated',
      test_is_isolated=False,
      affected_files=['src/chrome/test.cc'],
      affected_files_total_count=101,
    )
    + api.post_process(post_process.DoesNotRun, 'filtered_tests (with patch)')
    + api.post_process(post_process.DropExpectation)
  )
