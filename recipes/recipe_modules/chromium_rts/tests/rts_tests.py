# Copyright 2024 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from recipe_engine import post_process

from RECIPE_MODULES.build.chromium_tests.steps import MockTestSpec

from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium, chromium_rts, chromium_tests
from RECIPE_MODULES.build.chromium_rts.api import RTS_VARIANT
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  cipd,
  file,
  path,
  platform,
  properties,
  raw_io,
)


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  chromium: chromium.API
  chromium_rts: chromium_rts.API
  chromium_tests: chromium_tests.API
  file: file.API
  path: path.API
  platform: platform.API
  properties: properties.API
  raw_io: raw_io.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  chromium: chromium.TEST_API
  cipd: cipd.TEST_API
  file: file.TEST_API
  path: path.TEST_API
  platform: platform.TEST_API
  properties: properties.TEST_API
  raw_io: raw_io.TEST_API


def _assert_experimental_filter_error_keys(check, step_odict, expected_keys):
  props = post_process.GetBuildProperties(step_odict)
  if check('rts_experimental_filter_errors' in props):
    check(set(props['rts_experimental_filter_errors']) == expected_keys)


def RunSteps(api: DEPS):
  experiments = api.buildbucket.build.input.experiments
  expected_use_prod = 'chromium_rts.filter_file_analysis' in experiments
  expected_generate = bool(
    {'chromium_rts.filter_file_analysis', 'chromium_rts.experimental_model'}
    & set(experiments)
  )
  assert api.chromium_rts._should_use_prod_filters() == expected_use_prod
  assert api.chromium_rts._should_generate_filters() == expected_generate

  assert api.chromium_rts.get_experiment_names() == {
    'chromium_rts.filter_file_analysis',
    'chromium_rts.experimental_model',
  }

  api.chromium_rts.generate_filter_files(
    api.path.start_dir,
    api.path.cleanup_dir,
    affected_files=api.properties.get('affected_files', []),
    tests=[
      MockTestSpec.create(
        name=t,
        runs_on_swarming=True,
        enable_rts_filtering=api.properties.get('enable_rts_filtering', False),
      ).get_test(api.chromium_tests)
      for t in api.properties.get('targets', [])
    ],
  )
  expected_experimental_refs = api.properties.get('expected_experimental_refs')
  if expected_experimental_refs is not None:
    assert api.chromium_rts.get_experimental_model_refs() == list(
      expected_experimental_refs
    )
  expected_filter_dirs = api.properties.get('expected_filter_dirs')
  if expected_filter_dirs is not None:
    actual_dirs = [
      str(d)
      for d in api.chromium_rts.get_filter_file_dirs(api.path.cleanup_dir)
    ]
    assert actual_dirs == list(expected_filter_dirs), actual_dirs
  expected_filter_files = api.properties.get('expected_filter_files')
  if expected_filter_files is not None:
    actual_files = [
      str(f) for f in api.chromium_rts.find_filter_files(api.path.cleanup_dir)
    ]
    assert actual_files == list(expected_filter_files), actual_files
  mock_test = MockTestSpec.create(
    name='blink_web_tests',
    runs_on_swarming=True,
    enable_rts_filtering=api.properties.get('enable_rts_filtering', False),
  ).get_test(api.chromium_tests)
  banned_test = MockTestSpec.create(
    name='blink_python_tests', runs_on_swarming=True
  ).get_test(api.chromium_tests)
  tests = [banned_test, mock_test]

  if not api.properties.get('skip_isolate_filter_files', False):
    api.chromium_rts.isolate_filter_files(
      api.path.cleanup_dir,
      tests,
    )

  command_line_variants = api.chromium_rts.get_command_line_variants(
    api.path.cleanup_dir,
    {
      'blink_web_tests': ['/bin/run_tests', '--some-arg'],
      'blink_python_tests': ['/bin/run_python_tests'],
    },
    tests,
  )
  if api.chromium_rts._should_use_prod_filters(tests):
    expected_variants = {}
    if api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter')
    ):
      expected_variants['rts'] = {
        'blink_web_tests': [
          '/bin/run_tests',
          '--some-arg',
          '--test-launcher-filter-file=gen/rts/blink_web_tests.filter',
        ]
      }
    if api.path.exists(
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_web_tests_inverted.filter'
      )
    ):
      expected_variants['rts_complement'] = {
        'blink_web_tests': [
          '/bin/run_tests',
          '--some-arg',
          '--test-launcher-filter-file=gen/rts/blink_web_tests_inverted.filter',
        ]
      }
    assert command_line_variants == expected_variants
  else:
    assert command_line_variants == {}

  if api.properties.get('simulate_orchestrator', False):
    api.chromium_rts._rts_disabled = False

  mock_test_filtered = MockTestSpec.create(
    name='blink_web_tests',
    runs_on_swarming=True,
    enable_rts_filtering=True,
  ).get_test(api.chromium_tests)
  api.chromium_rts.set_swarming_test_execution_info(
    mock_test_filtered, command_line_variants, variant=RTS_VARIANT
  )
  step_messages = []
  api.chromium_rts.append_test_step_text(mock_test_filtered, step_messages)
  if api.chromium_rts._rts_disabled:
    assert not step_messages

  api.chromium_rts.start_evaluation(api.path.cleanup_dir, [mock_test])
  api.chromium_rts.wait_for_evaluation()
  if not api.chromium_rts._should_analyze():
    api.chromium_rts.evaluate_rts(api.path.cleanup_dir, [mock_test])


def GenTests(api: TEST_DEPS):
  yield api.test(
    'basic',
    api.chromium.try_build(builder='linux-rel'),
    api.post_process(
      post_process.DoesNotRun, 'generate chromium-rts filter files'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_enabled',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.post_process(
      post_process.StepCommandContains,
      'install RTS model',
      ['chromium/rts/model/linux-amd64 prod'],
    ),
    api.post_process(
      post_process.StepTextContains,
      'install RTS model',
      ['instance_id: resolved-instance_id-of-prod------------'],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_model_version',
      'resolved-instance_id-of-prod------------',
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      [
        '[CLEANUP]/rts-model/rts-chromium',
        'select',
        '-checkout',
        '[START_DIR]',
        '-model-dir',
        '[CLEANUP]/rts-model',
        '-out',
        '[CLEANUP]/gen/rts',
      ],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'generate chromium-rts filter files',
      ['-expected-targets-path'],
    ),
    api.post_process(
      post_process.DoesNotRun, 'read rts_experimental_models.json'
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files',
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_enabled_win',
    api.platform('win', 64),
    api.chromium.try_build(
      builder='win-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      [
        '[CLEANUP]\\rts-model\\rts-chromium.exe',
        'select',
        '-checkout',
        '[START_DIR]',
        '-model-dir',
        '[CLEANUP]\\rts-model',
        '-out',
        '[CLEANUP]\\gen\\rts',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_enabled_with_banned_suites',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_python_tests.filter'),
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter'),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_skip_tests_enabled',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter'),
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_web_tests_inverted.filter'
      ),
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_python_tests.filter'),
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_python_tests_inverted.filter'
      ),
      api.path.cleanup_dir.joinpath('blink_web_tests.isolate'),
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_skip_tests_missing_isolate',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter'),
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_web_tests_inverted.filter'
      ),
    ),
    api.post_process(
      post_process.MustRun,
      'add RTS filter files to isolates.missing isolate files',
    ),
    api.post_process(
      post_process.StepSuccess,
      'add RTS filter files to isolates.missing isolate files',
    ),
    api.post_process(
      post_process.StepTextContains,
      'add RTS filter files to isolates.missing isolate files',
      ['blink_web_tests'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_enabled_with_affected_files',
    api.properties(affected_files=['foo/bar.cc', 'baz.py']),
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      [
        '-changed-files-path',
      ],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      ['-gen-inverse'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_model_fetch_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('install RTS model', retcode=1),
    api.post_process(post_process.MustRun, 'install RTS model'),
    api.post_process(post_process.StepFailure, 'install RTS model'),
    api.post_process(
      post_process.StepTextContains,
      'install RTS model',
      ['Failed to install RTS model, falling back to all tests'],
    ),
    api.post_process(
      post_process.LogContains,
      'install RTS model',
      'exception',
      ['Traceback'],
    ),
    api.post_process(
      post_process.DoesNotRun, 'generate chromium-rts filter files'
    ),
    api.post_process(post_process.PropertyEquals, 'rts_failed', True),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_filter_generation_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('generate chromium-rts filter files', retcode=1),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepTextContains,
      'generate chromium-rts filter files',
      ['RTS filter generation failed, falling back to all tests'],
    ),
    api.post_process(
      post_process.LogContains,
      'generate chromium-rts filter files',
      'exception',
      ['Traceback'],
    ),
    api.post_process(post_process.PropertyEquals, 'rts_failed', True),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_banned_suites_read_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data(
      'add RTS filter files to isolates.read rts_banned_suites.json',
      retcode=1,
    ),
    api.post_process(
      post_process.MustRun,
      'add RTS filter files to isolates.read rts_banned_suites.json',
    ),
    api.post_process(
      post_process.StepFailure,
      'add RTS filter files to isolates.read rts_banned_suites.json',
    ),
    api.post_process(
      post_process.StepTextContains,
      'add RTS filter files to isolates.read rts_banned_suites.json',
      ['Failed to read banned suites, disabling RTS'],
    ),
    api.post_process(
      post_process.LogContains,
      'add RTS filter files to isolates.read rts_banned_suites.json',
      'exception',
      ['Traceback'],
    ),
    api.post_process(
      post_process.StepFailure, 'add RTS filter files to isolates'
    ),
    api.post_process(
      post_process.StepTextContains,
      'add RTS filter files to isolates',
      ['RTS failed during banned suites lookup'],
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_isolate_filter_files_failure',
    api.properties(simulate_orchestrator=True),
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter'),
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_web_tests_inverted.filter'
      ),
      api.path.cleanup_dir.joinpath('blink_web_tests.isolate'),
    ),
    api.step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      retcode=1,
    ),
    api.post_process(post_process.MustRun, 'add RTS filter files to isolates'),
    api.post_process(
      post_process.StepFailure, 'add RTS filter files to isolates'
    ),
    api.post_process(
      post_process.StepTextContains,
      'add RTS filter files to isolates',
      ['Adding RTS filter files to isolates failed, falling back to all tests'],
    ),
    api.post_process(
      post_process.LogContains,
      'add RTS filter files to isolates',
      'exception',
      ['Traceback'],
    ),
    api.post_process(post_process.PropertyEquals, 'rts_failed', True),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_skip_tests_fallback_after_generation_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('generate chromium-rts filter files', retcode=1),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.DoesNotRun, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_skipped_after_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('install RTS model', retcode=1),
    api.post_process(post_process.MustRun, 'install RTS model'),
    api.post_process(post_process.StepFailure, 'install RTS model'),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_evaluation_failure',
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.path.exists(
      api.path.cleanup_dir.joinpath('gen', 'rts', 'blink_web_tests.filter'),
      api.path.cleanup_dir.joinpath(
        'gen', 'rts', 'blink_web_tests_inverted.filter'
      ),
      api.path.cleanup_dir.joinpath('blink_web_tests.isolate'),
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.step_data(
      'Evaluate chromium-rts safety.read blink_web_tests filter file',
      retcode=1,
    ),
    api.post_process(post_process.MustRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StepFailure, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals, 'rts_evaluation_status', 'ERROR'
    ),
    api.post_process(
      post_process.StepTextContains,
      'Evaluate chromium-rts safety',
      ['RTS safety evaluation encountered internal error'],
    ),
    api.post_process(
      post_process.LogContains,
      'Evaluate chromium-rts safety',
      'exception',
      ['Traceback'],
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_command_line_variants_fallback_on_banned_suites_failure',
    api.properties(skip_isolate_filter_files=True),
    api.chromium.try_build(
      builder='linux-rel', experiments=['chromium_rts.filter_file_analysis']
    ),
    api.step_data('read rts_banned_suites.json', retcode=1),
    api.post_process(post_process.MustRun, 'read rts_banned_suites.json'),
    api.post_process(post_process.StepFailure, 'read rts_banned_suites.json'),
    api.post_process(
      post_process.LogContains,
      'read rts_banned_suites.json',
      'exception',
      ['Traceback'],
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_enabled_with_targets',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.filter_file_analysis'],
    ),
    api.properties(
      targets=['blink_web_tests', 'blink_python_tests', 'missing_target']
    ),
    api.step_data(
      'generate chromium-rts filter files',
      api.raw_io.stream_output_text(
        'unable to generate filter file for "missing_target" because its '
        'tests do not report test location metadata',
        stream='stderr',
      ),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      [
        '-expected-targets-path',
        'blink_web_tests\nmissing_target',
      ],
    ),
    api.post_process(
      post_process.StepTextContains,
      'generate chromium-rts filter files',
      [
        'unable to generate filter file for "missing_target"',
      ],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_generate_filter_files_banned_suites_failure',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.filter_file_analysis'],
    ),
    api.properties(targets=['blink_web_tests']),
    api.step_data('read rts_banned_suites.json', retcode=1),
    api.post_process(post_process.MustRun, 'read rts_banned_suites.json'),
    api.post_process(post_process.StepFailure, 'read rts_banned_suites.json'),
    api.post_process(post_process.DoesNotRun, 'install RTS model'),
    api.post_process(
      post_process.DoesNotRun, 'generate chromium-rts filter files'
    ),
    api.post_process(post_process.PropertyEquals, 'rts_failed', True),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_multiple',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.properties(
      targets=['blink_web_tests'],
      expected_experimental_refs=['exp_a', 'exp_b'],
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_a',
        '[CLEANUP]/gen/rts_experiments/exp_b',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(
        [
          'exp_a',
          'exp_b',
          'exp_a',
          'prod',
          'PROD',
          'Exp_A',
          'exp/v1',
          'bad.',
          'a' * 65,
          '.',
          '../bad',
        ]
      ),
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
    ),
    api.post_process(
      post_process.StepTextContains,
      'read rts_experimental_models.json',
      ['Skipped invalid/duplicate refs:', "'PROD'", "'exp/v1'", "'bad.'"],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'generate chromium-rts filter files',
      ['-gen-inverse'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate experimental chromium-rts filter files.'
      'install experimental RTS model (exp_a)',
      ['chromium/rts/experimental/linux-amd64 exp_a'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate experimental chromium-rts filter files.'
      'install experimental RTS model (exp_b)',
      ['chromium/rts/experimental/linux-amd64 exp_b'],
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_model_versions',
      {
        'exp_a': 'resolved-instance_id-of-exp_a-----------',
        'exp_b': 'resolved-instance_id-of-exp_b-----------',
      },
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate experimental chromium-rts filter files.select (exp_a)',
      [
        '[CLEANUP]/rts-model-experiments/exp_a/rts-chromium',
        'select',
        '-checkout',
        '[START_DIR]',
        '-model-dir',
        '[CLEANUP]/rts-model-experiments/exp_a',
        '-out',
        '[CLEANUP]/gen/rts_experiments/exp_a',
      ],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'generate experimental chromium-rts filter files.select (exp_a)',
      ['-gen-inverse'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate experimental chromium-rts filter files.select (exp_b)',
      [
        '[CLEANUP]/rts-model-experiments/exp_b/rts-chromium',
        'select',
        '-checkout',
        '[START_DIR]',
        '-model-dir',
        '[CLEANUP]/rts-model-experiments/exp_b',
        '-out',
        '[CLEANUP]/gen/rts_experiments/exp_b',
      ],
    ),
    api.post_process(
      post_process.DoesNotRun, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_experimental_filter_errors'
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_prod_and_experimental_models_together',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      targets=['blink_web_tests'],
      expected_experimental_refs=['exp_a'],
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_a',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests_inverted.filter',
      api.path.cleanup_dir / 'blink_web_tests.isolate',
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      ['-gen-inverse'],
    ),
    api.post_process(
      post_process.StepCommandDoesNotContain,
      'generate experimental chromium-rts filter files.select (exp_a)',
      ['-gen-inverse'],
    ),
    api.post_process(
      post_process.StepSuccess,
      'generate experimental chromium-rts filter files.select (exp_a)',
    ),
    api.post_process(
      post_process.StepSuccess, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_model_versions',
      {'exp_a': 'resolved-instance_id-of-exp_a-----------'},
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_capped',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.properties(
      expected_experimental_refs=['exp_a', 'exp_b', 'exp_c'],
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_a',
        '[CLEANUP]/gen/rts_experiments/exp_b',
        '[CLEANUP]/gen/rts_experiments/exp_c',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a', 'exp_b', 'exp_c', 'exp_d']),
    ),
    api.post_process(
      post_process.StepTextContains,
      'read rts_experimental_models.json',
      ['Ignored refs exceeding max (3): exp_d'],
    ),
    api.post_process(
      post_process.StepSuccess,
      'generate experimental chromium-rts filter files.select (exp_c)',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files.select (exp_d)',
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_fetch_failure_isolated',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      targets=['blink_web_tests'],
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_b',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a', 'exp_b']),
    ),
    api.override_step_data(
      'generate experimental chromium-rts filter files.'
      'install experimental RTS model (exp_a)',
      api.cipd.example_error('no such ref'),
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
      api.path.cleanup_dir / 'blink_web_tests.isolate',
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure,
      'generate experimental chromium-rts filter files.'
      'install experimental RTS model (exp_a)',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files.select (exp_a)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'generate experimental chromium-rts filter files.select (exp_b)',
    ),
    api.post_process(
      post_process.StepSuccess, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_model_versions',
      {'exp_b': 'resolved-instance_id-of-exp_b-----------'},
    ),
    api.post_process(_assert_experimental_filter_error_keys, {'exp_a'}),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_select_failure_isolated',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      targets=['blink_web_tests'],
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_b',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a', 'exp_b']),
    ),
    api.step_data(
      'generate experimental chromium-rts filter files.select (exp_a)',
      retcode=1,
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
      api.path.cleanup_dir / 'blink_web_tests.isolate',
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure,
      'generate experimental chromium-rts filter files.select (exp_a)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'generate experimental chromium-rts filter files.select (exp_b)',
    ),
    api.post_process(
      post_process.StepSuccess, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.DoesNotRun,
      'Evaluate experimental chromium-rts safety.evaluate (exp_a)',
    ),
    api.post_process(
      post_process.MustRun,
      'Evaluate experimental chromium-rts safety.evaluate (exp_b)',
    ),
    api.post_process(
      post_process.PropertyEquals,
      'rts_experimental_model_versions',
      {
        'exp_a': 'resolved-instance_id-of-exp_a-----------',
        'exp_b': 'resolved-instance_id-of-exp_b-----------',
      },
    ),
    api.post_process(_assert_experimental_filter_error_keys, {'exp_a'}),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_all_select_failed_skips_evaluation',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(skip_isolate_filter_files=True),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.step_data(
      'generate experimental chromium-rts filter files.select (exp_a)',
      retcode=1,
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
    ),
    api.post_process(
      post_process.StepFailure,
      'generate experimental chromium-rts filter files.select (exp_a)',
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(
      post_process.DoesNotRun, 'Evaluate experimental chromium-rts safety'
    ),
    api.post_process(_assert_experimental_filter_error_keys, {'exp_a'}),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_select_timeout_isolated',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      expected_filter_dirs=[
        '[CLEANUP]/gen/rts',
        '[CLEANUP]/gen/rts_experiments/exp_b',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a', 'exp_b']),
    ),
    api.step_data(
      'generate experimental chromium-rts filter files.select (exp_a)',
      times_out_after=60,
    ),
    api.post_process(
      post_process.StepFailure,
      'generate experimental chromium-rts filter files.select (exp_a)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'generate experimental chromium-rts filter files.select (exp_b)',
    ),
    api.post_process(_assert_experimental_filter_error_keys, {'exp_a'}),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_config_read_failure',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json', api.file.errno('ENOENT')
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts' / 'blink_web_tests.filter',
      api.path.cleanup_dir / 'blink_web_tests.isolate',
    ),
    api.override_step_data(
      'add RTS filter files to isolates.Read [CLEANUP]/blink_web_tests.isolate',
      api.file.read_json({'variables': {'files': []}}),
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure, 'read rts_experimental_models.json'
    ),
    api.post_process(
      post_process.PropertiesContain, 'rts_experimental_config_error'
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files',
    ),
    api.post_process(
      post_process.StepSuccess, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.StepSuccess, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_invalid_config_type',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json({'not': 'a_list'}),
    ),
    api.post_process(post_process.DoesNotRun, 'install RTS model'),
    api.post_process(
      post_process.DoesNotRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepFailure, 'read rts_experimental_models.json'
    ),
    api.post_process(
      post_process.PropertiesContain, 'rts_experimental_config_error'
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files',
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_models_empty_config',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.post_process(post_process.MustRun, 'read rts_experimental_models.json'),
    api.post_process(post_process.DoesNotRun, 'install RTS model'),
    api.post_process(
      post_process.DoesNotRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files',
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  for label, failing_step, step_result, expect_exp_not_run in (
    ('select', 'generate chromium-rts filter files', None, False),
    ('install', 'install RTS model', api.cipd.example_error('failed'), False),
    (
      'banned_suites',
      'read rts_banned_suites.json',
      api.file.errno('ENOENT'),
      True,
    ),
  ):
    step_override = (
      api.override_step_data(failing_step, step_result)
      if step_result is not None
      else api.step_data(failing_step, retcode=1)
    )
    extra_checks = [
      api.post_process(
        post_process.DoesNotRun if expect_exp_not_run else post_process.MustRun,
        'generate experimental chromium-rts filter files',
      )
    ]
    yield api.test(
      f'rts_experimental_only_prod_{label}_failure_no_prod_properties',
      api.chromium.try_build(
        builder='linux-rel',
        experiments=['chromium_rts.experimental_model'],
      ),
      api.properties(
        targets=['blink_web_tests'],
        expected_filter_dirs=['[CLEANUP]/gen/rts'],
      ),
      api.step_data(
        'read rts_experimental_models.json',
        api.file.read_json(['exp_a']),
      ),
      step_override,
      api.post_process(post_process.StepFailure, failing_step),
      *extra_checks,
      api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
      api.post_process(
        post_process.PropertiesDoNotContain, 'rts_failure_reason'
      ),
      api.post_process(
        post_process.PropertiesDoNotContain,
        'rts_experimental_model_versions',
      ),
      api.post_process(
        post_process.PropertiesDoNotContain,
        'rts_experimental_filter_errors',
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
    )

  yield api.test(
    'rts_prod_and_experimental_prod_failure',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=[
        'chromium_rts.filter_file_analysis',
        'chromium_rts.experimental_model',
      ],
    ),
    api.properties(
      targets=['blink_web_tests'],
      expected_filter_dirs=['[CLEANUP]/gen/rts'],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_a']),
    ),
    api.step_data('generate chromium-rts filter files', retcode=1),
    api.post_process(
      post_process.StepFailure, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.MustRun, 'generate experimental chromium-rts filter files'
    ),
    api.post_process(post_process.PropertyEquals, 'rts_failed', True),
    api.post_process(post_process.PropertiesContain, 'rts_failure_reason'),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_experimental_model_versions'
    ),
    api.post_process(
      post_process.PropertiesDoNotContain, 'rts_experimental_filter_errors'
    ),
    api.post_process(
      post_process.DoesNotRun, 'add RTS filter files to isolates'
    ),
    api.post_process(post_process.DoesNotRun, 'Evaluate chromium-rts safety'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_prod_filtering_without_experiments',
    api.chromium.try_build(builder='linux-rel'),
    api.properties(
      targets=['blink_web_tests'],
      enable_rts_filtering=True,
    ),
    api.post_process(
      post_process.MustRun, 'generate chromium-rts filter files'
    ),
    api.post_process(
      post_process.StepCommandContains,
      'generate chromium-rts filter files',
      ['-gen-inverse'],
    ),
    api.post_process(post_process.MustRun, 'add RTS filter files to isolates'),
    api.post_process(
      post_process.DoesNotRun, 'read rts_experimental_models.json'
    ),
    api.post_process(
      post_process.DoesNotRun,
      'generate experimental chromium-rts filter files',
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_filter_errors_preserved_across_gen_and_glob',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.properties(
      expected_filter_files=[
        '[CLEANUP]/gen/rts/blink_web_tests.filter',
        '[CLEANUP]/gen/rts_experiments/exp_ok/blink_web_tests.filter',
      ],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_gen_fail', 'exp_glob_fail', 'exp_ok']),
    ),
    api.step_data(
      'generate experimental chromium-rts filter files.select (exp_gen_fail)',
      retcode=1,
    ),
    api.path.exists(
      api.path.cleanup_dir / 'gen' / 'rts',
      api.path.cleanup_dir / 'gen' / 'rts_experiments' / 'exp_glob_fail',
      api.path.cleanup_dir / 'gen' / 'rts_experiments' / 'exp_ok',
    ),
    api.step_data(
      'find generated RTS filter files',
      api.file.glob_paths(['blink_web_tests.filter']),
    ),
    api.step_data(
      'find generated experimental RTS filter files.find (exp_ok)',
      api.file.glob_paths(['blink_web_tests.filter']),
    ),
    api.override_step_data(
      'find generated experimental RTS filter files.find (exp_glob_fail)',
      api.file.errno('EACCES'),
    ),
    api.post_process(
      post_process.StepFailure,
      'generate experimental chromium-rts filter files.select (exp_gen_fail)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'find generated experimental RTS filter files',
    ),
    api.post_process(
      post_process.StepFailure,
      'find generated experimental RTS filter files.find (exp_glob_fail)',
    ),
    api.post_process(
      post_process.StepSuccess,
      'find generated experimental RTS filter files.find (exp_ok)',
    ),
    api.post_process(
      _assert_experimental_filter_error_keys, {'exp_gen_fail', 'exp_glob_fail'}
    ),
    api.post_process(post_process.PropertiesDoNotContain, 'rts_failed'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'rts_experimental_find_filter_files_skips_missing_dir',
    api.chromium.try_build(
      builder='linux-rel',
      experiments=['chromium_rts.experimental_model'],
    ),
    api.properties(
      expected_filter_files=['[CLEANUP]/gen/rts/blink_web_tests.filter'],
    ),
    api.step_data(
      'read rts_experimental_models.json',
      api.file.read_json(['exp_missing']),
    ),
    api.path.exists(api.path.cleanup_dir / 'gen' / 'rts'),
    api.step_data(
      'find generated RTS filter files',
      api.file.glob_paths(['blink_web_tests.filter']),
    ),
    api.post_process(
      post_process.StepSuccess,
      'find generated experimental RTS filter files',
    ),
    api.post_process(
      post_process.DoesNotRun,
      'find generated experimental RTS filter files.find (exp_missing)',
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.DropExpectation),
  )
