#!/usr/bin/env vpython3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

THIS_DIR = os.path.dirname(__file__)
RESOURCES_DIR = os.path.abspath(os.path.join(THIS_DIR, '..', 'resources'))
sys.path.insert(0, RESOURCES_DIR)
import validate_no_symlinks  # noqa: E402


class ValidateNoSymlinksTest(unittest.TestCase):
  def setUp(self):
    super().setUp()
    self.temp_dir = tempfile.mkdtemp()

  def tearDown(self):
    shutil.rmtree(self.temp_dir)
    super().tearDown()

  def test_allows_regular_files_and_dirs(self):
    root = os.path.join(self.temp_dir, 'root')
    nested = os.path.join(root, 'nested')
    os.makedirs(nested)
    with open(os.path.join(nested, 'data.json'), 'w') as f:
      f.write('{}')

    self.assertEqual([], validate_no_symlinks.validate_no_symlinks(root))
    self.assertEqual(0, validate_no_symlinks.main(['script', root]))

  def test_rejects_symlinks(self):
    outside = os.path.join(self.temp_dir, 'outside')
    os.makedirs(outside)
    outside_file = os.path.join(outside, 'secret.txt')
    with open(outside_file, 'w') as f:
      f.write('secret')

    root = os.path.join(self.temp_dir, 'root')
    os.makedirs(root)
    file_link = os.path.join(root, 'file_link')
    dir_link = os.path.join(root, 'dir_link')
    broken_link = os.path.join(root, 'broken_link')
    os.symlink(outside_file, file_link)
    os.symlink(outside, dir_link)
    os.symlink(os.path.join(self.temp_dir, 'missing'), broken_link)

    invalid = validate_no_symlinks.validate_no_symlinks(root)
    self.assertEqual(
      sorted([file_link, dir_link, broken_link]), sorted(invalid)
    )
    self.assertEqual(1, validate_no_symlinks.main(['script', root]))

  def test_rejects_symlink_root(self):
    outside = os.path.join(self.temp_dir, 'outside')
    os.makedirs(outside)
    root_link = os.path.join(self.temp_dir, 'root_link')
    os.symlink(outside, root_link)

    self.assertEqual(
      [root_link], validate_no_symlinks.validate_no_symlinks(root_link)
    )
    self.assertEqual(1, validate_no_symlinks.main(['script', root_link]))


if __name__ == '__main__':
  unittest.main()
