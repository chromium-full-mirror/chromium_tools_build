# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import traceback
from typing import Any, TypedDict

from recipe_engine import recipe_api
from recipe_engine.config_types import Path
from recipe_engine.engine_types import StepPresentation

from RECIPE_MODULES.build.chromium_tests import steps


class SuiteSafetyDetails(TypedDict, total=False):
  test_suite: str
  rts_skipped_tests_count: int
  unexpected_failures_count: int
  caught_failures_count: int
  missed_failures: list[str]
  test_recall_rate: float
  rts_banned: bool
  is_invalid: bool
  actively_filtered: bool


def evaluate_rts(
  api: recipe_api.RecipeApi,
  build_dir: Path,
  tests: list[steps.Test],
  banned_suites: set[str],
  active_suites: set[str],
) -> dict[str, set[str]] | None:
  """RTS safety evaluation logic.

  Evaluates the model's safety performance (test and builder recall)
  by comparing filter files and RDB results.

  Args:
    api: The RecipeApi instance.
    build_dir: Path to the root build directory containing generated RTS filter
      files.
    tests: A list of Test objects to evaluate against their ResultDB test
      results.
    banned_suites: Set of suite names banned from RTS filtering.
    active_suites: Set of suite names that had their command line overwritten
      by RTS.

  Returns:
    Mapping of evaluated suite name to its skipped test set, or None if
    evaluation was skipped or encountered an error.
  """
  step_name = 'Evaluate chromium-rts safety'

  with api.m.step.nest(step_name) as presentation:
    try:
      evaluation_results, missing_filter_suites, skipped_by_suite = (
        _evaluate_all_tests(
          api, build_dir, tests, banned_suites, active_suites or set()
        )
      )
      if not evaluation_results:
        step_text = 'No RTS targets had generated filter files or test results.'
        presentation.step_text = step_text
        presentation.properties['rts_evaluation_status'] = 'SKIPPED'
        return None

      summary_data = _calculate_overall_summary(evaluation_results)
      _present_evaluation_results(
        api,
        presentation,
        evaluation_results,
        summary_data,
        missing_filter_suites,
      )
      presentation.properties['rts_evaluation_status'] = 'SUCCESS'
      return skipped_by_suite
    except Exception as e:
      presentation.status = api.m.step.FAILURE
      presentation.step_text = (
        f'RTS safety evaluation encountered internal error: {e}'
      )
      presentation.properties['rts_evaluation_status'] = 'ERROR'
      presentation.properties['rts_evaluation_error'] = str(e)
      presentation.logs['exception'] = traceback.format_exc().splitlines()
      return None


def _evaluate_all_tests(
  api: recipe_api.RecipeApi,
  build_dir: Path,
  tests: list[steps.Test],
  banned_suites: set[str],
  active_suites: set[str],
  filter_dir: Path | None = None,
) -> tuple[dict[str, SuiteSafetyDetails], list[str], dict[str, set[str]]]:
  """Evaluates RTS performance across all given tests."""
  evaluation_results: dict[str, SuiteSafetyDetails] = {}
  missing_filter_suites = []
  skipped_by_suite: dict[str, set[str]] = {}
  skipped_cache: dict[Path, set[str]] = {}
  for test in tests:
    filter_file_path = api.get_filter_file_path(
      build_dir, test, filter_dir=filter_dir
    )
    if filter_file_path is None:
      continue

    status = test.get_status('with patch')
    if status == steps.INCOMPLETE_SUITE_STATUS:
      continue

    target_name = test.isolate_target or test.target_name
    suite_name = test.canonical_name

    if filter_file_path in skipped_cache:
      skipped_tests = skipped_cache[filter_file_path]
    elif not api.m.path.exists(filter_file_path):
      missing_filter_suites.append(test.name)
      skipped_tests = set()
    else:
      skipped_tests = _get_skipped_tests(api, suite_name, filter_file_path)
      skipped_cache[filter_file_path] = skipped_tests
    is_banned = target_name in banned_suites or suite_name in banned_suites
    is_active = test.name in active_suites
    evaluation_results[test.name] = _evaluate_test_suite(
      test, status, skipped_tests, is_banned, is_active
    )
    skipped_by_suite[test.name] = skipped_tests
  return evaluation_results, missing_filter_suites, skipped_by_suite


def _get_skipped_tests(
  api: recipe_api.RecipeApi,
  target_name: str,
  filter_file_path: Path,
) -> set[str]:
  """Reads the skipped tests from the filter file."""
  filter_content = api.m.file.read_text(
    'read %s filter file' % target_name,
    filter_file_path,
    test_data='-TestName1\n-TestName2',
    include_log=False,
  )
  skipped_tests = set()
  for line in filter_content.splitlines():
    line = line.strip()
    if line.startswith('-'):
      skipped_tests.add(line[1:])
  return skipped_tests


def _evaluate_test_suite(
  test: steps.Test,
  status: str,
  skipped_tests: set[str],
  is_banned: bool,
  is_active: bool,
) -> SuiteSafetyDetails:
  """Evaluates RTS performance for a single test."""
  res: SuiteSafetyDetails = {
    'test_suite': test.name,
    'rts_skipped_tests_count': len(skipped_tests),
    'rts_banned': is_banned,
  }

  if is_active:
    # Actively filtered suites skipped tests, so ResultDB results are
    # incomplete. We do not evaluate failure recall against ResultDB.
    res['actively_filtered'] = True
    return res

  is_invalid = status == steps.INVALID_SUITE_STATUS
  if is_invalid:
    res['is_invalid'] = True
  else:
    valid, actual_failures = test.deterministic_without_patch_failures()
    if not valid:
      valid, actual_failures = test.with_patch_failures_including_retry()

    res['unexpected_failures_count'] = len(actual_failures)
    caught_failures_list = [
      name for name in actual_failures if name not in skipped_tests
    ]
    missed_failures_list = [
      name for name in actual_failures if name in skipped_tests
    ]
    res['caught_failures_count'] = len(caught_failures_list)
    if missed_failures_list:
      res['missed_failures'] = missed_failures_list[:50]
    res['test_recall_rate'] = (
      float(len(caught_failures_list)) / len(actual_failures)
      if actual_failures
      else 1.0
    )

  return res


def _calculate_overall_summary(
  evaluation_results: dict[str, SuiteSafetyDetails],
) -> dict[str, Any]:
  """Calculates overall RTS evaluation summary."""
  results_list = evaluation_results.values()
  total_rts_skipped_tests = sum(
    res.get('rts_skipped_tests_count', 0)
    for res in results_list
    if res.get('actively_filtered', False)
  )

  inactive_results = [
    res for res in results_list if not res.get('actively_filtered', False)
  ]
  total_rts_inactive_skipped_tests = sum(
    res.get('rts_skipped_tests_count', 0) for res in inactive_results
  )
  actual_failures = sum(
    res.get('unexpected_failures_count', 0) for res in inactive_results
  )
  caught_failures = sum(
    res.get('caught_failures_count', 0) for res in inactive_results
  )
  has_invalid_suites = any(
    res.get('is_invalid', False) for res in inactive_results
  )

  has_failures = actual_failures > 0 or has_invalid_suites

  summary_data: dict[str, Any] = {
    'had_unexpected_failures': has_failures,
    'total_rts_skipped_tests': total_rts_skipped_tests,
    'total_rts_inactive_skipped_tests': total_rts_inactive_skipped_tests,
  }

  if has_failures:
    test_recall = (
      (float(caught_failures) / actual_failures) if actual_failures > 0 else 1.0
    )
    builder_recall = 1.0 if (caught_failures > 0 or has_invalid_suites) else 0.0
    summary_data['test_recall_rate'] = test_recall
    summary_data['builder_recall_rate'] = builder_recall
  else:
    summary_data['test_recall_rate'] = 1.0
    summary_data['builder_recall_rate'] = 1.0

  return summary_data


def _format_summary_lines(
  evaluation_results: dict[str, SuiteSafetyDetails],
  summary_data: dict[str, Any],
  missing_filter_suites: list[str],
  vs_prod: dict[str, int] | None = None,
) -> list[str]:
  """Formats human-readable summary lines for step_text."""
  total_skipped = summary_data['total_rts_skipped_tests']
  total_inactive_skipped = summary_data.get(
    'total_rts_inactive_skipped_tests', 0
  )
  results_list = evaluation_results.values()

  if summary_data['had_unexpected_failures']:
    test_recall_pct = summary_data['test_recall_rate'] * 100
    builder_recall_pct = summary_data['builder_recall_rate'] * 100
    inactive_results = [
      res for res in results_list if not res.get('actively_filtered', False)
    ]
    actual_failures = sum(
      res.get('unexpected_failures_count', 0) for res in inactive_results
    )
    caught_failures = sum(
      res.get('caught_failures_count', 0) for res in inactive_results
    )
    summary_lines = [
      'RTS Evaluation Summary',
      'Overall Test Recall: %.2f%% (%d/%d caught)'
      % (test_recall_pct, caught_failures, actual_failures),
      'Overall Builder Recall: %.2f%%' % builder_recall_pct,
    ]
  else:
    summary_lines = [
      'RTS Evaluation Summary',
      'Overall Test Recall: 100.00% (0/0 caught)',
      'Overall Builder Recall: 100.00%',
    ]

  if total_skipped > 0:
    summary_lines.append('Total Tests Skipped by RTS: %d' % total_skipped)
  if total_inactive_skipped > 0:
    summary_lines.append(
      'Total Inactive Tests Skipped by RTS: %d' % total_inactive_skipped
    )
  if vs_prod is not None:
    summary_lines.append(
      'vs. prod: %d overlap, %d only exp, %d only prod (prod=%d, exp=%d)'
      % (
        vs_prod['overlap_skipped_tests'],
        vs_prod['only_exp_skipped_tests'],
        vs_prod['only_prod_skipped_tests'],
        vs_prod['prod_skipped_tests'],
        vs_prod['exp_skipped_tests'],
      )
    )

  if missing_filter_suites:
    summary_lines.append('')
    summary_lines.append(
      'Missing RTS filter files for: %s'
      % ', '.join(sorted(missing_filter_suites))
    )

  return summary_lines


def _get_suite_safety_details(
  evaluation_results: dict[str, SuiteSafetyDetails],
  include_active: bool = True,
) -> dict[str, SuiteSafetyDetails]:
  """Filters suite results down to missed, invalid, or optionally active."""
  return {
    name: res
    for name, res in evaluation_results.items()
    if (
      (include_active and res.get('actively_filtered', False))
      or res.get('test_recall_rate', 1.0) < 1.0
      or res.get('is_invalid', False)
    )
  }


def _present_evaluation_results(
  api: recipe_api.RecipeApi,
  presentation: StepPresentation,
  evaluation_results: dict[str, SuiteSafetyDetails],
  summary_data: dict[str, Any],
  missing_filter_suites: list[str],
) -> None:
  """Presents RTS evaluation results as a step and output properties."""
  presentation.step_text = '\n'.join(
    _format_summary_lines(
      evaluation_results, summary_data, missing_filter_suites
    )
  )

  suite_safety_details = _get_suite_safety_details(evaluation_results)
  presentation.properties['rts_safety_summary'] = summary_data
  if suite_safety_details:
    presentation.properties['rts_suite_safety_details'] = suite_safety_details
    presentation.logs['rts_suite_safety_details'] = api.m.json.dumps(
      suite_safety_details, indent=2
    ).splitlines()


def _calculate_vs_prod_diff(
  exp_skipped_by_suite: dict[str, set[str]],
  prod_skipped_by_suite: dict[str, set[str]],
) -> dict[str, int]:
  """Calculates aggregate .filter entry overlap and diff counts against prod."""
  prod_skipped = 0
  exp_skipped = 0
  overlap_skipped = 0
  for suite_name in set(exp_skipped_by_suite) | set(prod_skipped_by_suite):
    exp_set = exp_skipped_by_suite.get(suite_name, set())
    prod_set = prod_skipped_by_suite.get(suite_name, set())
    prod_skipped += len(prod_set)
    exp_skipped += len(exp_set)
    overlap_skipped += len(exp_set & prod_set)
  return {
    'prod_skipped_tests': prod_skipped,
    'exp_skipped_tests': exp_skipped,
    'overlap_skipped_tests': overlap_skipped,
    'only_exp_skipped_tests': exp_skipped - overlap_skipped,
    'only_prod_skipped_tests': prod_skipped - overlap_skipped,
  }


def _evaluate_single_experimental_ref(
  api: recipe_api.RecipeApi,
  build_dir: Path,
  tests: list[steps.Test],
  banned_suites: set[str],
  active_suites: set[str],
  cipd_ref: str,
  prod_skipped_by_suite: dict[str, set[str]] | None,
) -> dict[str, Any]:
  """Evaluates one experimental model ref in shadow mode."""
  with api.m.step.nest(f'evaluate ({cipd_ref})') as presentation:
    exp_dir = api.experimental_filter_file_dir(build_dir, cipd_ref)
    if not api.m.path.exists(exp_dir):
      presentation.step_text = (
        'Experimental filter directory not found; skipping.'
      )
      return {'status': 'SKIPPED'}

    try:
      evaluation_results, missing_filter_suites, skipped_by_suite = (
        _evaluate_all_tests(
          api,
          build_dir,
          tests,
          banned_suites,
          active_suites,
          filter_dir=exp_dir,
        )
      )
      if not evaluation_results:
        presentation.step_text = (
          'No RTS targets had generated filter files or test results.'
        )
        return {'status': 'SKIPPED'}

      summary_data = _calculate_overall_summary(evaluation_results)
      vs_prod = (
        _calculate_vs_prod_diff(skipped_by_suite, prod_skipped_by_suite)
        if prod_skipped_by_suite is not None
        else None
      )
      presentation.step_text = '\n'.join(
        _format_summary_lines(
          evaluation_results,
          summary_data,
          missing_filter_suites,
          vs_prod=vs_prod,
        )
      )

      result: dict[str, Any] = {
        'status': 'SUCCESS',
        'summary': summary_data,
      }
      if vs_prod is not None:
        result['vs_prod'] = vs_prod

      suite_safety_details = _get_suite_safety_details(
        evaluation_results, include_active=False
      )
      if suite_safety_details:
        result['suite_safety_details'] = suite_safety_details
        presentation.logs['rts_suite_safety_details'] = api.m.json.dumps(
          suite_safety_details, indent=2
        ).splitlines()

      return result
    except Exception as e:
      api.record_experimental_rts_failure(
        e, f'Experimental RTS evaluation failed ({cipd_ref})', presentation
      )
      return {'status': 'ERROR', 'error': str(e)}


def evaluate_experimental_rts(
  api: recipe_api.RecipeApi,
  build_dir: Path,
  tests: list[steps.Test],
  banned_suites: set[str],
  active_suites: set[str],
  exp_refs: list[str],
  prod_skipped_by_suite: dict[str, set[str]] | None = None,
) -> None:
  """Evaluates experimental RTS model refs in shadow mode.

  Args:
    api: The RecipeApi instance.
    build_dir: Path to the root build directory containing generated RTS filter
      files.
    tests: A list of Test objects to evaluate against their ResultDB test
      results.
    banned_suites: Set of suite names banned from RTS filtering.
    active_suites: Set of suite names actively filtered by prod RTS whose
      ResultDB results are incomplete and excluded from recall calculation.
    exp_refs: Experimental CIPD model refs to evaluate.
    prod_skipped_by_suite: Already-parsed prod skipped test sets for vs_prod
      diffing, or None if prod evaluation was skipped or failed.
  """
  active_suites = active_suites or set()
  with api.m.step.nest(
    'Evaluate experimental chromium-rts safety'
  ) as presentation:
    exp_futs = [
      api.m.futures.spawn(
        _evaluate_single_experimental_ref,
        api,
        build_dir,
        tests,
        banned_suites,
        active_suites,
        cipd_ref,
        prod_skipped_by_suite,
        __name=f'rts-eval-{cipd_ref}',
        __meta=cipd_ref,
      )
      for cipd_ref in exp_refs
    ]
    results: dict[str, dict[str, Any]] = {}
    for fut in api.m.futures.iwait(exp_futs):
      results[fut.meta] = fut.result()
    evaluations = {cipd_ref: results[cipd_ref] for cipd_ref in exp_refs}
    presentation.properties['rts_experimental_evaluations'] = evaluations
