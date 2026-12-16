# Copyright 2016 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

from RECIPE_MODULES.build.chromium_android import CONFIG_CTX


@CONFIG_CTX(includes=['base_config', 'use_devil_provision'])
def libyuv(c):
  # Explicitly set to None so logcat_dump streams to LogDog instead of falling
  # back to chromium_android's tombstoned 'chromium-android' default bucket.
  c.logcat_bucket = None
