# Copyright 2018 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations


from dataclasses import dataclass

from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.build import chromium_swarming
from RECIPE_MODULES.recipe_engine import (
  platform,
  properties,
  runtime,
  swarming,
)


@dataclass
class DEPS(RecipeScriptApi):
  chromium_swarming: chromium_swarming.API
  platform: platform.API
  properties: properties.API
  runtime: runtime.API
  swarming: swarming.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  chromium_swarming: chromium_swarming.TEST_API
  properties: properties.TEST_API
  runtime: runtime.TEST_API
  swarming: swarming.TEST_API


import datetime  # noqa: E402

from recipe_engine import recipe_test_api, post_process  # noqa: E402


def RunSteps(api: DEPS):
  opt_dims = api.properties.get('optional_dimensions')
  cas_input_root = api.properties.get('cas_input_root')
  task = api.chromium_swarming.task(
    name=api.properties.get('task_name', 'sample_task'),
    cas_input_root=cas_input_root,
    optional_dimensions=opt_dims,
    env_prefixes={'FOO': ['some/path']},
    extra_args=list(api.properties.get('extra_args', [])),
  )
  if api.properties.get('wait_for_capacity'):
    task.wait_for_capacity = True

  target_os = 'Linux'
  task_slice = task.request[0]
  task_dimensions = task_slice.dimensions
  task_dimensions['os'] = target_os
  task_dimensions['pool'] = api.properties.get('pool', 'chromium.tests')
  task_slice = task_slice.with_dimensions(**task_dimensions)
  task.named_caches = dict(api.properties.get('named_caches', {}))
  task.request = task.request.with_slice(0, task_slice)

  if api.properties.get('check_persisted_tags'):
    task.request = chromium_swarming.add_tags(
      task.request, {'custom_key': ['val1']}
    )
    task.request = chromium_swarming.add_tags(
      task.request, {'custom_key': ['val1', 'val2'], 'other_key': ['foo']}
    )
    try:
      chromium_swarming.add_tags(task.request, {'bad_key': 'bare_string'})
    except AssertionError:
      pass
    else:  # pragma: no cover
      raise AssertionError('Expected AssertionError for string tag values')

  if api.properties.get('containment_type'):
    task.containment_type = api.properties['containment_type']
  api.chromium_swarming.trigger_task(task)
  if api.properties.get('check_persisted_tags'):
    persisted = chromium_swarming.tags_to_dict(task.request.tags)
    assert persisted['custom_key'] == ['val1', 'val2'], persisted
    assert persisted['other_key'] == ['foo'], persisted
    assert 'botname' in persisted, persisted
    assert 'build_is_experimental' in persisted, persisted
    assert persisted['name'] == ['tagged'], persisted
    assert persisted['stepname'] == ['tagged task'], persisted
    assert 'shard_index' not in persisted, persisted
    assert 'shard_count' not in persisted, persisted
  api.chromium_swarming.collect_task(task)


def GenTests(api: TEST_DEPS):

  yield api.test(
    'wait_for_capacity',
    api.properties(
      task_name='capacity-constrained task', wait_for_capacity=True
    ),
    api.post_check(
      api.swarming.check_triggered_request,
      '[trigger] capacity-constrained task',
      lambda check, req: check(req[0].wait_for_capacity),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'containment_type',
    api.properties(task_name='windows gpu task', containment_type='AUTO'),
    api.post_check(
      api.swarming.check_triggered_request,
      '[trigger] windows gpu task',
      lambda check, req: check(req[0].containment_type == 'AUTO'),
    ),
    api.post_process(post_process.DropExpectation),
  )

  empty_digest = (
    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855/0'
  )
  yield api.test(
    'cas_input_root',
    api.properties(
      task_name='task with cas input', cas_input_root=empty_digest
    ),
    api.post_process(
      api.swarming.check_triggered_request,
      '[trigger] task with cas input',
      lambda check, req: check(req[0].cas_input_root == empty_digest),
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'named_caches',
    api.properties(
      task_name='windows gpu task',
      named_caches={
        'foo': 'cache/foo',
      },
    ),
    api.post_check(
      api.swarming.check_triggered_request,
      '[trigger] windows gpu task',
      lambda check, req: check(req[0].named_caches['foo'] == 'cache/foo'),
    ),
    api.post_process(post_process.DropExpectation),
  )

  def check_optional_dimensions(check, req):
    check(len(req) == 4)
    # Slice 0: most-preferred fallback
    check(req[0].expiration_secs == 60)
    check(req[0].dimensions['os'] == 'most-preferred-os')
    check(req[0].dimensions.get('zone') == 'us-central1-b')
    # Slice 1: less-preferred fallback (verifies relative duration and no
    # dimension bleeding)
    check(req[1].expiration_secs == 60)
    check(req[1].dimensions['os'] == 'less-preferred-os')
    check('zone' not in req[1].dimensions)
    # Slice 2: least-preferred fallback
    check(req[2].expiration_secs == 60)
    check(req[2].dimensions['os'] == 'least-preferred-os')
    check('zone' not in req[2].dimensions)
    # Slice 3: base slice with original dimensions
    check(req[3].expiration_secs == 3420)
    check(req[3].dimensions['os'] == 'Linux')
    check('zone' not in req[3].dimensions)

  yield api.test(
    'optional_dimensions',
    api.properties(
      task_name='optional-dimension task',
      wait_for_capacity=True,
      optional_dimensions={
        60: {
          'os': 'most-preferred-os',
          'zone': 'us-central1-b',
        },
        120: {
          'os': 'less-preferred-os',
        },
        180: {
          'os': 'least-preferred-os',
        },
      },
    ),
    api.post_check(
      api.swarming.check_triggered_request,
      '[trigger] optional-dimension task',
      check_optional_dimensions,
    ),
    api.post_process(post_process.DropExpectation),
  )

  def bad_summary_json():
    step_test_data = recipe_test_api.StepTestData()
    key = ('chromium_swarming', 'summary', None)
    placeholder = recipe_test_api.PlaceholderTestData('bad JSON')
    step_test_data.placeholder_data[key] = placeholder
    return step_test_data

  yield api.test(
    'bad-summary',
    api.properties(task_name='task'),
    api.step_data('task', bad_summary_json()),
    api.post_check(post_process.StepException, 'task'),
    api.post_check(
      post_process.StepTextContains, 'task', ['Missing or invalid summary']
    ),
    api.post_process(post_process.DropExpectation),
    api.expect_status('INFRA_FAILURE'),
  )

  yield api.test(
    'many_args',
    api.properties(extra_args=['--an-extra-arg-%d' % i for i in range(100)]),
    api.post_process(
      post_process.StepTextContains,
      'sample_task',
      ['Test command too long to list'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  possible_formats = [
    '%Y-%m-%dT%H:%M:%S.%f',
    '%Y-%m-%dT%H:%M:%S',
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%dT%H:%M:%S%z',
    '%Y-%m-%dT%H:%M:%S.%f%z',
  ]
  timestamp = datetime.datetime.strptime(
    '2024-01-12T15:10:53.123456Z', '%Y-%m-%dT%H:%M:%S.%f%z'
  )
  for i, fmt in enumerate(possible_formats):
    data = api.chromium_swarming.canned_summary_output_raw()

    create = timestamp.strftime(fmt)
    start = (timestamp + datetime.timedelta(seconds=1)).strftime(fmt)
    end = (timestamp + datetime.timedelta(seconds=2)).strftime(fmt)
    data['shards'][0]['created_ts'] = create
    data['shards'][0]['started_ts'] = start
    data['shards'][0]['completed_ts'] = end

    yield api.test(
      'timestamp_format%d' % i,
      api.properties(task_name='task'),
      api.step_data('task', api.chromium_swarming.summary(None, data)),
      api.post_process(post_process.DropExpectation),
    )

  yield api.test(
    'bot-dimensions-step-text',
    api.properties(task_name='task'),
    api.step_data(
      'task',
      api.chromium_swarming.summary(
        None,
        api.chromium_swarming.canned_summary_output_raw(
          shards=2,
          bot_dimensions_sets=[
            [
              {
                "key": "device_os",
                "value": [
                  "ABC",
                  "ABC123",
                ],
              },
            ],
            [
              {
                "key": "device_os",
                "value": [
                  "XYZ",
                  "XYZ789",
                ],
              },
            ],
          ],
        ),
      ),
    ),
    api.post_check(
      post_process.StepTextContains,
      'task',
      ['Run on Device OS(es): ABC123, XYZ789'],
    ),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'canceled_before_collect',
    api.properties(task_name='task'),
    api.runtime.global_shutdown_on_step('task'),
    api.post_process(post_process.DropExpectation),
  )

  yield api.test(
    'persisted_tags',
    api.properties(task_name='tagged task', check_persisted_tags=True),
    api.post_check(
      api.swarming.check_triggered_request,
      '[trigger] tagged task',
      lambda check, req: (
        check('custom_key:val1' in req.tags),
        check('custom_key:val2' in req.tags),
        check('other_key:foo' in req.tags),
        check('shard_index:0' in req.tags),
        check('shard_count:1' in req.tags),
      ),
    ),
    api.post_process(post_process.DropExpectation),
  )
