# Copyright 2020 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from dataclasses import dataclass
import json as json_lib

from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi

from RECIPE_MODULES.depot_tools import gerrit, tryserver
from RECIPE_MODULES.recipe_engine import buildbucket, json, step, tricium


@dataclass
class DEPS(RecipeScriptApi):
  buildbucket: buildbucket.API
  gerrit: gerrit.API
  step: step.API
  tricium: tricium.API
  tryserver: tryserver.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  buildbucket: buildbucket.TEST_API
  gerrit: gerrit.TEST_API
  json: json.TEST_API


_OILPAN_EMAIL = 'oilpan-reviews@chromium.org'
_SRC_FILE_SUFFIXES = ('.cc', '.cpp', '.cxx', '.c', '.h', '.hpp')
_TARGET = 'UntracedMember'
_MESSAGE = f'Please CC {_OILPAN_EMAIL} if you are adding new {_TARGET}.'


def _scan_files(
  api: DEPS, host: str, change: str, patchset: str, affected: list[str]
):
  for path in affected:
    contents = api.gerrit.get_file_content(
      host, change, path, revision=patchset
    ).splitlines()
    for line, text in enumerate(contents, start=1):
      pos = text.find(_TARGET)
      if pos != -1:
        with api.step.nest('generate_tricium_comment'):
          api.tricium.add_comment(
            'Oilpan',
            _MESSAGE,
            path,
            start_line=line,
            end_line=line,
            start_char=pos,
            end_char=pos + len(_TARGET),
          )
        # Providing just one comment is enough to get author's attention.
        return


def RunSteps(api: DEPS):
  assert api.tryserver.is_tryserver
  api.buildbucket.hide_current_build_in_gerrit()

  cl = api.tryserver.gerrit_change
  host, change_num, patchset = (
    f'https://{cl.host}',
    str(cl.change),
    str(cl.patchset),
  )

  changes = api.gerrit.get_changes(
    host,
    query_params=[('change', change_num)],
    o_params=['DETAILED_LABELS', 'DETAILED_ACCOUNTS'],
    limit=1,
  )
  if not changes:
    raise api.step.InfraFailure(
      f'Error querying for CL details: {host} {change_num}/{patchset}'
    )

  change = changes[0]
  if change['subject'].startswith('Revert'):
    return

  reviewers = change.get('reviewers', {})
  if any(
    r.get('email') == _OILPAN_EMAIL
    for role in ('REVIEWER', 'CC')
    for r in reviewers.get(role, ())
  ):
    api.step.empty(
      'already_in_cc', step_text=f'{_OILPAN_EMAIL} is already CCed'
    )
    return

  revision_files = api.gerrit.get_revision_files(
    host, change_num, revision=patchset
  )
  affected = sorted(
    path
    for path, info in revision_files.items()
    if info.get('status') != 'D' and path.endswith(_SRC_FILE_SUFFIXES)
  )
  if not affected:
    api.step.empty('no_cc_files_changed', step_text='No C/C++ files changed')
    return

  with api.step.nest('oilpan_analyzer'), api.step.nest('untraced_member'):
    _scan_files(api, host, change_num, patchset, affected)
  api.tricium.write_comments()


def GenTests(api: TEST_DEPS):

  def build(
    files=None, cc=(), content=None, is_revert=False, change=456789, ps=1
  ):
    data = api.buildbucket.try_build(
      change_number=change, patch_set=ps
    ) + api.override_step_data(
      'gerrit changes',
      api.json.output(
        [
          {
            'subject': 'Revert foo' if is_revert else 'foo',
            'reviewers': {
              'REVIEWER': [{'email': 'reviewer@chromium.org'}],
              'CC': list(cc),
            },
          }
        ]
      ),
    )
    if files is not None:
      data += api.override_step_data(
        'gerrit get revision files',
        api.gerrit.get_revision_files_response_data(files),
      )
    if content is not None:
      data += api.override_step_data(
        'oilpan_analyzer.untraced_member.gerrit get file content',
        api.gerrit.get_file_content_response_data(content),
      )
    return data

  def no_analysis_test(name, *data, expected_step=None):
    checks = [
      api.post_process(
        post_process.DoesNotRun, 'oilpan_analyzer.untraced_member'
      ),
    ]
    if expected_step:
      checks.append(api.post_process(post_process.StepSuccess, expected_step))
    return api.test(
      name, *data, *checks, api.post_process(post_process.DropExpectation)
    )

  yield no_analysis_test(
    'infra_failure',
    build(),
    api.override_step_data('gerrit changes', api.json.output([])),
    api.expect_status('INFRA_FAILURE'),
  )
  yield no_analysis_test('skip_reverted_cl', build(is_revert=True))
  yield no_analysis_test(
    'already_in_cc',
    build(cc=[{'email': _OILPAN_EMAIL}]),
    expected_step='already_in_cc',
  )

  for name, files in (
    ('no_files', {}),
    ('no_cc_files', {'path/to/file.txt': {'lines_inserted': 1}}),
    ('delete_only_cc_file', {'path/to/deleted.cc': {'status': 'D'}}),
  ):
    yield no_analysis_test(
      name, build(files=files), expected_step='no_cc_files_changed'
    )

  yield api.test(
    'not_adding_untraced_member',
    build(files={'path/to/file.cc': {}}, content='aaa\nbbb'),
    api.post_process(post_process.StatusSuccess),
    api.post_process(post_process.MustRun, 'oilpan_analyzer.untraced_member'),
    api.post_process(
      post_process.DoesNotRun,
      'oilpan_analyzer.untraced_member.generate_tricium_comment',
    ),
    api.post_process(post_process.DropExpectation),
  )

  expected_comment = {
    'comments': [
      {
        'category': 'Oilpan',
        'endChar': 18,
        'endLine': 3,
        'message': _MESSAGE,
        'path': 'add_untraced_member.cxx',
        'startChar': 4,
        'startLine': 3,
      }
    ]
  }
  yield api.test(
    'adding_untraced_member_without_oilpan_reviews',
    build(
      files={'a_deleted.cc': {'status': 'D'}, 'add_untraced_member.cxx': {}},
      content='aaa\nbbb\n    UntracedMember<Foo> foo_;',
      change=456789,
      ps=3,
    ),
    api.post_process(post_process.StatusSuccess),
    api.post_process(
      post_process.StepCommandContains,
      'gerrit get revision files',
      ['--path', 'changes/456789/revisions/3/files/'],
    ),
    api.post_process(
      post_process.StepCommandContains,
      'oilpan_analyzer.untraced_member.gerrit get file content',
      ['--path', 'add_untraced_member.cxx', '--revision', '3'],
    ),
    api.post_process(
      post_process.PropertyMatchesCallable,
      'tricium',
      lambda _, v: json_lib.loads(v) == expected_comment,
    ),
    api.post_process(post_process.DropExpectation),
  )
