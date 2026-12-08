#!/usr/bin/env vpython3
# Copyright 2020 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

import mock

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(
  0, os.path.abspath(os.path.join(THIS_DIR, os.pardir, 'resources'))
)

import generate_coverage_metadata_for_javascript as generator  # noqa: E402
import repository_util  # noqa: E402


class GenerateCoverageMetadataForJavaScriptTest(unittest.TestCase):
  MOCK_LCOV_DATA = [
    "TN:",
    "SF:mydir/myfile1.js",
    "DA:1,0",
    "DA:2,0",
    "DA:3,4",
    "DA:4,4",
    "DA:5,4",
    "end_of_record",
    "TN:",
    "SF:mydir/myfile2.js",
    "DA:1,0",
    "DA:2,0",
    "DA:3,0",
    "DA:4,0",
    "DA:5,0",
    "end_of_record",
  ]

  MOCK_LINE_COLUMN_FORMAT_OUTPUT = (
    # Covered lines
    [
      {'count': 3, 'last': 3, 'first': 1},
      {'count': 1, 'last': 4, 'first': 4},
      {'count': 2, 'last': 6, 'first': 5},
      {'count': 0, 'first': 7, 'last': 7},
      {'count': 2, 'last': 9, 'first': 8},
      {'count': 3, 'last': 10, 'first': 10},
      {'count': 1, 'last': 11, 'first': 11},
    ],
    # Uncovered blocks
    [
      {'ranges': [{'last': 18, 'first': 16}], 'line': 6},
      {'ranges': [{'last': 17, 'first': 0}], 'line': 7},
      {'ranges': [{'last': 3, 'first': 0}], 'line': 8},
    ],
  )

  FILE_REVISIONS = {
    '//mydir/myfile1.js': ('hash1', 1234),
    '//mydir/myfile2.js': ('hash1', 1234),
  }

  COMPONENT_MAPPING = {'mydir': 'Test>Component'}

  @mock.patch.object(repository_util, 'AddGitRevisionsToCoverageFilesMetadata')
  @mock.patch.object(generator, '_get_raw_coverage_data')
  def test_generate_json_coverage_metadata(
    self, mock_get_raw_coverage_data, mock_add_get_revisions
  ):
    self.maxDiff = None
    mock_get_raw_coverage_data.return_value = self.MOCK_LCOV_DATA

    mock_add_get_revisions.return_value = self.FILE_REVISIONS

    expected_output = {
      'files': [
        {
          'path': '//mydir/myfile1.js',
          'lines': [
            {'first': 1, 'last': 2, 'count': 0},
            {'first': 3, 'last': 5, 'count': 4},
          ],
          'summaries': [{'name': 'line', 'total': 5, 'covered': 3}],
        },
        {
          'path': '//mydir/myfile2.js',
          'lines': [{'first': 1, 'last': 5, 'count': 0}],
          'summaries': [{'name': 'line', 'total': 5, 'covered': 0}],
        },
      ],
      'dirs': [
        {
          'dirs': [],
          'path': '//mydir/',
          'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
          'files': [
            {
              'path': '//mydir/myfile1.js',
              'name': 'myfile1.js',
              'summaries': [{'covered': 3, 'total': 5, 'name': 'line'}],
            },
            {
              'path': '//mydir/myfile2.js',
              'name': 'myfile2.js',
              'summaries': [{'covered': 0, 'total': 5, 'name': 'line'}],
            },
          ],
        },
        {
          'dirs': [
            {
              'path': '//mydir/',
              'name': 'mydir/',
              'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
            }
          ],
          'path': '//',
          'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
          'files': [],
        },
      ],
      'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
      'components': [
        {
          'dirs': [
            {
              'path': '//mydir/',
              'name': 'mydir/',
              'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
            }
          ],
          'path': 'Test>Component',
          'summaries': [{'covered': 3, 'total': 10, 'name': 'line'}],
        }
      ],
    }

    actual_output = generator.generate_json_coverage_metadata(
      'coverage_dir', 'path_to_src', self.COMPONENT_MAPPING
    )
    self.assertDictEqual(expected_output, actual_output)

  def test_to_compressed_file_record_with_diff_mapping(self):
    diff_mapping = {
      'mydir/myfile1.js': {
        '2': [10, 'A line added by the patch.'],
        '3': [11, 'Another added line.'],
        '5': [12, 'One more line.'],
      }
    }

    records = generator._to_compressed_file_record(
      self.MOCK_LCOV_DATA, ['mydir/myfile1.js'], diff_mapping
    )

    expected_record = {
      'path': '//mydir/myfile1.js',
      'summaries': [
        {
          'covered': 2,
          'name': 'line',
          'total': 3,
        }
      ],
      'lines': [
        {
          'first': 10,
          'last': 10,
          'count': 0,
        },
        {
          'first': 11,
          'last': 12,
          'count': 4,
        },
      ],
    }

    self.maxDiff = None
    self.assertEqual(len(records), 1)
    self.assertDictEqual(expected_record, records[0])

  def test_to_compressed_file_record_skips_empty_files(self):
    lcov_data = [
      'TN:',
      'SF:mydir/__init__.py',
      'FNF:0',
      'FNH:0',
      'LF:0',
      'LH:0',
      'BRF:0',
      'BRH:0',
      'end_of_record',
      'TN:',
      'SF:mydir/myfile1.py',
      'DA:1,2',
      'end_of_record',
    ]

    records = generator._to_compressed_file_record(lcov_data)

    expected_record = {
      'path': '//mydir/myfile1.py',
      'summaries': [{'covered': 1, 'name': 'line', 'total': 1}],
      'lines': [{'first': 1, 'last': 1, 'count': 2}],
    }
    self.assertEqual([expected_record], records)

  def test_to_compressed_file_record_preserves_sf_prefix_and_skips_line_zero(
    self,
  ):
    lcov_data = [
      'TN:',
      'SF:Setup.py',
      'DA:0,1',
      'DA:1,3',
      'end_of_record',
    ]

    records = generator._to_compressed_file_record(lcov_data)

    expected_record = {
      'path': '//Setup.py',
      'summaries': [{'covered': 1, 'name': 'line', 'total': 1}],
      'lines': [{'first': 1, 'last': 1, 'count': 3}],
    }
    self.assertEqual([expected_record], records)

  def _run_per_cl_main(self, tmpdir, lcov_path, source_file, diff_mapping=None):
    diff_mapping_path = os.path.join(tmpdir, 'diff_mapping.json')
    with open(diff_mapping_path, 'w') as f:
      json.dump(diff_mapping or {}, f)
    output_dir = os.path.join(tmpdir, 'out')
    os.makedirs(output_dir, exist_ok=True)
    json_out = os.path.join(tmpdir, 'status.json')
    rc = generator.main(
      [
        '--src-path',
        tmpdir,
        '--output-dir',
        output_dir,
        '--lcov-file',
        lcov_path,
        '--diff-mapping-path',
        diff_mapping_path,
        '--json-output',
        json_out,
        '--source-files',
        source_file,
      ]
    )
    with open(json_out) as f:
      return rc, output_dir, json.load(f)

  @mock.patch.object(repository_util, 'AddGitRevisionsToCoverageFilesMetadata')
  def test_per_cl_lcov_file_skips_git_revisions_and_writes_json_output(
    self, mock_add_git_revisions
  ):
    with tempfile.TemporaryDirectory() as tmpdir:
      lcov_path = os.path.join(tmpdir, 'custom_report.lcov')
      with open(lcov_path, 'w') as f:
        f.write('TN:\nSF:crossbench/cli.py\nDA:0,1\nDA:5,2\nend_of_record\n')
      rc, output_dir, status = self._run_per_cl_main(
        tmpdir,
        lcov_path,
        'crossbench/cli.py',
        diff_mapping={'crossbench/cli.py': {'5': [12, 'run()']}},
      )
      self.assertEqual(rc, 0)
      mock_add_git_revisions.assert_not_called()
      self.assertTrue(os.path.isfile(os.path.join(output_dir, 'all.json.gz')))
      self.assertEqual({'generated': True}, status)

  def test_per_cl_missing_or_empty_lcov_exits_cleanly(self):
    with tempfile.TemporaryDirectory() as tmpdir:
      # Missing LCOV file in per-CL mode exits 0 with generated=False.
      rc, output_dir, status = self._run_per_cl_main(
        tmpdir, os.path.join(tmpdir, 'missing.lcov'), 'crossbench/deleted.py'
      )
      self.assertEqual(rc, 0)
      self.assertFalse(os.path.exists(os.path.join(output_dir, 'all.json.gz')))
      self.assertEqual({'generated': False}, status)

      # Present LCOV file without coverage for modified files also exits 0.
      lcov_path = os.path.join(tmpdir, 'present.lcov')
      with open(lcov_path, 'w') as f:
        f.write('TN:\nSF:crossbench/other.py\nDA:1,1\nend_of_record\n')
      rc, _, status = self._run_per_cl_main(
        tmpdir, lcov_path, 'crossbench/deleted.py'
      )
      self.assertEqual(rc, 0)
      self.assertEqual({'generated': False}, status)

  def test_per_cl_empty_lcov_without_json_output_raises(self):
    with tempfile.TemporaryDirectory() as tmpdir:
      lcov_path = os.path.join(tmpdir, 'lcov.info')
      with open(lcov_path, 'w') as f:
        f.write('TN:\nSF:crossbench/other.py\nDA:1,1\nend_of_record\n')
      diff_mapping_path = os.path.join(tmpdir, 'diff_mapping.json')
      with open(diff_mapping_path, 'w') as f:
        json.dump({}, f)
      output_dir = os.path.join(tmpdir, 'out')
      os.makedirs(output_dir)

      with self.assertRaisesRegex(Exception, 'No coverage data'):
        generator.main(
          [
            '--src-path',
            tmpdir,
            '--output-dir',
            output_dir,
            '--coverage-dir',
            tmpdir,
            '--diff-mapping-path',
            diff_mapping_path,
            '--source-files',
            'crossbench/deleted.py',
          ]
        )


if __name__ == '__main__':
  unittest.main()
