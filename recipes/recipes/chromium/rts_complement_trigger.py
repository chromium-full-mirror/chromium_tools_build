# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Runs chromium/rts_complement_runner builds for the previous day's CQ builds.

Runs once per night as a single long-running build. Finds the CQ builds from
the previous 24h MTV window ending at `CQ_END_HOUR` (17:00 PT) where RTS
skipped tests, skips CQ builds already covered by a completed (SUCCESS or
FAILURE) runner build, and queues the newest build per patchset, submitted
patchsets first (queried in Gerrit) and builders interleaved round-robin. Then
it runs up to `MAX_CONCURRENT_BUILDS` runner builds at a time, capped per OS
pool by `MAX_CONCURRENT_PER_OS` (falling back to `DEFAULT_MAX_CONCURRENT_PER_OS`
for unlisted pools), retrying once on an `INFRA_FAILURE` that didn't time out,
until the queue is empty or it's `deadline_hour` MTV.

Each runner gets its CQ orchestrator build ID (`cq_build_id`) and the CQ
build's `$bootstrap/properties` so the polymorphic runner can bootstrap the
target CQ builder's config and resolve its compilator build.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime
import hashlib
import itertools
import json
from typing import Any

from google.protobuf import json_format, timestamp_pb2

from recipe_engine import post_process
from recipe_engine.engine_types import ResourceCost
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb
from PB.go.chromium.org.luci.buildbucket.proto import (
  builds_service as builds_service_pb,
)
from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb
from PB.recipe_engine import result as result_pb
from PB.recipes.build.chromium.rts_complement_trigger import InputProperties
from RECIPE_MODULES.build import chromium_orchestrator
from RECIPE_MODULES.depot_tools import gerrit
from RECIPE_MODULES.recipe_engine import (
  buildbucket,
  futures,
  led,
  properties,
  raw_io,
  step,
  time,
)

PROPERTIES = InputProperties


# TODO: crbug.com/592657293 - Use zoneinfo once recipe_engine allowlists it and
# bundles tzdata.
class _USPacific(datetime.tzinfo):
  """America/Los_Angeles since 2007, as recipes can't use zoneinfo."""

  @staticmethod
  def _dst_range(year: int) -> tuple[datetime.datetime, datetime.datetime]:
    """Returns the PST start and end of DST, 02:00 PST to 02:00 PDT."""
    # The 2nd Sunday of March and the 1st Sunday of November.
    march = datetime.datetime(year, 3, 8, 2)
    november = datetime.datetime(year, 11, 1, 1)
    return (
      march + datetime.timedelta(days=6 - march.weekday()),
      november + datetime.timedelta(days=6 - november.weekday()),
    )

  def utcoffset(self, dt: datetime.datetime) -> datetime.timedelta:
    start, end = self._dst_range(dt.year)
    # Like zoneinfo, fold 0 is PDT for a repeated time and PST for a skipped
    # one.
    pst = dt.replace(tzinfo=None) - datetime.timedelta(hours=1 - dt.fold)
    return datetime.timedelta(hours=-7 if start <= pst < end else -8)

  def fromutc(self, dt: datetime.datetime) -> datetime.datetime:
    pst = dt - datetime.timedelta(hours=8)
    start, end = self._dst_range(pst.year)
    naive_pst = pst.replace(tzinfo=None)
    if start <= naive_pst < end:
      return pst + datetime.timedelta(hours=1)
    # The hour after DST ends repeats the last hour of PDT.
    return pst.replace(
      fold=int(end <= naive_pst < end + datetime.timedelta(hours=1))
    )


# Runners fail (FAILURE) on false acceptances, so both SUCCESS and FAILURE mean
# the complement tests ran.
COMPLETED_RUNNER_STATUSES = (common_pb.SUCCESS, common_pb.FAILURE)
CQ_BUCKET = 'try'
# MTV hour (America/Los_Angeles) when the overnight window opens (02:05 UTC is
# 18:05 PST / 19:05 PDT) and when the 24h CQ sweep ends (1h earlier so
# in-flight CQ builds finish before the sweep).
WINDOW_START_HOUR = 18
CQ_END_HOUR = WINDOW_START_HOUR - 1
# MTV hour (America/Los_Angeles) after which no runners are launched, so
# in-flight runners drain before the 06:00 PT ramp.
DEADLINE_HOUR = 5
GERRIT_BATCH_SIZE = 100
LOOKBACK_HOURS = 24
# Stops reading a builder after this many consecutive ineligible CQ builds.
MAX_BUILDER_SKIPS = 10
# Staged ramp on linux, win, and android (post-crbug.com/594389600); hold
# mac at 4 until VirtualMac2,1 saturation is resolved.
MAX_CONCURRENT_BUILDS = 64
MAX_CONCURRENT_PER_OS = {
  'linux': 20,
  'win': 10,
  'mac': 4,
  'android': 30,
}
# Fallback per-OS concurrency cap for unlisted OS pools.
DEFAULT_MAX_CONCURRENT_PER_OS = 2
# Caps the launched_runners output property preview to keep Milo/RPC payloads
# small (crbug.com/594899286; full list spills to launched_runners.json).
MAX_LAUNCHED_RUNNERS_PROPERTY = 20
# Stops launching runners after this many Buildbucket get errors (two waves so
# one brief outage doesn't stop the night).
MAX_READ_ERRORS = 2 * MAX_CONCURRENT_BUILDS
MAX_RETRIES = 1
# Keeps the summary below recipe_engine's 4000 byte limit.
MAX_SUMMARY_ITEMS = 20
MTV_TZ = _USPacific()
# Mirrors LUCI CV's EquivalentPatchsetRange (cv/internal/gerrit/equi.go).
NO_CODE_CHANGE_KINDS = frozenset(
  {
    'NO_CHANGE',
    'NO_CODE_CHANGE',
    'MERGE_FIRST_PARENT_UPDATE',
    'TRIVIAL_REBASE',
    'TRIVIAL_REBASE_WITH_MESSAGE_UPDATE',
  }
)
# Target platforms whose Swarming tests run on another host OS's bot pool.
PLATFORM_OS_POOL = {
  'chromeos': 'linux',
  'fuchsia': 'linux',
  'ios': 'mac',
}
RTS_COMPLEMENT_VARIANT = 'rts_complement'
# Caps a day's Buildbucket search; hitting it fails the build so we raise it.
SEARCH_LIMIT = 50000
RUNNER_BUILDER = 'rts-complement-runner'
RUNNER_RECIPE = 'chromium/rts_complement_runner'
# Added to the template builder's priority under led, higher means less
# important.
LED_PRIORITY_ADJUSTMENT = 20


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  chromium_orchestrator: chromium_orchestrator.API
  futures: futures.API
  gerrit: gerrit.API
  led: led.API
  raw_io: raw_io.API
  step: step.API
  time: time.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  chromium_orchestrator: chromium_orchestrator.TEST_API
  gerrit: gerrit.TEST_API
  properties: properties.TEST_API
  raw_io: raw_io.TEST_API
  time: time.TEST_API


def _cq_time_range(
  api: DEPS, lookback_hours: int, deadline_hour: int
) -> tuple[common_pb.TimeRange, int]:
  """Returns the CQ search range and overnight deadline timestamp.

  For the overnight window (`WINDOW_START_HOUR` MTV through next day's
  `deadline_hour` MTV), `end_time` is that night's `CQ_END_HOUR` MTV (today's
  if running at or after `WINDOW_START_HOUR`, yesterday's if running before
  `WINDOW_START_HOUR`) and `start_time` is `lookback_hours` earlier using
  wall-clock arithmetic (23h or 25h across a DST change, with no gap or
  overlap). When `deadline_hour >= WINDOW_START_HOUR` (e.g. a daytime led
  test), the deadline is today's `deadline_hour` MTV. Fails if `deadline_hour`
  is out of range or the deadline already passed.
  """
  if not 1 <= deadline_hour <= 23:
    raise api.step.StepFailure('deadline_hour must be in 1..23')
  now = api.time.utcnow().replace(tzinfo=datetime.timezone.utc)
  now_mtv = now.astimezone(MTV_TZ)
  midnight = now_mtv.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
  in_evening = now_mtv.hour >= WINDOW_START_HOUR
  if deadline_hour < WINDOW_START_HOUR and in_evening:
    deadline_day = midnight + datetime.timedelta(days=1)
  else:
    deadline_day = midnight
  deadline = int(deadline_day.replace(hour=deadline_hour, fold=0).timestamp())
  if now.timestamp() >= deadline:
    raise api.step.StepFailure(
      'deadline_hour already passed, no runners launched'
    )
  end_day = midnight if in_evening else midnight - datetime.timedelta(days=1)
  end = end_day.replace(hour=CQ_END_HOUR, fold=0)
  # Wall-clock arithmetic, so 24 hours is 23 or 25 hours across a DST change,
  # with no gap or overlap between consecutive nights.
  start = end - datetime.timedelta(hours=lookback_hours)
  return (
    common_pb.TimeRange(
      start_time=timestamp_pb2.Timestamp(seconds=int(start.timestamp())),
      end_time=timestamp_pb2.Timestamp(seconds=int(end.timestamp())),
    ),
    deadline,
  )


def _find_cq_builds(
  api: DEPS,
  builders: Sequence[str],
  lookback_hours: int,
  cq_time_range: common_pb.TimeRange,
  search_limit: int,
) -> list[build_pb.Build]:
  """Finds the SUCCESS CQ builds where RTS skipped tests, newest first.

  Searches every builder of `CQ_BUCKET` unless `builders` is set. Only reads
  what's needed to dedupe and prioritize the builds, the properties are read
  in `_read_cq_build()` for the builds that get a runner.
  """
  tags = api.buildbucket.tags(
    user_agent='cq', cq_experimental='false', rts_was_used='true'
  )
  project = api.buildbucket.build.builder.project
  # Empty builders is the default: search every builder in CQ_BUCKET.
  builder_ids = [
    dict(project=project, bucket=CQ_BUCKET, builder=b) for b in builders
  ] or [dict(project=project, bucket=CQ_BUCKET)]
  return api.buildbucket.search_with_multiple_predicates(
    [
      builds_service_pb.BuildPredicate(
        builder=builder_id,
        status=common_pb.SUCCESS,
        tags=tags,
        create_time=cq_time_range,
      )
      for builder_id in builder_ids
    ],
    limit=search_limit,
    step_name=f'find CQ builds from last {lookback_hours} hours',
    report_build=False,
    fields={'id', 'builder', 'input.gerrit_changes'},
  )


def _find_covered_cq_build_ids(
  api: DEPS,
  cq_time_range: common_pb.TimeRange,
  search_limit: int,
) -> set[int]:
  """Returns CQ build IDs already covered by a completed runner build."""
  # Runners are triggered after the CQ window ends, so only bound start_time.
  create_time = common_pb.TimeRange(start_time=cq_time_range.start_time)
  builder = dict(
    project=api.buildbucket.build.builder.project,
    bucket=api.buildbucket.build.builder.bucket,
    builder=RUNNER_BUILDER,
  )
  runner_builds = api.buildbucket.search_with_multiple_predicates(
    [
      builds_service_pb.BuildPredicate(
        builder=builder, status=status, create_time=create_time
      )
      for status in COMPLETED_RUNNER_STATUSES
    ],
    limit=search_limit,
    step_name='find covered CQ builds',
    report_build=False,
    fields={'id', 'tags'},
  )
  covered_ids: set[int] = set()
  for build in runner_builds:
    for tag in build.tags:
      if tag.key == 'rts_complement_cq_build_id' and tag.value.isdigit():
        covered_ids.add(int(tag.value))
  return covered_ids


def _read_cq_build(api: DEPS, build_id: int) -> build_pb.Build | None:
  """Reads a CQ build, or returns None if a runner can't use it."""
  build = api.buildbucket.get(
    build_id,
    step_name='read CQ build',
    url_title_fn=lambda _: None,
    fields={
      'id',
      'input.gerrit_changes',
      'input.properties',
      'output.properties',
    },
  )
  output_properties = json_format.MessageToDict(build.output.properties)
  evaluation_status = output_properties.get('rts_evaluation_status')
  digests = (
    output_properties.get('swarming_command_lines_variant_digests') or {}
  )
  if RTS_COMPLEMENT_VARIANT not in digests:
    reason = f'missing {RTS_COMPLEMENT_VARIANT}'
  # The runner needs the RTS evaluation results of the CQ build.
  elif evaluation_status != 'SUCCESS':
    reason = f'rts_evaluation_status: {evaluation_status}'
  else:
    return build
  presentation = api.step.active_result.presentation
  presentation.status = api.step.FAILURE
  presentation.step_text = f'skipped CQ build {build_id}, {reason}'
  return None


def _find_submitted_build_ids(
  api: DEPS,
  builds: Sequence[build_pb.Build],
) -> set[int]:
  """Returns IDs of CQ builds whose tested patchset was submitted in Gerrit.

  A build's patchset is considered submitted if its CL has status MERGED in
  Gerrit and every revision after `build.patchset` is in
  `NO_CODE_CHANGE_KINDS` (accounting for Gerrit's submit revision when CV
  reuses a green build from the prior patchset).
  """
  changes_by_host: dict[str, list[int]] = {}
  for b in builds:
    cl = b.input.gerrit_changes[0]
    changes_by_host.setdefault(cl.host, []).append(cl.change)

  merged_revisions: dict[tuple[str, int], Mapping[str, Any]] = {}
  for host, changes in changes_by_host.items():
    unique = list(dict.fromkeys(changes))
    # Batch queries to stay well below Gerrit's query-term and result limits.
    for i in range(0, len(unique), GERRIT_BATCH_SIZE):
      batch = unique[i : i + GERRIT_BATCH_SIZE]
      for info in api.gerrit.get_changes(
        f'https://{host}',
        query_params=[('change', ' OR change:'.join(str(c) for c in batch))],
        o_params=['ALL_REVISIONS'],
        limit=len(batch),
        name='find submitted CLs',
      ):
        if info.get('status') == 'MERGED':
          merged_revisions[(host, int(info['_number']))] = (
            info.get('revisions') or {}
          )

  submitted_ids: set[int] = set()
  for build in builds:
    cl = build.input.gerrit_changes[0]
    revisions = merged_revisions.get((cl.host, cl.change))
    if not revisions:
      continue
    has_later_code_change = any(
      int(rev['_number']) > cl.patchset
      and rev.get('kind') not in NO_CODE_CHANGE_KINDS
      for rev in revisions.values()
    )
    if not has_later_code_change:
      submitted_ids.add(build.id)
  return submitted_ids


def _select_cq_builds(
  api: DEPS,
  builds: Sequence[build_pb.Build],
  covered_ids: set[int],
) -> tuple[list[build_pb.Build], set[int]]:
  """Returns the uncovered CQ builds in launch order.

  Keeps the newest build per `(host, change, patchset)` on each builder,
  filters out `covered_ids`, and queries Gerrit to put builds whose patchset
  was submitted (`submitted_ids`) first. Each builder's builds are ordered by
  build ID hash so the runners sample the whole day, and builders are
  interleaved round-robin.
  """
  unique: dict[str, dict[tuple[str, int, int], build_pb.Build]] = {}
  for b in builds:
    if len(b.input.gerrit_changes) == 1:
      cl = b.input.gerrit_changes[0]
      unique.setdefault(b.builder.builder, {}).setdefault(
        (cl.host, cl.change, cl.patchset), b
      )
  builder_queues = [
    [b for b in unique[builder].values() if b.id not in covered_ids]
    for builder in sorted(unique)
  ]
  uncovered_builds = [b for queue in builder_queues for b in queue]

  submitted_ids = _find_submitted_build_ids(api, uncovered_builds)
  for queue in builder_queues:
    queue.sort(
      key=lambda b: (
        b.id not in submitted_ids,
        hashlib.sha256(str(b.id).encode()).digest(),
      )
    )

  round_robin = [
    b
    for row in itertools.zip_longest(*builder_queues)
    for b in row
    if b is not None
  ]
  selected = sorted(
    round_robin,
    key=lambda b: b.id not in submitted_ids,
  )

  api.step.empty(
    'select CQ builds',
    step_text=(
      f'{len(builds)} found on {len(unique)} builders '
      f'({", ".join(sorted(unique))}), '
      f'{len(selected)} uncovered patchsets ({len(submitted_ids)} submitted)'
    ),
  )
  return selected, submitted_ids


def _runner_properties(cq_build: build_pb.Build) -> dict[str, Any]:
  """Returns the input properties dict for a runner build."""
  cq_props = json_format.MessageToDict(cq_build.input.properties)
  props: dict[str, Any] = {'cq_build_id': str(cq_build.id)}
  if '$bootstrap/properties' in cq_props:
    props['$bootstrap/properties'] = cq_props['$bootstrap/properties']
  return props


def _has_invalid_suites(result: build_pb.Build) -> bool:
  """Returns whether a runner failed because suites had no valid results."""
  return bool(
    json_format.MessageToDict(result.output.properties).get('invalid_suites')
  )


def _run_runner(
  api: DEPS,
  cq_build: build_pb.Build,
  submitted: bool,
  deadline: int,
) -> int | None:
  """Triggers and collects one runner build, returns its ID if it completed.

  Retries an `INFRA_FAILURE` runner before `deadline`, unless it timed out
  (`status_details.timeout`) or reported invalid suites (whose shards were
  already retried by the runner). Doesn't retry when a step fails (e.g. the
  collect timed out), since the runner may still run.
  """
  for attempt in range(1, 2 + MAX_RETRIES):
    failure_label = f'CQ build {cq_build.id}'
    try:
      if api.led.launched_by_led:
        led_result = api.chromium_orchestrator.trigger_led_recipe_bundled_build(
          priority=LED_PRIORITY_ADJUSTMENT,
          builder=RUNNER_BUILDER,
          properties={
            **_runner_properties(cq_build),
            'recipe': RUNNER_RECIPE,
          },
          gerrit_change=cq_build.input.gerrit_changes[0],
        )
        build_id = led_result.launch_result.build_id
      else:
        req = api.buildbucket.schedule_request(
          builder=RUNNER_BUILDER,
          properties=_runner_properties(cq_build),
          gerrit_changes=[cq_build.input.gerrit_changes[0]],
          tags=api.buildbucket.tags(
            **{
              'hide-in-gerrit': 'pointless',
              'skip-retry-in-gerrit': 'pointless',
              'rts_complement_cq_build_id': str(cq_build.id),
              'rts_complement_submitted': str(submitted).lower(),
            }
          ),
          inherit_buildsets=False,
          can_outlive_parent=False,
          fields={'id'},
        )
        build_id = api.buildbucket.schedule(
          [req],
          step_name=f'trigger (attempt {attempt})',
          include_sub_invs=False,
          url_title_fn=lambda _: None,
        )[0].id
      failure_label = f'runner {build_id}'

      # Use raw `bb collect` instead of `api.buildbucket.collect_build()` to
      # avoid its 3-step nest/wait/get overhead under BuildStepsMaxBytes.
      collect_res = api.step(
        f'collect (attempt {attempt})',
        [
          'bb',
          'collect',
          '-host',
          api.buildbucket.host,
          '-interval',
          '60s',
          '-json',
          '-fields',
          'id,output.properties,status,status_details',
          str(build_id),
        ],
        infra_step=True,
        stdout=api.raw_io.output_text(),
        # The runner's builder config enforces its timeouts; bound the step to
        # our build's execution_timeout.
        timeout=api.buildbucket.build.execution_timeout.seconds or None,
        cost=ResourceCost.zero(),
        step_test_data=lambda bid=build_id: (
          api.raw_io.test_api.stream_output_text(
            json.dumps({'id': str(bid), 'status': 'SUCCESS'})
          )
        ),
      )
    except api.step.StepFailure as e:
      if e.was_cancelled:
        raise
      presentation = api.step.active_result.presentation
      presentation.status = api.step.EXCEPTION
      presentation.step_text = '<br>'.join(
        filter(None, (failure_label, presentation.step_text))
      )
      return None
    raw_stdout = collect_res.stdout or ''
    try:
      parsed = json.loads(raw_stdout)
      if not isinstance(parsed, dict):
        raise ValueError('expected JSON object')
      result = json_format.ParseDict(
        parsed, build_pb.Build(), ignore_unknown_fields=True
      )
    except (ValueError, json_format.ParseError):
      collect_res.presentation.status = api.step.EXCEPTION
      collect_res.presentation.step_text = (
        f'unexpected bb collect output for runner {build_id}'
      )
      collect_res.presentation.logs['stdout'] = raw_stdout
      return None
    if (
      result.status != common_pb.INFRA_FAILURE
      # Expired with no bots or timed out, a retry would just do it again.
      or result.status_details.HasField('timeout')
      # The runner already retried invalid shards, so retrying the whole build
      # wastes capacity.
      or _has_invalid_suites(result)
      or api.time.time() >= deadline
    ):
      # FAILURE means the runner found false acceptances.
      return result.id if result.status in COMPLETED_RUNNER_STATUSES else None
  return None


def _summary_list(items: Sequence[int | str]) -> str:
  """Returns the number of `items` and the first `MAX_SUMMARY_ITEMS`."""
  more = ', ...' if len(items) > MAX_SUMMARY_ITEMS else ''
  return (
    f'{len(items)} ({", ".join(map(str, items[:MAX_SUMMARY_ITEMS]))}{more})'
  )


def _builder_platforms(
  api: DEPS, builds: Sequence[build_pb.Build]
) -> dict[str, str]:
  """Returns the OS bot pool (e.g. 'win', 'mac') of each builder of `builds`.

  Reads the `target_platform` output property of one build per builder,
  mapped through `PLATFORM_OS_POOL`, and falls back to the builder name.
  """
  sample_ids: dict[str, int] = {}
  for b in builds:
    sample_ids.setdefault(b.builder.builder, b.id)
  if not sample_ids:
    return {}
  # One batch request, well under Buildbucket's 200 requests cap for the swept
  # try builders.
  samples = api.buildbucket.get_multi(
    list(sample_ids.values()),
    step_name='read builder platforms',
    fields={'id', 'output.properties'},
  )
  platforms: dict[str, str] = {}
  for builder, build_id in sample_ids.items():
    platform = json_format.MessageToDict(
      samples[build_id].output.properties
    ).get('target_platform')
    platforms[builder] = (
      PLATFORM_OS_POOL.get(platform, platform)
      if isinstance(platform, str) and platform
      else builder
    )
  return platforms


@dataclass(frozen=True)
class _RunResults:
  # Runner build ID of each tried CQ build ID, None if it didn't complete.
  runner_ids: dict[int, int | None]
  read_errors: list[int]
  skipped: list[int]
  disabled_builders: set[str]


def _run_runners(
  api: DEPS,
  builds: Sequence[build_pb.Build],
  submitted_ids: set[int],
  deadline: int,
) -> _RunResults:
  """Runs the runners for `builds` in order until `deadline`.

  Runs up to `MAX_CONCURRENT_BUILDS` at a time, capped per OS bot pool by
  `MAX_CONCURRENT_PER_OS` (falling back to `DEFAULT_MAX_CONCURRENT_PER_OS` for
  unlisted pools). Stops after `MAX_READ_ERRORS` Buildbucket get errors, and
  stops a builder after `MAX_BUILDER_SKIPS` consecutive ineligible CQ builds.
  """
  queued = list(builds)
  platforms = _builder_platforms(api, queued)
  active_os: dict[str, int] = {}
  builder_skips: dict[str, int] = {}
  disabled_builders: set[str] = set()
  results: dict[int, int | None] = {}
  read_errors: list[int] = []
  skipped: list[int] = []

  def _worker() -> None:
    while len(read_errors) < MAX_READ_ERRORS and api.time.time() < deadline:
      cq_build = next(
        (
          queued.pop(i)
          for i, b in enumerate(queued)
          if active_os.get(platforms[b.builder.builder], 0)
          < MAX_CONCURRENT_PER_OS.get(
            platforms[b.builder.builder], DEFAULT_MAX_CONCURRENT_PER_OS
          )
        ),
        None,
      )
      if cq_build is None:
        return
      builder = cq_build.builder.builder
      os_pool = platforms[builder]
      active_os[os_pool] = active_os.get(os_pool, 0) + 1
      try:
        try:
          full_build = _read_cq_build(api, cq_build.id)
        except api.step.StepFailure as e:
          if e.was_cancelled:
            raise
          presentation = api.step.active_result.presentation
          presentation.status = api.step.EXCEPTION
          presentation.step_text = '<br>'.join(
            filter(None, (f'CQ build {cq_build.id}', presentation.step_text))
          )
          read_errors.append(cq_build.id)
          continue
        if full_build is None:
          skipped.append(cq_build.id)
          builder_skips[builder] = builder_skips.get(builder, 0) + 1
          if builder_skips[builder] == MAX_BUILDER_SKIPS:
            disabled_builders.add(builder)
            queued[:] = [b for b in queued if b.builder.builder != builder]
          continue
        builder_skips.pop(builder, None)
        # Spawn so the recipe test simulator yields to the other workers
        # while this runner is in flight.
        results[cq_build.id] = api.futures.spawn(
          _run_runner, api, full_build, cq_build.id in submitted_ids, deadline
        ).result()
      finally:
        active_os[os_pool] -= 1

  workers = [
    api.futures.spawn(_worker)
    for _ in range(min(len(queued), MAX_CONCURRENT_BUILDS))
  ]
  for w in workers:
    w.result()
  return _RunResults(
    runner_ids=results,
    read_errors=read_errors,
    skipped=skipped,
    disabled_builders=disabled_builders,
  )


def RunSteps(api: DEPS, props: InputProperties) -> result_pb.RawResult:
  if api.led.launched_by_led and not api.led.led_build:
    return result_pb.RawResult(
      status=common_pb.INFRA_FAILURE,
      summary_markdown=(
        'using led swarming tasks is not supported for this recipe,'
        ' please pass the -real-build flag to led get-* and led launch'
      ),
    )

  lookback_hours = props.lookback_hours or LOOKBACK_HOURS
  search_limit = props.search_limit or SEARCH_LIMIT

  cq_time_range, deadline = _cq_time_range(
    api, lookback_hours, props.deadline_hour or DEADLINE_HOUR
  )
  builds = _find_cq_builds(
    api, props.builders, lookback_hours, cq_time_range, search_limit
  )
  truncated = len(builds) == search_limit
  truncated_text = f'search_limit reached, only the newest {search_limit}'
  if truncated:
    presentation = api.step.active_result.presentation
    presentation.status = api.step.FAILURE
    presentation.step_text = truncated_text
  covered_ids = _find_covered_cq_build_ids(api, cq_time_range, search_limit)
  cq_builds, submitted_ids = _select_cq_builds(api, builds, covered_ids)

  run = _run_runners(
    api, cq_builds[: props.build_limit or None], submitted_ids, deadline
  )

  launched = [
    {
      'cq_build_id': str(b.id),
      'cq_builder': b.builder.builder,
      'submitted': b.id in submitted_ids,
      'runner_build_id': str(run.runner_ids[b.id]),
    }
    for b in cq_builds
    if run.runner_ids.get(b.id) is not None
  ]
  failed_runs = [
    i for i, runner_id in run.runner_ids.items() if runner_id is None
  ]
  no_runners = bool(cq_builds) and not run.runner_ids

  bounded_launched = launched[:MAX_LAUNCHED_RUNNERS_PROPERTY]
  record = api.step.empty('record launched runners')
  record.presentation.properties['launched_runner_count'] = len(launched)
  record.presentation.properties['launched_runners'] = bounded_launched
  if len(bounded_launched) < len(launched):
    record.presentation.properties['launched_runners_truncated'] = True
    record.presentation.step_text = (
      f'{len(launched)} runners launched '
      f'(output property truncated to {len(bounded_launched)}; '
      'full list in launched_runners.json)'
    )
    record.presentation.logs['launched_runners.json'] = json.dumps(
      launched, indent=2
    )

  summary = [
    f'CQ builds queued: {len(cq_builds)} (last {lookback_hours}h)',
    f'Runners launched: {len(launched)}',
  ]
  if truncated:
    summary.append(truncated_text)
  if failed_runs:
    summary.append(
      f'Failed runners for CQ builds: {_summary_list(failed_runs)}'
    )
  if run.read_errors:
    summary.append(f'Failed CQ build reads: {_summary_list(run.read_errors)}')
  if run.skipped:
    summary.append(f'Skipped CQ builds: {_summary_list(run.skipped)}')
  if run.disabled_builders:
    summary.append(
      f'Builders stopped after {MAX_BUILDER_SKIPS} consecutive skips: '
      f'{_summary_list(sorted(run.disabled_builders))}'
    )
  if not_run := (
    len(cq_builds)
    - len(run.runner_ids)
    - len(run.skipped)
    - len(run.read_errors)
  ):
    summary.append(f'Not run: {not_run}')
  return result_pb.RawResult(
    status=(
      common_pb.FAILURE
      if failed_runs or run.read_errors or truncated or no_runners
      else common_pb.SUCCESS
    ),
    summary_markdown='\n\n'.join(summary),
  )


def GenTests(api: TEST_DEPS):
  find_step = 'find CQ builds from last 24 hours'

  def cq_build(
    build_id,
    builder='win-rel',
    has_complement=True,
    digests_null=False,
    evaluation_status='SUCCESS',
    changes=1,
    change=None,
    patchset=1,
    bootstrap=True,
    target_platform=None,
  ):
    base_change = change if change is not None else 1000 + build_id
    build = build_pb.Build(
      id=build_id,
      builder=dict(project='chromium', bucket='try', builder=builder),
      input=dict(
        gerrit_changes=[
          dict(
            host='chromium-review.googlesource.com',
            project='chromium/src',
            change=base_change + i,
            patchset=patchset,
          )
          for i in range(changes)
        ]
      ),
    )
    if bootstrap:
      build.input.properties.update(
        {
          '$bootstrap/properties': {
            'properties_file': (
              f'infra/config/generated/builders/try/{builder}/properties.json'
            ),
          }
        }
      )
    build.output.properties.update({'rts_evaluation_status': evaluation_status})
    if target_platform:
      build.output.properties.update({'target_platform': target_platform})
    if digests_null:
      build.output.properties.update(
        {'swarming_command_lines_variant_digests': None}
      )
    elif has_complement:
      build.output.properties.update(
        {
          'swarming_command_lines_variant_digests': {
            RTS_COMPLEMENT_VARIANT: 'deadbeef/42',
          }
        }
      )
    return build

  def covered_runner(runner_id, cq_build_id):
    return build_pb.Build(
      id=runner_id,
      tags=[
        common_pb.StringPair(
          key='rts_complement_cq_build_id', value=str(cq_build_id)
        )
      ],
    )

  def search(builds):
    return api.buildbucket.simulated_multi_predicates_search_results(
      builds, step_name=find_step
    )

  def step_n(name, index):
    return name if index == 1 else f'{name} ({index})'

  def read(*builds, start=1):
    return sum(
      (
        api.buildbucket.simulated_get(b, step_name=step_n('read CQ build', i))
        for i, b in enumerate(builds, start)
      ),
      api.empty_test_data(),
    )

  unavailable_error = builds_service_pb.BatchResponse(
    responses=[dict(error=dict(code=14, message='unavailable'))]
  )

  def read_error(count=1, *, start=1):
    return sum(
      (
        # Any batch response simulator works, the get is a batch request.
        api.buildbucket.simulated_batch_search_output(
          unavailable_error,
          step_name=step_n('read CQ build', i),
        )
        for i in range(start, start + count)
      ),
      api.empty_test_data(),
    )

  def collect_output(step_name, build, **kwargs):
    return api.step_data(
      step_name,
      api.raw_io.stream_output_text(json_format.MessageToJson(build)),
      **kwargs,
    )

  def covered(builds):
    return api.buildbucket.simulated_multi_predicates_search_results(
      builds, step_name='find covered CQ builds'
    )

  def search_predicates(steps, step_name):
    cmd = steps[step_name].cmd
    return [
      json.loads(cmd[i + 1]) for i, arg in enumerate(cmd) if arg == '-predicate'
    ]

  def check_predicate_builders(check, steps, builders):
    check(
      [
        p['builder'].get('builder', '')
        for p in search_predicates(steps, find_step)
      ]
      == builders
    )

  def check_covered_statuses(check, steps, statuses):
    check(
      [p['status'] for p in search_predicates(steps, 'find covered CQ builds')]
      == statuses
    )

  def check_platform_reads(check, steps, build_ids):
    requests = json.loads(steps['read builder platforms'].logs['request'])
    check(
      [r['getBuild']['id'] for r in requests['requests']]
      == [str(i) for i in build_ids]
    )

  def check_create_time(check, steps, start_time, end_time):
    check(
      [p['createTime'] for p in search_predicates(steps, find_step)]
      == [{'startTime': start_time, 'endTime': end_time}]
    )

  def check_launch_order(check, steps, builders):
    record_step = steps['record launched runners']
    launched = (
      json.loads(record_step.logs['launched_runners.json'])
      if 'launched_runners.json' in record_step.logs
      else record_step.output_properties['launched_runners']
    )
    ordered = sorted(launched, key=lambda r: int(r['runner_build_id']))
    check([r['cq_builder'] for r in ordered] == builders)

  def read_build_ids(steps):
    return [
      int(json.loads(s.logs['request'])['requests'][0]['getBuild']['id'])
      for name, s in steps.items()
      if name == 'read CQ build' or name.startswith('read CQ build (')
    ]

  def check_read_ids(check, steps, expected_ids):
    check(read_build_ids(steps) == list(expected_ids))

  def check_no_read_ids(check, steps, forbidden_ids):
    check(set(read_build_ids(steps)).isdisjoint(forbidden_ids))

  def check_no_logs(check, steps, step_name):
    check(not steps[step_name].logs)

  def utc_seed(*args):
    return api.time.seed(
      datetime.datetime(*args, tzinfo=datetime.timezone.utc).timestamp()
    )

  trigger_build = api.buildbucket.ci_build(
    project='chromium',
    bucket='try',
    builder='rts-complement-trigger',
    execution_timeout=19 * 3600,
  ) + utc_seed(2012, 5, 15, 2, 5)

  win_builds = [
    cq_build(6, change=1001, patchset=1),
    cq_build(1, change=1001, patchset=2),
    cq_build(7, change=1001, patchset=1),
    cq_build(9, change=1009, patchset=1),
    cq_build(2, has_complement=False),
    cq_build(3, evaluation_status='ERROR'),
  ]
  mac_builds = [
    cq_build(4, 'mac-rel', change=1004, patchset=2, bootstrap=False),
    cq_build(8, 'mac-rel', change=1004, patchset=1),
    cq_build(5, 'mac-rel', changes=2),
  ]
  basic_by_id = {b.id: b for b in win_builds + mac_builds}
  yield api.test(
    'basic',
    trigger_build,
    search(win_builds + mac_builds),
    # 7 (older build of a patchset), 9 (covered) and 5 (two CLs) aren't read.
    read(*(basic_by_id[i] for i in (1, 8, 4, 3, 2, 6))),
    covered([covered_runner(900, 9)]),
    api.override_step_data(
      'gerrit find submitted CLs',
      api.gerrit.get_multiple_changes_response_data(
        [
          api.gerrit.gerrit_change_data(
            change_number=1001,
            patchset=2,
            status='MERGED',
            revisions={
              '1': {'_number': 2, 'kind': 'REWORK'},
              '2': {'_number': 3, 'kind': 'NO_CODE_CHANGE'},
              '3': {'_number': 4, 'kind': 'MERGE_FIRST_PARENT_UPDATE'},
              '4': {'_number': 5, 'kind': 'NO_CHANGE'},
            },
          ),
          api.gerrit.gerrit_change_data(change_number=1004, patchset=2),
        ]
      ),
    ),
    collect_output(
      'collect (attempt 1)',
      api.buildbucket.ci_build_message(
        build_id=8922054662172514000, status='INFRA_FAILURE'
      ),
    ),
    # A runner with false acceptances still counts as launched.
    collect_output(
      'collect (attempt 1) (3)',
      api.buildbucket.ci_build_message(
        build_id=8922054662172514003, status='FAILURE'
      ),
    ),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 2) (2)'),
    api.post_check(post_process.DoesNotHaveLinkRE, 'read CQ build', r'.*'),
    api.post_check(
      post_process.DoesNotHaveLinkRE, 'trigger (attempt 1)', r'.*'
    ),
    api.post_check(check_no_logs, 'collect (attempt 1)'),
    api.post_check(check_predicate_builders, ['']),
    api.post_check(check_covered_statuses, ['SUCCESS', 'FAILURE']),
    # One sample build per builder for the 6 uncovered patchsets.
    api.post_check(check_platform_reads, [1, 8]),
    api.post_check(
      post_process.StepCommandContains,
      find_step,
      ['-fields', 'builder,id,input.gerrit_changes'],
    ),
    api.post_check(
      post_process.StepCommandContains,
      'find covered CQ builds',
      ['-n', '50000'],
    ),
    api.post_check(
      post_process.StepTextEquals,
      'select CQ builds',
      '9 found on 2 builders (mac-rel, win-rel), '
      '6 uncovered patchsets (1 submitted)',
    ),
    api.post_check(
      post_process.StepTextEquals,
      'read CQ build (5)',
      'skipped CQ build 2, missing rts_complement',
    ),
    api.post_check(post_process.StepFailure, 'read CQ build (5)'),
    api.post_check(
      post_process.StepTextEquals,
      'read CQ build (4)',
      'skipped CQ build 3, rts_evaluation_status: ERROR',
    ),
    api.post_check(post_process.PropertyEquals, 'launched_runner_count', 4),
    api.post_check(
      post_process.PropertyEquals,
      'launched_runners',
      [
        {
          'cq_build_id': '1',
          'cq_builder': 'win-rel',
          'submitted': True,
          'runner_build_id': '8922054662172514001',
        },
        {
          'cq_build_id': '8',
          'cq_builder': 'mac-rel',
          'submitted': False,
          'runner_build_id': '8922054662172514002',
        },
        {
          'cq_build_id': '4',
          'cq_builder': 'mac-rel',
          'submitted': False,
          'runner_build_id': '8922054662172514003',
        },
        {
          'cq_build_id': '6',
          'cq_builder': 'win-rel',
          'submitted': False,
          'runner_build_id': '8922054662172514004',
        },
      ],
    ),
    api.post_check(
      post_process.LogContains,
      'trigger (attempt 1)',
      'request',
      [
        '"fields": "id"',
        '"key": "rts_complement_cq_build_id"',
        '"value": "1"',
        '"key": "rts_complement_submitted"',
        '"value": "true"',
        '"canOutliveParent": "NO"',
      ],
    ),
    api.post_check(
      post_process.DoesNotHaveLog,
      'record launched runners',
      'launched_runners.json',
    ),
    api.post_check(
      post_process.PropertiesDoNotContain, 'launched_runners_truncated'
    ),
    api.post_check(post_process.StepTextEquals, 'record launched runners', ''),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 6 (last 24h)\n\n'
      'Runners launched: 4\n\n'
      'Skipped CQ builds: 2 (3, 2)',
    ),
    api.post_process(post_process.DropExpectation),
  )

  # Per-OS caps come from MAX_CONCURRENT_PER_OS (chromeos and fuchsia map to
  # linux, ios to mac) with DEFAULT_MAX_CONCURRENT_PER_OS (2) for unlisted
  # pools. The builders exceed every cap. Wave 1 fills MAX_CONCURRENT_BUILDS
  # (the sum of MAX_CONCURRENT_PER_OS) with every OS at its cap except win,
  # which gives up DEFAULT_MAX_CONCURRENT_PER_OS slots to the 'other' pool.
  # Wave 2 reaches win's cap before the last win build waits behind
  # other-c-rel.
  assert MAX_CONCURRENT_BUILDS == sum(MAX_CONCURRENT_PER_OS.values())
  assert DEFAULT_MAX_CONCURRENT_PER_OS == 2
  android_cap = MAX_CONCURRENT_PER_OS['android']
  linux_cap = MAX_CONCURRENT_PER_OS['linux']
  mac_cap = MAX_CONCURRENT_PER_OS['mac']
  win_cap = MAX_CONCURRENT_PER_OS['win']
  assert android_cap > DEFAULT_MAX_CONCURRENT_PER_OS
  assert linux_cap >= 3
  assert win_cap > DEFAULT_MAX_CONCURRENT_PER_OS
  win_wave1 = win_cap - DEFAULT_MAX_CONCURRENT_PER_OS
  per_os_specs = [
    *((f'android-{i:02d}-rel', 'android') for i in range(1, android_cap - 1)),
    ('android-arm-rel', 'android'),
    ('android-arm64-rel', 'android'),
    ('android-x86-rel', 'android'),
    ('custom-try-rel', 'linux'),
    ('fuchsia-x64-cast-receiver-rel', 'fuchsia'),
    ('ios-simulator', 'ios'),
    *((f'linux-{i:02d}-rel', 'linux') for i in range(1, linux_cap - 1)),
    ('linux-chromeos-rel', 'chromeos'),
    *((f'mac-{i:02d}-rel', 'mac') for i in range(1, mac_cap + 1)),
    ('other-a-rel', 'other'),
    ('other-b-rel', 'other'),
    ('other-c-rel', 'other'),
    *((f'win-{i:02d}-rel', 'win') for i in range(1, win_cap + 2)),
  ]
  per_os_builds = [
    cq_build(i, builder, target_platform=platform)
    for i, (builder, platform) in enumerate(per_os_specs, 1)
  ]
  per_os_launch_order = [
    # Wave 1: android, linux and mac at their caps, other-a/b, win_wave1 win.
    *(f'android-{i:02d}-rel' for i in range(1, android_cap - 1)),
    'android-arm-rel',
    'android-arm64-rel',
    'custom-try-rel',
    'fuchsia-x64-cast-receiver-rel',
    'ios-simulator',
    *(f'linux-{i:02d}-rel' for i in range(1, linux_cap - 1)),
    *(f'mac-{i:02d}-rel' for i in range(1, mac_cap)),
    'other-a-rel',
    'other-b-rel',
    *(f'win-{i:02d}-rel' for i in range(1, win_wave1 + 1)),
    # Wave 2: remaining builds; the last win build waits behind win's cap.
    'android-x86-rel',
    f'win-{win_wave1 + 1:02d}-rel',
    f'win-{win_wave1 + 2:02d}-rel',
    'linux-chromeos-rel',
    f'mac-{mac_cap:02d}-rel',
    'other-c-rel',
    f'win-{win_cap + 1:02d}-rel',
  ]
  per_os_by_builder = {b.builder.builder: b for b in per_os_builds}
  yield api.test(
    'per_os_cap',
    trigger_build,
    search(per_os_builds),
    api.buildbucket.simulated_get_multi(
      per_os_builds, step_name='read builder platforms'
    ),
    read(*(per_os_by_builder[name] for name in per_os_launch_order)),
    api.post_check(check_launch_order, per_os_launch_order),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'no_active_builds',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([cq_build(1, changes=2), cq_build(2)]),
    covered([covered_runner(900, 2)]),
    api.post_check(
      post_process.StepTextEquals,
      'select CQ builds',
      '2 found on 1 builders (win-rel), 0 uncovered patchsets (0 submitted)',
    ),
    api.post_check(post_process.DoesNotRun, 'gerrit find submitted CLs'),
    api.post_check(post_process.DoesNotRun, 'read builder platforms'),
    api.post_check(post_process.PropertyEquals, 'launched_runner_count', 0),
    api.post_check(post_process.PropertyEquals, 'launched_runners', []),
    api.post_check(
      post_process.PropertiesDoNotContain, 'launched_runners_truncated'
    ),
    api.post_check(
      post_process.DoesNotHaveLog,
      'record launched runners',
      'launched_runners.json',
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 0 (last 24h)\n\nRunners launched: 0',
    ),
    api.post_process(post_process.DropExpectation),
  )

  # The clock starts at 04:18 PDT and moves 25 minutes per read, so the 05:00
  # PDT deadline passes after the first queued build (3) is read, and its
  # INFRA_FAILURE runner isn't retried.
  yield api.test(
    'deadline',
    trigger_build,
    utc_seed(2012, 5, 14, 10, 53),
    api.properties(
      InputProperties(builders=['win-rel'], deadline_hour=5, search_limit=3)
    ),
    api.time.step(1500),
    search([cq_build(1), cq_build(2), cq_build(3)]),
    read(cq_build(3)),
    collect_output(
      'collect (attempt 1)',
      api.buildbucket.ci_build_message(
        build_id=8922054662172514000, status='INFRA_FAILURE'
      ),
    ),
    api.post_check(post_process.StepFailure, find_step),
    api.post_check(
      post_process.StepTextEquals,
      find_step,
      'search_limit reached, only the newest 3',
    ),
    api.post_check(
      post_process.StepCommandContains, 'find covered CQ builds', ['-n', '3']
    ),
    api.post_check(post_process.DoesNotRun, 'read CQ build (2)'),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 2)'),
    api.post_check(check_read_ids, [3]),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 3 (last 24h)\n\n'
      'Runners launched: 0\n\n'
      'search_limit reached, only the newest 3\n\n'
      'Failed runners for CQ builds: 1 (3)\n\n'
      'Not run: 2',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # A trigger that starts at 05:53 PDT, after the 05:00 PDT deadline and before
  # the 18:00 PDT evening window, fails immediately before searching.
  yield api.test(
    'after_deadline',
    trigger_build,
    utc_seed(2012, 5, 14, 12, 53),
    api.properties(InputProperties(builders=['win-rel'])),
    api.post_check(post_process.DoesNotRun, find_step),
    api.post_check(post_process.DoesNotRun, 'find covered CQ builds'),
    api.post_check(post_process.DoesNotRun, 'read builder platforms'),
    api.post_check(post_process.DoesNotRun, 'record launched runners'),
    api.post_check(
      post_process.SummaryMarkdown,
      'deadline_hour already passed, no runners launched',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Out-of-range deadline_hour values fail immediately before searching.
  for name, deadline_h in (
    ('deadline_hour_negative', -1),
    ('deadline_hour_out_of_range', 24),
  ):
    yield api.test(
      name,
      trigger_build,
      api.properties(InputProperties(deadline_hour=deadline_h)),
      api.post_check(post_process.DoesNotRun, find_step),
      api.post_check(
        post_process.SummaryMarkdown, 'deadline_hour must be in 1..23'
      ),
      api.expect_status('FAILURE'),
      api.post_process(post_process.DropExpectation),
    )

  # On the Sunday DST starts, 12:05 UTC is 05:05 PDT, past the 05:00 deadline.
  yield api.test(
    'dst_start_after_deadline',
    trigger_build,
    utc_seed(2026, 3, 8, 12, 5),
    api.post_check(post_process.DoesNotRun, find_step),
    api.post_check(
      post_process.SummaryMarkdown,
      'deadline_hour already passed, no runners launched',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Overnight 24h CQ sweep ranges on 23h/25h DST days (no gap or overlap with
  # the preceding crossing night) and post-midnight retries (including fold=1
  # during the repeated 01:xx fall-back hour).
  for name, seed_args, start_time, end_time in (
    (
      'dst_start_day',
      (2026, 3, 9, 2, 5),
      '2026-03-08T01:00:00Z',
      '2026-03-09T00:00:00Z',
    ),
    (
      'dst_end_fold1_retry',
      (2026, 11, 1, 9, 30),
      '2026-10-31T00:00:00Z',
      '2026-11-01T00:00:00Z',
    ),
    (
      'dst_end_day',
      (2026, 11, 2, 2, 5),
      '2026-11-01T00:00:00Z',
      '2026-11-02T01:00:00Z',
    ),
    (
      'after_midnight_retry',
      (2026, 11, 2, 9, 30),
      '2026-11-01T00:00:00Z',
      '2026-11-02T01:00:00Z',
    ),
  ):
    yield api.test(
      name,
      trigger_build,
      utc_seed(*seed_args),
      api.post_check(check_create_time, start_time, end_time),
      api.post_process(post_process.DropExpectation),
    )

  # Evening runs crossing DST compute next-day 05:00 PT in the post-transition
  # offset: utc_seed is 5h before 02:05 UTC (utcnow advances by step), so the
  # 2nd worker hits 12:05 UTC: past 05:00 PDT (12:00 UTC) on spring-forward
  # (1 launched) but before 05:00 PST (13:00 UTC) on fall-back (2 launched,
  # 3rd stops at 17:05 UTC). Distinct builders avoid
  # DEFAULT_MAX_CONCURRENT_PER_OS=2 masking the 3rd worker's deadline check.
  overnight_builds = [
    cq_build(1, 'linux-rel'),
    cq_build(2, 'mac-rel'),
    cq_build(3, 'win-rel'),
  ]
  for name, seed_args, start_time, end_time, launched_count in (
    (
      'overnight_dst_start_deadline',
      (2026, 3, 7, 21, 5),
      '2026-03-07T01:00:00Z',
      '2026-03-08T01:00:00Z',
      1,
    ),
    (
      'overnight_dst_end_deadline',
      (2026, 10, 31, 21, 5),
      '2026-10-31T00:00:00Z',
      '2026-11-01T00:00:00Z',
      2,
    ),
  ):
    yield api.test(
      name,
      trigger_build,
      utc_seed(*seed_args),
      api.time.step(5 * 3600),
      search(overnight_builds),
      read(*overnight_builds[:launched_count]),
      api.post_check(check_create_time, start_time, end_time),
      api.post_check(
        post_process.DoesNotRun, step_n('read CQ build', launched_count + 1)
      ),
      api.post_check(
        check_read_ids, [b.id for b in overnight_builds[:launched_count]]
      ),
      api.post_check(
        post_process.SummaryMarkdown,
        f'CQ builds queued: 3 (last 24h)\n\n'
        f'Runners launched: {launched_count}\n\n'
        f'Not run: {len(overnight_builds) - launched_count}',
      ),
      api.post_process(post_process.DropExpectation),
    )

  # On the Sunday DST ends, 12:30 UTC is 04:30 PST, before the 05:00 deadline,
  # and sweeps Saturday night's [17:00 PDT, 17:00 PDT) window.
  yield api.test(
    'dst_end_before_deadline',
    trigger_build,
    utc_seed(2026, 11, 1, 12, 30),
    search([cq_build(1)]),
    read(cq_build(1)),
    api.post_check(
      check_create_time, '2026-10-31T00:00:00Z', '2026-11-01T00:00:00Z'
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 1 (last 24h)\n\nRunners launched: 1',
    ),
    api.post_process(post_process.DropExpectation),
  )

  # A manual daytime run with deadline_hour >= WINDOW_START_HOUR (e.g. led test
  # at 14:00 PST with deadline_hour=23) runs and sweeps yesterday's 17:00 PT
  # window.
  yield api.test(
    'daytime_custom_deadline',
    trigger_build,
    utc_seed(2026, 11, 2, 22, 0),
    api.properties(InputProperties(deadline_hour=23)),
    api.post_check(
      check_create_time, '2026-11-01T00:00:00Z', '2026-11-02T01:00:00Z'
    ),
    api.post_process(post_process.DropExpectation),
  )

  # In the evening, deadline_hour >= WINDOW_START_HOUR stays same-day instead
  # of wrapping to tomorrow (e.g. 18:05 PST with deadline_hour=18 fails).
  yield api.test(
    'evening_same_day_deadline_passed',
    trigger_build,
    utc_seed(2026, 11, 2, 2, 5),
    api.properties(InputProperties(deadline_hour=18)),
    api.post_check(post_process.DoesNotRun, find_step),
    api.post_check(
      post_process.SummaryMarkdown,
      'deadline_hour already passed, no runners launched',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # A Buildbucket get failure keeps its exception status, fails the build, and
  # doesn't stop the other queued builds from running.
  yield api.test(
    'read_failure',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([cq_build(1), cq_build(2)]),
    read(cq_build(1)),
    read_error(start=2),
    api.post_check(post_process.StepException, 'read CQ build (2)'),
    api.post_check(
      post_process.StepTextContains,
      'read CQ build (2)',
      ['CQ build 2', 'Status code: 14', 'Message: unavailable'],
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 2 (last 24h)\n\n'
      'Runners launched: 1\n\n'
      'Failed CQ build reads: 1 (2)',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Stops launching after MAX_READ_ERRORS Buildbucket get errors so an outage
  # doesn't burn through the whole queue.
  read_cap_builds = [cq_build(i) for i in range(1, MAX_READ_ERRORS + 3)]
  unattempted_read_ids = tuple(
    b.id
    for b in sorted(
      read_cap_builds, key=lambda b: hashlib.sha256(str(b.id).encode()).digest()
    )[MAX_READ_ERRORS:]
  )
  yield api.test(
    'read_error_cap',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search(read_cap_builds),
    read_error(MAX_READ_ERRORS),
    api.post_check(
      post_process.DoesNotRun, step_n('read CQ build', MAX_READ_ERRORS + 1)
    ),
    api.post_check(check_no_read_ids, unattempted_read_ids),
    api.post_check(
      post_process.SummaryMarkdownRE,
      rf'Runners launched: 0\n\nFailed CQ build reads: {MAX_READ_ERRORS} '
      r'\([^)]+\)\n\nNot run: 2$',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Stops a builder after MAX_BUILDER_SKIPS consecutive eligibility skips and
  # purges its remaining builds, while a builder whose valid builds reset the
  # skip streak keeps running.
  bad_win_builds = [
    cq_build(i, 'win-rel', has_complement=False)
    for i in range(1, MAX_BUILDER_SKIPS + 4)
  ]
  mixed_mac_builds = [
    cq_build(100 + i, 'mac-rel', has_complement=(i % 3 == 0))
    for i in range(1, 16)
  ]
  # Build ID hash win-rel order leaves builds 2, 6, and 5 purged after 10 skips.
  purged_win_ids = (2, 6, 5)
  skip_cap_by_id = {b.id: b for b in bad_win_builds + mixed_mac_builds}
  skip_cap_read_order = (
    109,
    9,
    105,
    8,
    101,
    13,
    115,
    10,
    4,
    3,
    11,
    12,
    1,
    7,
    107,
    102,
    103,
    106,
    104,
    113,
    108,
    110,
    114,
    112,
    111,
  )
  yield api.test(
    'builder_skip_cap',
    trigger_build,
    search(bad_win_builds + mixed_mac_builds),
    read(*(skip_cap_by_id[i] for i in skip_cap_read_order)),
    api.post_check(
      post_process.DoesNotRun,
      step_n('read CQ build', len(skip_cap_read_order) + 1),
    ),
    api.post_check(check_no_read_ids, purged_win_ids),
    api.post_check(
      post_process.SummaryMarkdownRE,
      r'Runners launched: 5\n\n'
      r'Skipped CQ builds: 20 \([^)]+\)\n\n'
      rf'Builders stopped after {MAX_BUILDER_SKIPS} consecutive skips: '
      r'1 \(win-rel\)\n\n'
      r'Not run: 3$',
    ),
    api.post_process(post_process.DropExpectation),
  )

  # All queued builds skipped (including a JSON null digests property) fails
  # instead of exiting silently green.
  null_digests_build = cq_build(1, digests_null=True)
  yield api.test(
    'all_skipped',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([null_digests_build]),
    read(null_digests_build),
    api.post_check(
      post_process.StepTextEquals,
      'read CQ build',
      'skipped CQ build 1, missing rts_complement',
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 1 (last 24h)\n\n'
      'Runners launched: 0\n\n'
      'Skipped CQ builds: 1 (1)',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # A runner that ends a few minutes after its 2h expiration plus 4h
  # execution_timeout, e.g. in its grace period, is collected (1). A collect
  # that times out isn't retried (2), since the runner may still run, and
  # neither is a CANCELED runner (3) or an INFRA_FAILURE runner that timed out
  # (4), e.g. expired with no bots.
  yield api.test(
    'collect_timeout',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([cq_build(1), cq_build(2), cq_build(3), cq_build(4)]),
    read(cq_build(4), cq_build(3), cq_build(1), cq_build(2)),
    # CQ build 4
    collect_output(
      'collect (attempt 1)',
      build_pb.Build(
        id=8922054662172514000,
        status=common_pb.INFRA_FAILURE,
        status_details=dict(timeout={}),
      ),
    ),
    # CQ build 3
    collect_output(
      'collect (attempt 1) (2)',
      api.buildbucket.ci_build_message(
        build_id=8922054662172514001, status='CANCELED'
      ),
    ),
    # CQ build 1
    collect_output(
      'collect (attempt 1) (3)',
      build_pb.Build(id=8922054662172514002, status=common_pb.SUCCESS),
      times_out_after=6 * 3600 + 5 * 60,
    ),
    # CQ build 2
    api.step_data(
      'collect (attempt 1) (4)',
      times_out_after=19 * 3600 + 1,
    ),
    api.post_check(check_no_logs, 'collect (attempt 1) (4)'),
    api.post_check(
      post_process.StepTextEquals,
      'collect (attempt 1) (4)',
      'runner 8922054662172514003',
    ),
    api.post_check(
      post_process.StepCommandContains,
      'collect (attempt 1)',
      ['-fields', 'id,output.properties,status,status_details'],
    ),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 2)'),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 4 (last 24h)\n\n'
      'Runners launched: 1\n\n'
      'Failed runners for CQ builds: 3 (4, 3, 2)',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Malformed, non-object or unparseable JSON from `bb collect` marks that
  # runner's step EXCEPTION, logs its stdout and records it as failed without
  # retrying, while a sibling runner still completes.
  for name, bad_stdout in (
    ('collect_invalid_json', 'not json'),
    ('collect_non_object_json', '[]'),
    ('collect_proto_parse_error', '{"id": "not-an-int"}'),
  ):
    yield api.test(
      name,
      trigger_build,
      api.properties(InputProperties(builders=['win-rel'])),
      search([cq_build(1), cq_build(2)]),
      read(cq_build(1), cq_build(2)),
      api.step_data(
        'collect (attempt 1)', api.raw_io.stream_output_text(bad_stdout)
      ),
      api.post_check(post_process.StepException, 'collect (attempt 1)'),
      api.post_check(
        post_process.StepTextEquals,
        'collect (attempt 1)',
        'unexpected bb collect output for runner 8922054662172514000',
      ),
      api.post_check(
        post_process.LogEquals, 'collect (attempt 1)', 'stdout', bad_stdout
      ),
      api.post_check(post_process.DoesNotRun, 'trigger (attempt 2)'),
      api.post_check(post_process.DoesNotRun, 'collect (attempt 2)'),
      api.post_check(
        post_process.PropertyEquals,
        'launched_runners',
        [
          {
            'cq_build_id': '2',
            'cq_builder': 'win-rel',
            'submitted': False,
            'runner_build_id': '8922054662172514001',
          },
        ],
      ),
      api.post_check(
        post_process.SummaryMarkdown,
        'CQ builds queued: 2 (last 24h)\n\n'
        'Runners launched: 1\n\n'
        'Failed runners for CQ builds: 1 (1)',
      ),
      api.expect_status('FAILURE'),
      api.post_process(post_process.DropExpectation),
    )

  # A failed trigger is labeled with its CQ build on each attempt, including
  # the retry after an INFRA_FAILURE runner, and isn't collected.
  yield api.test(
    'trigger_failure',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([cq_build(1), cq_build(2)]),
    read(cq_build(1), cq_build(2)),
    *(
      api.buildbucket.simulated_schedule_output(
        unavailable_error, step_name=step_name
      )
      for step_name in ('trigger (attempt 1)', 'trigger (attempt 2)')
    ),
    collect_output(
      'collect (attempt 1)',
      api.buildbucket.ci_build_message(
        build_id=8922054662172514001, status='INFRA_FAILURE'
      ),
    ),
    api.post_check(post_process.StepException, 'trigger (attempt 1)'),
    api.post_check(post_process.StepException, 'trigger (attempt 2)'),
    api.post_check(
      post_process.StepTextContains,
      'trigger (attempt 1)',
      ['CQ build 1', 'Status code: 14', 'Message: unavailable'],
    ),
    api.post_check(
      post_process.StepTextContains,
      'trigger (attempt 2)',
      ['CQ build 2', 'Status code: 14', 'Message: unavailable'],
    ),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 1) (2)'),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 2)'),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 2 (last 24h)\n\n'
      'Runners launched: 0\n\n'
      'Failed runners for CQ builds: 2 (1, 2)',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # Runners that end in INFRA_FAILURE with non-empty `invalid_suites` are not
  # retried, while empty or absent `invalid_suites` still retries to SUCCESS.
  def runner_result(build_id, invalid_suites=None):
    build = build_pb.Build(id=build_id, status=common_pb.INFRA_FAILURE)
    if invalid_suites is not None:
      build.output.properties.update({'invalid_suites': invalid_suites})
    return build

  yield api.test(
    'invalid_suites_retry_gate',
    trigger_build,
    api.properties(InputProperties(builders=['win-rel'])),
    search([cq_build(1), cq_build(2), cq_build(3)]),
    read(cq_build(3), cq_build(1), cq_build(2)),
    # (1) Non-empty invalid_suites -> no retry.
    collect_output(
      'collect (attempt 1)',
      runner_result(8922054662172514000, invalid_suites=['browser_tests']),
    ),
    # (2) Empty invalid_suites -> retried to SUCCESS.
    collect_output(
      'collect (attempt 1) (2)',
      runner_result(8922054662172514001, invalid_suites=[]),
    ),
    # (3) Property absent -> retried to SUCCESS.
    collect_output(
      'collect (attempt 1) (3)',
      runner_result(8922054662172514003),
    ),
    api.post_check(post_process.MustRun, 'collect (attempt 2)'),
    api.post_check(post_process.MustRun, 'collect (attempt 2) (2)'),
    api.post_check(post_process.DoesNotRun, 'collect (attempt 2) (3)'),
    api.post_check(
      post_process.PropertyEquals,
      'launched_runners',
      [
        {
          'cq_build_id': '1',
          'cq_builder': 'win-rel',
          'submitted': False,
          'runner_build_id': '8922054662172514002',
        },
        {
          'cq_build_id': '2',
          'cq_builder': 'win-rel',
          'submitted': False,
          'runner_build_id': '8922054662172514004',
        },
      ],
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 3 (last 24h)\n\n'
      'Runners launched: 2\n\n'
      'Failed runners for CQ builds: 1 (3)',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  # A cancel stops the trigger instead of skipping the CQ build.
  for canceled_step in (
    'read CQ build',
    'trigger (attempt 1)',
    'collect (attempt 1)',
  ):
    yield api.test(
      f'{canceled_step.split()[0]}_canceled',
      trigger_build,
      api.properties(InputProperties(builders=['win-rel'])),
      search([cq_build(1)]),
      read(cq_build(1)),
      api.step_data(canceled_step, cancel=True),
      api.post_check(post_process.DoesNotRun, 'record launched runners'),
      api.expect_status('INFRA_FAILURE'),
      api.post_process(post_process.DropExpectation),
    )

  # Reaching search_limit fails the build, and the summary lists only the first
  # MAX_SUMMARY_ITEMS skipped CQ builds (spread across 3 builders so none hits
  # MAX_BUILDER_SKIPS).
  truncated_builders = ('win-rel', 'mac-rel', 'linux-rel')
  yield api.test(
    'summary_truncated',
    trigger_build,
    api.properties(InputProperties(search_limit=MAX_SUMMARY_ITEMS + 1)),
    # Without read data the CQ builds have no rts_complement, so are skipped.
    search(
      [
        cq_build(i, truncated_builders[i % len(truncated_builders)])
        for i in range(1, MAX_SUMMARY_ITEMS + 2)
      ]
    ),
    api.post_check(
      post_process.SummaryMarkdownRE,
      r'only the newest 21\n\nSkipped CQ builds: 21 \((\d+, ){20}\.\.\.\)$',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  def cap_test(name, count, *checks):
    cap_builds = [cq_build(i) for i in range(1, count + 1)]
    cap_ordered = sorted(
      cap_builds, key=lambda b: hashlib.sha256(str(b.id).encode()).digest()
    )
    return api.test(
      name,
      trigger_build,
      api.properties(InputProperties(builders=['win-rel'])),
      search(cap_builds),
      read(*cap_ordered),
      *checks,
      api.post_check(
        post_process.PropertyEquals, 'launched_runner_count', count
      ),
      api.post_check(
        post_process.SummaryMarkdown,
        f'CQ builds queued: {count} (last 24h)\n\nRunners launched: {count}',
      ),
      api.post_process(post_process.DropExpectation),
    )

  def check_launched_records(check, steps, count, *, truncated):
    record_step = steps['record launched runners']
    launched_prop = record_step.output_properties['launched_runners']
    expected_ids = {str(i) for i in range(1, count + 1)}
    if truncated:
      full_records = json.loads(record_step.logs['launched_runners.json'])
      check(len(full_records) == count)
      check({r['cq_build_id'] for r in full_records} == expected_ids)
      check(launched_prop == full_records[:MAX_LAUNCHED_RUNNERS_PROPERTY])
    else:
      check(len(launched_prop) == count)
      check({r['cq_build_id'] for r in launched_prop} == expected_ids)

  # Exactly MAX_LAUNCHED_RUNNERS_PROPERTY records are not truncated.
  yield cap_test(
    'launched_runners_at_cap',
    MAX_LAUNCHED_RUNNERS_PROPERTY,
    api.post_check(
      check_launched_records, MAX_LAUNCHED_RUNNERS_PROPERTY, truncated=False
    ),
    api.post_check(
      post_process.DoesNotHaveLog,
      'record launched runners',
      'launched_runners.json',
    ),
    api.post_check(
      post_process.PropertiesDoNotContain, 'launched_runners_truncated'
    ),
    api.post_check(post_process.StepTextEquals, 'record launched runners', ''),
  )

  # Exceeding MAX_LAUNCHED_RUNNERS_PROPERTY truncates the output property and
  # spills the complete lossless list to launched_runners.json.
  yield cap_test(
    'launched_runners_cap',
    MAX_LAUNCHED_RUNNERS_PROPERTY + 1,
    api.post_check(
      check_launched_records, MAX_LAUNCHED_RUNNERS_PROPERTY + 1, truncated=True
    ),
    api.post_check(
      post_process.HasLog, 'record launched runners', 'launched_runners.json'
    ),
    api.post_check(
      post_process.PropertyEquals, 'launched_runners_truncated', True
    ),
    api.post_check(
      post_process.StepTextEquals,
      'record launched runners',
      f'{MAX_LAUNCHED_RUNNERS_PROPERTY + 1} runners launched '
      f'(output property truncated to {MAX_LAUNCHED_RUNNERS_PROPERTY}; '
      'full list in launched_runners.json)',
    ),
  )

  led_builds = [cq_build(1), cq_build(2), cq_build(3)]
  yield api.test(
    'led',
    api.buildbucket.try_build(
      project='chromium', bucket='try.shadow', builder='win-rel'
    ),
    utc_seed(2012, 5, 15, 2, 5),
    api.properties(
      InputProperties(builders=['win-rel', 'mac-rel'], build_limit=2),
      **{'$recipe_engine/led': {'shadowed_bucket': 'try'}},
    ),
    api.chromium_orchestrator.override_led_get_builder(),
    search(led_builds),
    # build_limit stops before the last queued build (2) is read.
    read(led_builds[2], led_builds[0]),
    *(
      collect_output(
        step_name,
        api.buildbucket.ci_build_message(
          build_id=87654321, status='INFRA_FAILURE'
        ),
      )
      for step_name in ('collect (attempt 1) (2)', 'collect (attempt 2)')
    ),
    api.post_check(check_predicate_builders, ['win-rel', 'mac-rel']),
    api.post_check(
      post_process.StepCommandContains,
      'led get-builder',
      ['-adjust-priority', '20', f'luci.chromium.try:{RUNNER_BUILDER}'],
    ),
    api.post_check(
      post_process.SummaryMarkdown,
      'CQ builds queued: 3 (last 24h)\n\n'
      'Runners launched: 1\n\n'
      'Failed runners for CQ builds: 1 (1)\n\n'
      'Not run: 1',
    ),
    api.expect_status('FAILURE'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'led_raw_swarming_task',
    api.properties(
      **{'$recipe_engine/led': {'led_run_id': 'chromium/led/user/abc'}}
    ),
    api.post_check(
      post_process.SummaryMarkdownRE,
      'using led swarming tasks is not supported for this recipe',
    ),
    api.expect_status('INFRA_FAILURE'),
    api.post_process(post_process.DropExpectation),
  )
