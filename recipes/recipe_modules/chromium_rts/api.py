# Copyright 2024 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import re
import traceback
from typing import TYPE_CHECKING

from recipe_engine import recipe_api, step_data
from recipe_engine.config_types import Path

if TYPE_CHECKING:
  from RECIPE_MODULES.build.chromium_tests.steps import Test

from . import evaluation

RTS_VARIANT = 'rts'
RTS_COMPLEMENT_VARIANT = 'rts_complement'
TEST_RTS_MODEL_EXPERIMENT = 'chromium_rts.filter_file_analysis'
EXPERIMENTAL_RTS_MODEL_EXPERIMENT = 'chromium_rts.experimental_model'
RTS_MODEL_CIPD_PREFIX = 'chromium/rts/model/'
RTS_EXPERIMENTAL_MODEL_CIPD_PREFIX = 'chromium/rts/experimental/'
DEFAULT_TARGET_CHANGE_RECALL = 0.95
PROD_MODEL_REF = 'prod'
MAX_MODEL_REF_LEN = 64
MAX_EXPERIMENTAL_MODELS = 3
EXPERIMENTAL_RTS_SELECT_TIMEOUT_SECS = 30
VALID_MODEL_REF_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')


class ChromiumRtsApi(recipe_api.RecipeApi):
  """An interaction module with Regression Test Selection (RTS) for Chromium."""

  def __init__(self, **kwargs):
    super().__init__(**kwargs)
    self._evaluation_future = None
    self._banned_suites = None
    self._experimental_model_refs: list[str] | None = None
    self._generated_experimental_model_refs: list[str] = []
    self._experimental_filter_errors: dict[str, str] = {}
    self._experimental_generation_ran: bool = False
    self._overwritten_tests: set[str] = set()
    # Tests running the 'rts_complement' command line, i.e. the skipped tests.
    self._complement_tests: set[str] = set()
    self._rts_disabled: bool = False

  def get_experiment_names(self) -> set[str]:
    """Returns the set of RTS experiment names."""
    return {TEST_RTS_MODEL_EXPERIMENT, EXPERIMENTAL_RTS_MODEL_EXPERIMENT}

  def _should_run_experimental_models(self) -> bool:
    """Whether experimental RTS models should run in shadow mode."""
    return (
      EXPERIMENTAL_RTS_MODEL_EXPERIMENT
      in self.m.buildbucket.build.input.experiments
    )

  def get_experimental_model_refs(self) -> list[str]:
    """Loads and validates active experimental CIPD model refs."""
    if self._experimental_model_refs is not None:
      return self._experimental_model_refs

    resource_path = self.resource('rts_experimental_models.json')
    try:
      raw_refs = self.m.file.read_json(
        'read rts_experimental_models.json',
        resource_path,
        test_data=[],
      )
      read_presentation = self.m.step.active_result.presentation
      if not isinstance(raw_refs, list):
        raise ValueError('Expected a JSON list in rts_experimental_models.json')
    except Exception as e:
      presentation = self.m.step.active_result.presentation
      self.record_experimental_rts_failure(
        e, 'Failed to read experimental models config', presentation
      )
      presentation.properties['rts_experimental_config_error'] = str(e)
      self._experimental_model_refs = []
      return self._experimental_model_refs

    refs = []
    seen = set()
    skipped = []
    capped = []
    for ref in raw_refs:
      if (
        not isinstance(ref, str)
        or ref in seen
        or ref == PROD_MODEL_REF
        or len(ref) > MAX_MODEL_REF_LEN
        or ref.endswith('.')
        or not VALID_MODEL_REF_RE.fullmatch(ref)
      ):
        skipped.append(repr(ref))
        continue
      seen.add(ref)
      if len(refs) >= MAX_EXPERIMENTAL_MODELS:
        capped.append(ref)
        continue
      refs.append(ref)

    notes = []
    if skipped:
      notes.append(f'Skipped invalid/duplicate refs: {", ".join(skipped)}')
    if capped:
      notes.append(
        f'Ignored refs exceeding max ({MAX_EXPERIMENTAL_MODELS}): '
        f'{", ".join(capped)}'
      )
    if notes:
      read_presentation.step_text = '\n'.join(notes)

    self._experimental_model_refs = refs
    return self._experimental_model_refs

  def _should_use_prod_filters(self, tests: list[Test] | None = None) -> bool:
    """Whether prod RTS filters should be isolated and wired into commands."""
    if self._rts_disabled:
      return False
    return (
      TEST_RTS_MODEL_EXPERIMENT in self.m.buildbucket.build.input.experiments
    ) or (tests is not None and any(t.enable_rts_filtering for t in tests))

  def _should_generate_filters(self, tests: list[Test] | None = None) -> bool:
    """Whether RTS filter file generation should run."""
    return not self._rts_disabled and (
      self._should_use_prod_filters(tests)
      or self._should_run_experimental_models()
    )

  def _should_analyze(self) -> bool:
    """Whether RTS safety analysis should run."""
    if self._rts_disabled:
      return False
    return (
      TEST_RTS_MODEL_EXPERIMENT in self.m.buildbucket.build.input.experiments
    )

  def get_prod_filter_file_dir(self, build_dir: Path) -> Path:
    """Returns the path to the directory containing prod RTS filter files."""
    return build_dir / 'gen' / 'rts'

  def experimental_filter_file_dir(
    self, build_dir: Path, cipd_ref: str
  ) -> Path:
    """Returns the shadow filter directory for an experimental model ref."""
    return build_dir / 'gen' / 'rts_experiments' / cipd_ref

  def get_filter_file_dirs(self, build_dir: Path) -> list[Path]:
    """Returns prod and generated experimental filter directories to archive."""
    return [self.get_prod_filter_file_dir(build_dir)] + [
      self.experimental_filter_file_dir(build_dir, ref)
      for ref in self._generated_experimental_model_refs
    ]

  def find_filter_files(self, build_dir: Path) -> list[Path]:
    """Finds generated prod and experimental RTS filter files to archive."""
    filter_files: list[Path] = []
    prod_filter_dir = self.get_prod_filter_file_dir(build_dir)
    if self.m.path.exists(prod_filter_dir):
      filter_files.extend(
        self.m.file.glob_paths(
          'find generated RTS filter files',
          prod_filter_dir,
          '*.filter',
        )
      )

    if self._generated_experimental_model_refs:
      with self.m.step.nest(
        'find generated experimental RTS filter files'
      ) as exp_nest:
        for ref in self._generated_experimental_model_refs:
          exp_filter_dir = self.experimental_filter_file_dir(build_dir, ref)
          if not self.m.path.exists(exp_filter_dir):
            continue
          try:
            filter_files.extend(
              self.m.file.glob_paths(
                f'find ({ref})',
                exp_filter_dir,
                '*.filter',
              )
            )
          except self.m.step.StepFailure as e:
            presentation = self.m.step.active_result.presentation
            self.record_experimental_rts_failure(
              e,
              f'Failed to find experimental RTS filter files ({ref})',
              presentation,
            )
            self._experimental_filter_errors[ref] = str(e)
            presentation.properties['rts_experimental_filter_errors'] = dict(
              self._experimental_filter_errors
            )
        exp_nest.status = self.m.step.SUCCESS

    return filter_files

  def _get_isolate_target(self, test: Test) -> str:
    """Returns the isolate target name for a test."""
    return test.isolate_target or test.target_name

  def _is_ios_simulator_suite(self, test: Test, target_name: str) -> bool:
    """Returns whether the test is an iOS simulator variant of target_name."""
    args = getattr(test.spec, 'args', ())
    return (
      test.canonical_name.startswith(f'{target_name} ')
      and '--platform' in args
      and '--version' in args
    )

  def get_filter_file_path(
    self,
    build_dir: Path,
    test: Test,
    inverted: bool = False,
    filter_dir: Path | None = None,
  ) -> Path | None:
    """Returns the path to the RTS filter file for a test.

    When filter_dir is provided, it replaces the default
    get_prod_filter_file_dir(build_dir) path.
    """
    base_dir = filter_dir or self.get_prod_filter_file_dir(build_dir)
    target_name = self._get_isolate_target(test)
    suffix = '_inverted' if inverted else ''
    if self._is_ios_simulator_suite(test, target_name):
      return base_dir / f'{target_name}{suffix}.filter'
    # Derivative suites sharing a target/isolate with a parent suite should not
    # look for or associate filter files unless RTS filtering is enabled.
    if test.canonical_name != target_name and not test.enable_rts_filtering:
      return None
    return base_dir / f'{test.canonical_name}{suffix}.filter'

  def _disable_rts_with_reason(
    self,
    error: Exception,
    step_text_prefix: str,
    presentation: step_data.StepPresentation,
    emit_prod_properties: bool = True,
  ) -> None:
    """Disables RTS, records the error reason, and sets output properties."""
    self._rts_disabled = True
    presentation.status = self.m.step.FAILURE
    presentation.step_text = f'{step_text_prefix}: {error}'
    presentation.logs['exception'] = traceback.format_exc().splitlines()
    if emit_prod_properties:
      presentation.properties['rts_failed'] = True
      presentation.properties['rts_failure_reason'] = str(error)

  def record_experimental_rts_failure(
    self,
    error: Exception,
    step_text_prefix: str,
    presentation: step_data.StepPresentation,
  ) -> None:
    """Marks an experimental step failed without affecting prod RTS."""
    presentation.status = self.m.step.FAILURE
    presentation.step_text = f'{step_text_prefix}: {error}'
    presentation.logs['exception'] = traceback.format_exc().splitlines()

  def _handle_model_generation_error(
    self,
    error: Exception,
    step_text_prefix: str,
    *,
    is_experimental: bool,
    emit_prod_properties: bool,
  ) -> None:
    """Records a model fetch or filter-generation error."""
    presentation = self.m.step.active_result.presentation
    if is_experimental:
      self.record_experimental_rts_failure(
        error, step_text_prefix, presentation
      )
    else:
      self._disable_rts_with_reason(
        error,
        step_text_prefix,
        presentation,
        emit_prod_properties=emit_prod_properties,
      )

  def generate_filter_files(
    self,
    src_dir: Path,
    build_dir: Path,
    affected_files: list[str],
    tests: list[Test] | None = None,
  ) -> None:
    """Generates RTS filter files if RTS is enabled."""
    self._generated_experimental_model_refs = []
    self._experimental_filter_errors = {}
    self._experimental_generation_ran = False
    if not self._should_generate_filters(tests):
      return
    use_prod = self._should_use_prod_filters(tests)
    exp_refs = (
      self.get_experimental_model_refs()
      if self._should_run_experimental_models()
      else []
    )
    if not use_prod and not exp_refs:
      return

    valid_targets = []
    if tests:
      banned_suites = self._get_banned_suites(emit_prod_properties=use_prod)
      if banned_suites is None:
        return
      targets = {
        self._get_isolate_target(t)
        for t in tests
        if t.is_enabled and t.canonical_name not in banned_suites
      }
      valid_targets = sorted(targets - banned_suites)

    if not exp_refs:
      self._generate_model_filter_files(
        src_dir,
        build_dir,
        affected_files,
        valid_targets,
        use_prod=use_prod,
      )
      return

    prod_fut = self.m.futures.spawn(
      self._generate_model_filter_files,
      src_dir,
      build_dir,
      affected_files,
      valid_targets,
      use_prod=use_prod,
      __name='rts-prod',
    )
    results: dict[str, tuple[str | None, str | None]] = {}
    with self.m.step.nest(
      'generate experimental chromium-rts filter files'
    ) as nest:
      exp_futs = [
        self.m.futures.spawn(
          self._generate_model_filter_files,
          src_dir,
          build_dir,
          affected_files,
          valid_targets,
          cipd_ref=cipd_ref,
          is_experimental=True,
          __name=f'rts-exp-{cipd_ref}',
          __meta=cipd_ref,
        )
        for cipd_ref in exp_refs
      ]
      for fut in self.m.futures.iwait(exp_futs):
        results[fut.meta] = fut.result()

      _, prod_error = prod_fut.result()
      if prod_error is not None:
        return

      versions = {
        ref: instance_id for ref in exp_refs if (instance_id := results[ref][0])
      }
      errors = {ref: error for ref in exp_refs if (error := results[ref][1])}
      self._experimental_generation_ran = True
      self._generated_experimental_model_refs = [
        ref for ref in exp_refs if results[ref][1] is None
      ]
      self._experimental_filter_errors.update(errors)
      if versions:
        nest.properties['rts_experimental_model_versions'] = versions
      if self._experimental_filter_errors:
        nest.properties['rts_experimental_filter_errors'] = dict(
          self._experimental_filter_errors
        )

  def _generate_model_filter_files(
    self,
    src_dir: Path,
    build_dir: Path,
    affected_files: list[str],
    valid_targets: list[str],
    *,
    cipd_ref: str = PROD_MODEL_REF,
    is_experimental: bool = False,
    use_prod: bool = True,
  ) -> tuple[str | None, str | None]:
    """Fetches an RTS model and generates its filter files.

    Returns (instance_id, error) where error is None on success.
    """
    if is_experimental:
      package_prefix = RTS_EXPERIMENTAL_MODEL_CIPD_PREFIX
      install_dir = self.m.path.cleanup_dir / 'rts-model-experiments' / cipd_ref
      fetch_step_name = f'install experimental RTS model ({cipd_ref})'
      fetch_err_prefix = (
        f'Failed to install experimental RTS model ({cipd_ref})'
      )
      out_dir = self.experimental_filter_file_dir(build_dir, cipd_ref)
      select_step_name = f'select ({cipd_ref})'
      select_err_prefix = (
        f'Experimental RTS filter generation failed ({cipd_ref})'
      )
      gen_inverse = False
      timeout = EXPERIMENTAL_RTS_SELECT_TIMEOUT_SECS
    else:
      package_prefix = RTS_MODEL_CIPD_PREFIX
      install_dir = self.m.path.cleanup_dir / 'rts-model'
      fetch_step_name = 'install RTS model'
      fetch_err_prefix = (
        'Failed to install RTS model, falling back to all tests'
      )
      out_dir = self.get_prod_filter_file_dir(build_dir)
      select_step_name = 'generate chromium-rts filter files'
      select_err_prefix = (
        'RTS filter generation failed, falling back to all tests'
      )
      gen_inverse = use_prod
      timeout = None

    try:
      instance_id = self._fetch_rts_model_cipd(
        cipd_ref=cipd_ref,
        install_dir=install_dir,
        step_name=fetch_step_name,
        package_prefix=package_prefix,
      )
      if not is_experimental:
        self.m.step.active_result.presentation.properties[
          'rts_model_version'
        ] = instance_id
    except Exception as e:
      self._handle_model_generation_error(
        e,
        fetch_err_prefix,
        is_experimental=is_experimental,
        emit_prod_properties=use_prod,
      )
      return None, str(e)

    try:
      self._run_rts_select(
        src_dir=src_dir,
        model_dir=install_dir,
        out_dir=out_dir,
        affected_files=affected_files,
        valid_targets=valid_targets,
        step_name=select_step_name,
        gen_inverse=gen_inverse,
        timeout=timeout,
      )
      return instance_id, None
    except Exception as e:
      self._handle_model_generation_error(
        e,
        select_err_prefix,
        is_experimental=is_experimental,
        emit_prod_properties=use_prod,
      )
      return instance_id, str(e)

  def _run_rts_select(
    self,
    src_dir: Path,
    model_dir: Path,
    out_dir: Path,
    affected_files: list[str],
    valid_targets: list[str],
    step_name: str,
    gen_inverse: bool = True,
    timeout: int | None = None,
  ) -> None:
    """Runs rts-chromium select to generate filter files into out_dir."""
    exe_name = 'rts-chromium'
    if self.m.platform.is_win:
      exe_name += '.exe'
    exec_path = model_dir / exe_name

    cmd = [
      exec_path,
      'select',
      '-checkout',
      src_dir,
      '-model-dir',
      model_dir,
      '-out',
      out_dir,
      '-changed-files-path',
      self.m.raw_io.input_text('\n'.join(affected_files)),
      '-target-change-recall',
      str(DEFAULT_TARGET_CHANGE_RECALL),
      '-change-ref',
      'HEAD~',
    ]
    if gen_inverse:
      cmd.append('-gen-inverse')
    if valid_targets:
      cmd.extend(
        [
          '-expected-targets-path',
          self.m.raw_io.input_text('\n'.join(valid_targets)),
        ]
      )

    step_result = self.m.step(
      step_name,
      cmd,
      stderr=self.m.raw_io.output_text(add_output_log=True, name='stderr'),
      timeout=timeout,
    )

    if step_result.stderr:
      warnings = [
        line
        for line in step_result.stderr.splitlines()
        if 'unable to generate filter file for' in line
      ]
      if warnings:
        step_result.presentation.step_text = '\n'.join(warnings)

  def _get_banned_suites(
    self, emit_prod_properties: bool = True
  ) -> set[str] | None:
    """Loads and resolves the banned suites for the current builder."""
    if self._banned_suites is not None:
      return self._banned_suites

    try:
      resource_path = self.resource('rts_banned_suites.json')
      banned_suites_dict = self.m.file.read_json(
        'read rts_banned_suites.json',
        resource_path,
        test_data={
          '*': ['blink_python_tests'],
        },
      )
      builder = self.m.buildbucket.builder_name
      banned = set(banned_suites_dict.get('*', []))
      banned.update(banned_suites_dict.get(builder, []))
      self._banned_suites = banned
      return self._banned_suites
    except Exception as e:
      self._disable_rts_with_reason(
        e,
        'Failed to read banned suites, disabling RTS',
        self.m.step.active_result.presentation,
        emit_prod_properties=emit_prod_properties,
      )
      return None

  def _fetch_rts_model_cipd(
    self,
    cipd_ref: str,
    install_dir: Path,
    step_name: str,
    package_prefix: str = RTS_MODEL_CIPD_PREFIX,
  ) -> str:
    """Installs an RTS model CIPD ref and returns its instance ID."""
    platform = self.m.cipd.platform
    package_name = package_prefix + platform
    ensure_file = self.m.cipd.EnsureFile()
    ensure_file.add_package(package_name, cipd_ref)
    model_pins = self.m.cipd.ensure(install_dir, ensure_file, name=step_name)
    instance_id = model_pins[''][0].instance_id
    self.m.step.active_result.presentation.step_text = (
      f'instance_id: {instance_id}'
    )
    return instance_id

  def evaluate_rts(
    self,
    build_dir: Path,
    tests: list[Test],
  ) -> None:
    """RTS safety evaluation logic.

    Evaluates prod and, when enabled, experimental model safety performance
    (test and builder recall) by comparing filter files and RDB results.

    Args:
      build_dir: Path to the root build directory containing generated RTS
        filter files.
      tests: List of Test objects to evaluate against their ResultDB test
        results.
    """
    if not self._should_analyze():
      return
    banned_suites = self._get_banned_suites()
    if banned_suites is None:
      return

    prod_skipped_by_suite = evaluation.evaluate_rts(
      self,
      build_dir,
      tests,
      banned_suites,
      self._overwritten_tests,
    )

    exp_refs: list[str] = []
    if self._should_run_experimental_models():
      exp_refs = (
        list(self._generated_experimental_model_refs)
        if self._experimental_generation_ran
        else self.get_experimental_model_refs()
      )
    if exp_refs:
      evaluation.evaluate_experimental_rts(
        self,
        build_dir,
        tests,
        banned_suites,
        self._overwritten_tests,
        exp_refs,
        prod_skipped_by_suite=prod_skipped_by_suite,
      )

  def start_evaluation(
    self,
    build_dir: Path,
    tests: list[Test],
  ) -> None:
    """Starts RTS safety evaluation in a background future."""
    if not self._should_analyze() or self._evaluation_future is not None:
      return
    self._evaluation_future = self.m.futures.spawn_immediate(
      self.evaluate_rts,
      build_dir,
      tests,
    )

  def wait_for_evaluation(self) -> None:
    """Waits for background RTS safety evaluation to complete."""
    if self._evaluation_future is not None:
      self.m.futures.wait([self._evaluation_future])
      self._evaluation_future = None

  def isolate_filter_files(self, build_dir: Path, tests: list[Test]) -> None:
    """Adds generated RTS filter files to the corresponding isolate files."""
    if not self._should_use_prod_filters(tests):
      return

    with self.m.step.nest(
      'add RTS filter files to isolates'
    ) as nest_presentation:
      try:
        banned_suites = self._get_banned_suites()
        if banned_suites is None:
          nest_presentation.status = self.m.step.FAILURE
          nest_presentation.step_text = 'RTS failed during banned suites lookup'
          return

        filter_files_by_target = {}
        for test in tests:
          target = self._get_isolate_target(test)
          if target in banned_suites or test.canonical_name in banned_suites:
            continue
          filter_file = self.get_filter_file_path(build_dir, test)
          if filter_file and self.m.path.exists(filter_file):
            filter_files_by_target.setdefault(target, set()).add(
              self.m.path.relpath(filter_file, build_dir)
            )
          inverted_filter_file = self.get_filter_file_path(
            build_dir, test, inverted=True
          )
          if inverted_filter_file and self.m.path.exists(inverted_filter_file):
            filter_files_by_target.setdefault(target, set()).add(
              self.m.path.relpath(inverted_filter_file, build_dir)
            )

        missing_isolates = []
        for target, filter_files in sorted(filter_files_by_target.items()):
          isolate_file = build_dir / f'{target}.isolate'
          if self.m.path.exists(isolate_file):
            self.m.isolate.add_files_to_isolate_file(
              isolate_file, sorted(filter_files)
            )
          else:
            missing_isolates.append(target)

        if missing_isolates:
          step_result = self.m.step.empty('missing isolate files')
          step_result.presentation.step_text = (
            'The following targets had RTS filter files generated but were '
            'missing .isolate files: %s' % ', '.join(missing_isolates)
          )
      except Exception as e:
        self._disable_rts_with_reason(
          e,
          'Adding RTS filter files to isolates failed, '
          'falling back to all tests',
          presentation=nest_presentation,
        )

  def get_command_line_variants(
    self,
    build_dir: Path,
    command_lines: dict[str, list[str]],
    tests: list[Test],
  ) -> dict[str, dict[str, list[str]]]:
    """Constructs command line variants for the given targets."""
    if not self._should_use_prod_filters(tests):
      return {}

    banned_suites = self._get_banned_suites()
    if banned_suites is None:
      return {}

    variants = {}
    rts_command_lines = self._get_rts_command_lines(
      build_dir, command_lines, tests, banned_suites
    )
    if rts_command_lines:
      variants[RTS_VARIANT] = rts_command_lines

    rts_complement_command_lines = self._get_rts_command_lines(
      build_dir, command_lines, tests, banned_suites, inverted=True
    )
    if rts_complement_command_lines:
      variants[RTS_COMPLEMENT_VARIANT] = rts_complement_command_lines

    return variants

  def _get_rts_command_lines(
    self,
    build_dir: Path,
    command_lines: dict[str, list[str]],
    tests: list[Test],
    banned_suites: set[str],
    inverted: bool = False,
  ) -> dict[str, list[str]]:
    """Constructs RTS-modified command lines for the given targets."""
    rts_command_lines = {}
    for test in tests:
      target = self._get_isolate_target(test)
      if target in banned_suites or test.canonical_name in banned_suites:
        continue
      cmd = command_lines.get(target)
      if not cmd:
        continue
      filter_file = self.get_filter_file_path(
        build_dir, test, inverted=inverted
      )
      if filter_file and self.m.path.exists(filter_file):
        rts_cmd = list(cmd)
        rel_path = self.m.path.relpath(filter_file, build_dir)
        rts_cmd.append(f'--test-launcher-filter-file={rel_path}')
        rts_command_lines[target] = rts_cmd

    return rts_command_lines

  def is_overwritten(self, test: Test) -> bool:
    """Returns whether the test's command line was overwritten by RTS."""
    return test.name in self._overwritten_tests

  def set_swarming_test_execution_info(
    self,
    test: Test,
    command_line_variants: dict[str, dict[str, list[str]]] | None,
    variant: str | None = None,
  ) -> None:
    """Sets RTS command line on the given test if available."""
    if variant is None:
      # chromium_tests just reset raw_cmd to the base command, so it's not RTS.
      self._overwritten_tests.discard(test.name)
      return
    assert variant in (RTS_VARIANT, RTS_COMPLEMENT_VARIANT), variant
    if not test.enable_rts_filtering or self._rts_disabled:
      return
    if not command_line_variants or variant not in command_line_variants:
      in_experiment = (
        TEST_RTS_MODEL_EXPERIMENT in self.m.buildbucket.build.input.experiments
      )
      if in_experiment:
        self._rts_disabled = True
      return

    target = self._get_isolate_target(test)
    rts_command_line = command_line_variants[variant].get(target, [])
    if rts_command_line:
      test.raw_cmd = rts_command_line
      if not self._overwritten_tests and variant == RTS_VARIANT:
        self.m.buildbucket.add_tags_to_current_build(
          self.m.buildbucket.tags(rts_was_used='true')
        )
      self._overwritten_tests.add(test.name)
      if variant == RTS_COMPLEMENT_VARIANT:
        self._complement_tests.add(test.name)

  def is_rts_used(self, test: Test) -> bool:
    """Returns whether the test's command was overwritten by RTS."""
    return not self._rts_disabled and self.is_overwritten(test)

  def append_test_step_text(
    self,
    test: Test,
    messages: list[str],
  ) -> None:
    """Appends RTS info message if the test's command was overwritten by RTS."""
    if self.is_rts_used(test):
      action = 'skipped' if test.name in self._complement_tests else 'selected'
      messages.append(
        f'Ran tests {action} by Regression Test Selection (RTS).\n'
      )
