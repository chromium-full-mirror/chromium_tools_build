# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

from recipe_engine import post_process

from PB.go.chromium.org.luci.resultdb.proto.v1 import common as common_pb

from RECIPE_MODULES.build.attr_utils import attrib, attrs, command_args
from RECIPE_MODULES.build.chromium_tests import steps
from RECIPE_MODULES.build.test_utils import util

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium, chromium_rts, chromium_tests
from RECIPE_MODULES.recipe_engine import (
  file,
  json,
  path,
  platform,
  properties,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  chromium: chromium.API
  chromium_rts: chromium_rts.API
  chromium_tests: chromium_tests.API
  file: file.API
  json: json.API
  path: path.API
  platform: platform.API
  properties: properties.API
  step: step.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  chromium: chromium.TEST_API
  file: file.TEST_API
  path: path.TEST_API
  properties: properties.TEST_API


@attrs()
class _IosSimulatorMockTestSpec(steps.MockTestSpec):
  args = attrib(command_args, default=())


def RunSteps(api: DEPS):
  test_suite_name = api.properties.get('test_suite_name', 'MockTest')
  is_orchestrator = api.properties.get('is_orchestrator', False)
  per_suffix_valid = api.properties.get('per_suffix_valid', {})
  per_suffix_failures = api.properties.get('per_suffix_failures', {})
  per_suffix_invalid = api.properties.get('per_suffix_invalid', {})
  per_suffix_complete = api.properties.get('per_suffix_complete', {})
  tests = api.properties.get('tests', ['TestName1', 'TestName2', 'TestName3'])
  has_rdb_results = api.properties.get('has_rdb_results', True)
  enable_rts_filtering = api.properties.get('enable_rts_filtering', False)

  mock_test = steps.MockTestSpec.create(
    test_suite_name,
    has_valid_results=per_suffix_valid.get('with patch', True)
    if has_rdb_results
    else False,
    failures=list(per_suffix_failures.get('with patch', [])),
    per_suffix_valid=per_suffix_valid,
    per_suffix_failures=per_suffix_failures,
    per_suffix_complete=per_suffix_complete,
    invocation_names=['invocations/inv-1'] if has_rdb_results else [],
    enable_rts_filtering=enable_rts_filtering,
  ).get_test(api.chromium_tests)

  second_test_enable_rts = api.properties.get(
    'second_test_enable_rts_filtering', False
  )
  second_test = steps.MockTestSpec.create(
    'SecondTest',
    enable_rts_filtering=second_test_enable_rts,
  ).get_test(api.chromium_tests)

  test_list = [mock_test]
  if api.properties.get('include_second_test', False):
    test_list.append(second_test)

  if api.properties.get('include_derivative_suite', False):
    derivative_suite = steps.MockTestSpec.create(
      'pixel_' + test_suite_name,
      target_name=test_suite_name,
      enable_rts_filtering=False,
    ).get_test(api.chromium_tests)
    test_list.append(derivative_suite)

  if api.properties.get('include_ios_simulator_suite', False):
    ios_suite_name = f'{test_suite_name} iPad (A16) 27.0'
    ios_suite = _IosSimulatorMockTestSpec.create(
      ios_suite_name,
      target_name=test_suite_name,
      args=['--platform', 'iPad (A16)', '--version', '27.0'],
      invocation_names=['invocations/inv-ios'],
      enable_rts_filtering=False,
    ).get_test(api.chromium_tests)
    ios_suite.update_rdb_results(
      'with patch',
      util.RDBPerSuiteResults(
        suite_name=ios_suite_name,
        variant=common_pb.Variant(),
        variant_hash='',
        total_tests_ran=1,
        unexpected_passing_tests=set(),
        unexpected_failing_tests=set(),
        unexpected_skipped_tests=set(),
        invalid=False,
        individual_unexpected_test_by_test_name={},
        all_tests=[],
        test_id_prefix='',
        exists_unexpected_failing_result=False,
      ),
    )
    test_list.append(ios_suite)

  if enable_rts_filtering:
    api.chromium_rts._overwritten_tests.add(test_suite_name)
  if second_test_enable_rts:
    api.chromium_rts._overwritten_tests.add('SecondTest')

  if has_rdb_results:
    # Ensure 'with patch' is populated even if there are no failures
    suffixes_to_mock = set(per_suffix_failures.keys())
    suffixes_to_mock.add('with patch')

    for suffix in suffixes_to_mock:
      failed_tests = per_suffix_failures.get(suffix, [])
      individual_tests = []
      unexpected_failing = set()
      individual_unexpected = {}
      for t_name in tests:
        failed = t_name in failed_tests
        t_res = util.RDBPerIndividualTestResults(
          test_name=t_name,
          test_id='%s.%s' % (test_suite_name, t_name),
          invocation_id='inv-1',
          statuses=[
            util.test_result_pb2.FAIL if failed else util.test_result_pb2.PASS
          ],
          expectednesses=[not failed],
          failure_reasons=[],
          test_metadata_file_name='',
        )
        individual_tests.append(t_res)
        if failed:
          unexpected_failing.add(t_res)
          individual_unexpected[t_name] = t_res

      rdb_res = util.RDBPerSuiteResults(
        suite_name=test_suite_name,
        variant=common_pb.Variant(),
        variant_hash='',
        total_tests_ran=len(individual_tests),
        unexpected_passing_tests=set(),
        unexpected_failing_tests=unexpected_failing,
        unexpected_skipped_tests=set(),
        invalid=per_suffix_invalid.get(suffix, False)
        or (per_suffix_valid.get(suffix, True) is False),
        individual_unexpected_test_by_test_name=individual_unexpected,
        all_tests=individual_tests,
        test_id_prefix='',
        exists_unexpected_failing_result=len(unexpected_failing) > 0,
      )
      mock_test.update_rdb_results(suffix, rdb_res)

  build_dir = api.path.cleanup_dir
  if is_orchestrator:
    build_dir = api.path.cleanup_dir / 'out' / 'compilator_build'

  assert api.chromium_rts._evaluation_future is None
  api.chromium_rts.start_evaluation(build_dir, test_list)
  if api.properties.get('expect_evaluation', True):
    assert api.chromium_rts._evaluation_future is not None

    # Subsequent call should be ignored.
    old_future = api.chromium_rts._evaluation_future
    api.chromium_rts.start_evaluation(build_dir, test_list)
    assert api.chromium_rts._evaluation_future is old_future

    api.chromium_rts.wait_for_evaluation()
    assert api.chromium_rts._evaluation_future is None
    api.chromium_rts.wait_for_evaluation()
  else:
    assert api.chromium_rts._evaluation_future is None
    api.chromium_rts.evaluate_rts(build_dir, test_list)


def GenTests(api: TEST_DEPS):
  yield api.test(
    'rts_evaluation_basic_test',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(per_suffix_failures={'with patch': ['TestName1']}),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 0.00% (0/1 caught)',
        'Overall Builder Recall: 0.00%',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': True,
        'test_recall_rate': 0.0,
        'builder_recall_rate': 0.0,
        'total_rts_skipped_tests': 0,
        'total_rts_inactive_skipped_tests': 2,
      },
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'MockTest': {
          'test_suite': 'MockTest',
          'rts_skipped_tests_count': 2,
          'unexpected_failures_count': 1,
          'caught_failures_count': 0,
          'missed_failures': ['TestName1'],
          'test_recall_rate': 0.0,
          'rts_banned': False,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_basic_test_caught_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(per_suffix_failures={'with patch': ['TestName3']}),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': True,
        'test_recall_rate': 1.0,
        'builder_recall_rate': 1.0,
        'total_rts_skipped_tests': 0,
        'total_rts_inactive_skipped_tests': 2,
      },
    ),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_suite_safety_details'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_active_filtering_suite',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      enable_rts_filtering=True,
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': False,
        'test_recall_rate': 1.0,
        'builder_recall_rate': 1.0,
        'total_rts_skipped_tests': 2,
        'total_rts_inactive_skipped_tests': 0,
      },
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'MockTest': {
          'test_suite': 'MockTest',
          'rts_skipped_tests_count': 2,
          'rts_banned': False,
          'actively_filtered': True,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_mixed_active_and_shadow_suites',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      enable_rts_filtering=True,  # MockTest is active
      second_test_enable_rts_filtering=False,  # SecondTest is shadow
      include_second_test=True,
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter',
      api.path.cleanup_dir / 'gen' / 'rts' / 'SecondTest.filter',
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.read_text('-Test1\n-Test2\n-Test3'),
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read SecondTest filter file',
      api.file.read_text('-TestA\n-TestB'),
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Tests Skipped by RTS: 3',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': False,
        'test_recall_rate': 1.0,
        'builder_recall_rate': 1.0,
        'total_rts_skipped_tests': 3,
        'total_rts_inactive_skipped_tests': 2,
      },
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'MockTest': {
          'test_suite': 'MockTest',
          'rts_skipped_tests_count': 3,
          'rts_banned': False,
          'actively_filtered': True,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_mixed_active_and_shadow_with_failures',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      enable_rts_filtering=False,  # MockTest is shadow
      second_test_enable_rts_filtering=True,  # SecondTest is active
      include_second_test=True,
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter',
      api.path.cleanup_dir / 'gen' / 'rts' / 'SecondTest.filter',
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.read_text('-TestName2\n-TestName3'),
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read SecondTest filter file',
      api.file.read_text('-Test1\n-Test2\n-Test3\n-Test4'),
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Tests Skipped by RTS: 4',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': True,
        'test_recall_rate': 1.0,
        'builder_recall_rate': 1.0,
        'total_rts_skipped_tests': 4,
        'total_rts_inactive_skipped_tests': 2,
      },
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'SecondTest': {
          'test_suite': 'SecondTest',
          'rts_skipped_tests_count': 4,
          'rts_banned': False,
          'actively_filtered': True,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_failures',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': []},
      tests=['TestName2'],
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_rts_support',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      test_suite_name='NoRtsTest',
      has_rdb_results=False,
      per_suffix_failures={'with patch': ['TestName1']},
      tests=['TestName1'],
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
        'Missing RTS filter files for: NoRtsTest',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'filter_file_missing',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
      tests=['TestName1'],
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'Missing RTS filter files for: MockTest',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'missing_rdb_results',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={},
      has_rdb_results=False,
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'invalid_results',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
      per_suffix_valid={'with patch': False},
      per_suffix_invalid={'with patch': True},
      tests=['TestName1'],
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Overall Builder Recall: 100.00%',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'orchestrator_path_resolution',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
      is_orchestrator=True,
    ),
    api.path.exists(
      api.path.cleanup_dir
      / 'out'
      / 'compilator_build'
      / 'gen'
      / 'rts'
      / 'MockTest.filter'
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 0.00% (0/1 caught)',
        'Overall Builder Recall: 0.00%',
        'Total Inactive Tests Skipped by RTS: 2',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_with_caught_failures',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.read_text('-TestName2'),
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Inactive Tests Skipped by RTS: 1',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_safety_summary',
      {
        'had_unexpected_failures': True,
        'test_recall_rate': 1.0,
        'builder_recall_rate': 1.0,
        'total_rts_skipped_tests': 0,
        'total_rts_inactive_skipped_tests': 1,
      },
    ),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_suite_safety_details'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_internal_error',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file', retcode=1
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StepFailure, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'ERROR'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'retcode: 1',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'without_patch_invalid_fallback',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={
        'with patch': ['TestName1'],
        'without patch': ['TestName1'],
      },
      per_suffix_valid={
        'with patch': True,
        'without patch': False,
      },
      per_suffix_invalid={
        'without patch': True,
      },
      tests=['TestName1'],
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_flaky_retry_pass',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={
        'with patch': ['TestName1'],
        'retry shards with patch': [],
      },
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_deterministic_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={
        'with patch': ['TestName1'],
        'retry shards with patch': ['TestName1'],
        'without patch': [],
      },
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 0.00% (0/1 caught)',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_exonerated_by_without_patch',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={
        'with patch': ['TestName1'],
        'retry shards with patch': ['TestName1'],
        'without patch': ['TestName1'],
      },
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_with_patch_infra_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName1']},
      per_suffix_valid={'with patch': False},
      per_suffix_invalid={'with patch': True},
      tests=['TestName1'],
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_incomplete_suite',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': []},
      per_suffix_complete={'with patch': False},
      tests=['TestName1'],
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SKIPPED'
    ),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_suite_safety_details'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'banned_suite_evaluated',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      test_suite_name='blink_python_tests',
      per_suffix_failures={'with patch': ['TestName1']},
      tests=['TestName1'],
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_python_tests.filter'
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 0.00% (0/1 caught)',
        'Overall Builder Recall: 0.00%',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'blink_python_tests': {
          'test_suite': 'blink_python_tests',
          'rts_skipped_tests_count': 2,
          'unexpected_failures_count': 1,
          'caught_failures_count': 0,
          'missed_failures': ['TestName1'],
          'test_recall_rate': 0.0,
          'rts_banned': True,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_with_missing_filter_files',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      per_suffix_failures={'with patch': ['TestName3']},
      include_second_test=True,
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts' / 'MockTest.filter'),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'Total Inactive Tests Skipped by RTS: 2',
        'Missing RTS filter files for: SecondTest',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_derivative_suite_not_actively_filtered',
    api.chromium.try_build(
      builder='win-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      test_suite_name='interactive_ui_tests',
      enable_rts_filtering=True,
      include_derivative_suite=True,
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'interactive_ui_tests.filter'
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextEquals,
      'Evaluate chromium-rts safety',
      '<br/>'.join(
        [
          'RTS Evaluation Summary',
          'Overall Test Recall: 100.00% (0/0 caught)',
          'Overall Builder Recall: 100.00%',
          'Total Tests Skipped by RTS: 2',
        ]
      ),
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_suite_safety_details',
      {
        'interactive_ui_tests': {
          'test_suite': 'interactive_ui_tests',
          'rts_skipped_tests_count': 2,
          'rts_banned': False,
          'actively_filtered': True,
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_banned_suites_read_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('read rts_banned_suites.json', retcode=1),
    api.post_process(post_process.MustRun, 'read rts_banned_suites.json'),
    api.post_process(post_process.StepFailure, 'read rts_banned_suites.json'),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'evaluation_ios_simulator_suite',
    api.chromium.try_build(
      builder='ios-simulator', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.properties(
      test_suite_name='ios_chrome_unittests',
      include_ios_simulator_suite=True,
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'ios_chrome_unittests.filter'
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      [
        'Overall Test Recall: 100.00% (0/0 caught)',
        'Total Inactive Tests Skipped by RTS: 4',
      ],
    ),
    api.post_process(
      post_process.MustRun,
      'Evaluate chromium-rts safety.read ios_chrome_unittests filter file',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Evaluate chromium-rts safety.'
      'read ios_chrome_unittests iPad (A16) 27.0 filter file',
    ),
    api.post_process(post_process.DropExpectation),
  )

  orch_build_dir = api.path.cleanup_dir / 'out' / 'compilator_build'

  def prod_dir(base=api.path.cleanup_dir):
    return base / 'gen' / 'rts'

  def exp_dir(ref, base=api.path.cleanup_dir):
    return base / 'gen' / 'rts_experiments' / ref

  yield api.test(
    'experimental_caught_and_missed_vs_prod',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      is_orchestrator=True,
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a', 'exp_b']),
    ),
    api.path.exists(
      prod_dir(orch_build_dir) / 'MockTest.filter',
      exp_dir('exp_a', orch_build_dir),
      exp_dir('exp_a', orch_build_dir) / 'MockTest.filter',
      exp_dir('exp_b', orch_build_dir),
      exp_dir('exp_b', orch_build_dir) / 'MockTest.filter',
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.read_text('-TestName1\n-TestName2'),
    ),
    api.step_data(
      'Evaluate experimental chromium-rts safety.evaluate (exp_a).'
      'read MockTest filter file',
      api.file.read_text('-TestName2\n-TestName3'),
    ),
    api.step_data(
      'Evaluate experimental chromium-rts safety.evaluate (exp_b).'
      'read MockTest filter file',
      api.file.read_text('-TestName1'),
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'SUCCESS'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate experimental chromium-rts safety.evaluate (exp_a)',
      [
        'Overall Test Recall: 100.00% (1/1 caught)',
        'Overall Builder Recall: 100.00%',
        'vs. prod: 1 overlap, 1 only exp, 1 only prod (prod=2, exp=2)',
      ],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_evaluations',
      {
        'exp_a': {
          'status': 'SUCCESS',
          'summary': {
            'had_unexpected_failures': True,
            'test_recall_rate': 1.0,
            'builder_recall_rate': 1.0,
            'total_rts_skipped_tests': 0,
            'total_rts_inactive_skipped_tests': 2,
          },
          'vs_prod': {
            'prod_skipped_tests': 2,
            'exp_skipped_tests': 2,
            'overlap_skipped_tests': 1,
            'only_exp_skipped_tests': 1,
            'only_prod_skipped_tests': 1,
          },
        },
        'exp_b': {
          'status': 'SUCCESS',
          'summary': {
            'had_unexpected_failures': True,
            'test_recall_rate': 0.0,
            'builder_recall_rate': 0.0,
            'total_rts_skipped_tests': 0,
            'total_rts_inactive_skipped_tests': 1,
          },
          'vs_prod': {
            'prod_skipped_tests': 2,
            'exp_skipped_tests': 1,
            'overlap_skipped_tests': 1,
            'only_exp_skipped_tests': 0,
            'only_prod_skipped_tests': 1,
          },
          'suite_safety_details': {
            'MockTest': {
              'test_suite': 'MockTest',
              'rts_skipped_tests_count': 1,
              'unexpected_failures_count': 1,
              'caught_failures_count': 0,
              'missed_failures': ['TestName1'],
              'test_recall_rate': 0.0,
              'rts_banned': False,
            }
          },
        },
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_missing_dir_and_read_error_isolated',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_missing', 'exp_err', 'exp_ok']),
    ),
    api.path.exists(
      prod_dir() / 'MockTest.filter',
      exp_dir('exp_err'),
      exp_dir('exp_err') / 'MockTest.filter',
      exp_dir('exp_ok'),
      exp_dir('exp_ok') / 'MockTest.filter',
    ),
    api.step_data(
      'Evaluate experimental chromium-rts safety.evaluate (exp_err).'
      'read MockTest filter file',
      api.file.errno('EIO'),
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.StepFailure,
      'Evaluate experimental chromium-rts safety.evaluate (exp_err)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'Evaluate experimental chromium-rts safety.evaluate (exp_ok)',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_evaluations',
      {
        'exp_missing': {'status': 'SKIPPED'},
        'exp_err': {
          'status': 'ERROR',
          'error': (
            "Step('read MockTest filter file') failed 'EIO' with: "
            'file command encountered system error EIO'
          ),
        },
        'exp_ok': {
          'status': 'SUCCESS',
          'summary': {
            'had_unexpected_failures': False,
            'test_recall_rate': 1.0,
            'builder_recall_rate': 1.0,
            'total_rts_skipped_tests': 0,
            'total_rts_inactive_skipped_tests': 2,
          },
          'vs_prod': {
            'prod_skipped_tests': 2,
            'exp_skipped_tests': 2,
            'overlap_skipped_tests': 2,
            'only_exp_skipped_tests': 0,
            'only_prod_skipped_tests': 0,
          },
        },
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_no_evaluated_results_skipped',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(per_suffix_complete={'with patch': False}),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.path.exists(
      exp_dir('exp_a'),
      exp_dir('exp_a') / 'MockTest.filter',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'Evaluate experimental chromium-rts safety.evaluate (exp_a).'
      'read MockTest filter file',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_evaluations',
      {'exp_a': {'status': 'SKIPPED'}},
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_succeeds_when_prod_evaluation_errors',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.path.exists(
      prod_dir() / 'MockTest.filter',
      exp_dir('exp_a'),
      exp_dir('exp_a') / 'MockTest.filter',
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.errno('EIO'),
    ),
    api.post_process(post_process.StepFailure, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'ERROR'
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_evaluations',
      {
        'exp_a': {
          'status': 'SUCCESS',
          'summary': {
            'had_unexpected_failures': False,
            'test_recall_rate': 1.0,
            'builder_recall_rate': 1.0,
            'total_rts_skipped_tests': 0,
            'total_rts_inactive_skipped_tests': 2,
          },
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_empty_config_skips_experimental_eval',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.MustRun, 'read rts_experimental_models.json'),
    api.post_process(
      post_process.DoesNotRun, 'Evaluate experimental chromium-rts safety'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_mixed_active_and_shadow_suites',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      enable_rts_filtering=True,
      second_test_enable_rts_filtering=False,
      include_second_test=True,
      per_suffix_failures={'with patch': ['TestName1']},
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.path.exists(
      prod_dir() / 'MockTest.filter',
      prod_dir() / 'SecondTest.filter',
      exp_dir('exp_a'),
      exp_dir('exp_a') / 'MockTest.filter',
      exp_dir('exp_a') / 'SecondTest.filter',
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read MockTest filter file',
      api.file.read_text('-TestName1\n-Test2'),
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read SecondTest filter file',
      api.file.read_text('-TestA'),
    ),
    api.step_data(
      'Evaluate experimental chromium-rts safety.evaluate (exp_a).'
      'read MockTest filter file',
      api.file.read_text('-TestName1\n-Test3'),
    ),
    api.step_data(
      'Evaluate experimental chromium-rts safety.evaluate (exp_a).'
      'read SecondTest filter file',
      api.file.read_text('-TestA\n-TestB'),
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_evaluations',
      {
        'exp_a': {
          'status': 'SUCCESS',
          'summary': {
            'had_unexpected_failures': False,
            'test_recall_rate': 1.0,
            'builder_recall_rate': 1.0,
            'total_rts_skipped_tests': 2,
            'total_rts_inactive_skipped_tests': 2,
          },
          'vs_prod': {
            'prod_skipped_tests': 3,
            'exp_skipped_tests': 4,
            'overlap_skipped_tests': 2,
            'only_exp_skipped_tests': 2,
            'only_prod_skipped_tests': 1,
          },
        }
      },
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'experimental_without_filter_file_analysis_noop',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.experimental_model']
    ),
    api.properties(expect_evaluation=False),
    api.post_process(post_process.DoesNotRun, 'read rts_banned_suites.json'),
    api.post_process(
      post_process.DoesNotRun, 'read rts_experimental_models.json'
    ),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.DoesNotRun, 'Evaluate experimental chromium-rts safety'
    ),
    api.post_process(post_process.DropExpectation),
  )
