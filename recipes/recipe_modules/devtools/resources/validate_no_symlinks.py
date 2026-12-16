#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Fails if a directory tree contains symlinks or non-regular entries."""

from __future__ import annotations

import os
import stat
import sys


def validate_no_symlinks(root):
  """Returns non-regular paths found at or under |root|."""
  invalid = []
  try:
    root_mode = os.lstat(root).st_mode
  except OSError as e:
    return [f'{root} ({e})']

  if not stat.S_ISDIR(root_mode):
    return [root]

  for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
    for name in list(dirnames) + filenames:
      path = os.path.join(dirpath, name)
      mode = os.lstat(path).st_mode
      if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
        continue
      invalid.append(path)
      if name in dirnames:
        dirnames.remove(name)

  return invalid


def main(argv):
  if len(argv) != 2:
    sys.stderr.write(f'Usage: {argv[0]} <directory>\n')
    return 2

  invalid = validate_no_symlinks(argv[1])
  if invalid:
    for path in invalid:
      sys.stderr.write(f'Non-regular entry rejected: {path}\n')
    return 1

  return 0


if __name__ == '__main__':
  sys.exit(main(sys.argv))
