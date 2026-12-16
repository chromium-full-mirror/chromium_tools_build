# Copyright 2014 The Chromium Authors. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

from __future__ import annotations

import contextlib

from recipe_engine import recipe_api
from recipe_engine.config_types import Path

from . import builders as libyuv_builders


# Builders that don't use remote compile service.
_LOCAL_COMPILE_BUILDERS = [
  'Win32 Debug',
  'Win32 Release',
  'Win64 Debug',
  'Win64 Release',
  'win',
  'win_rel',
  'win_x64_rel',
]


class LibyuvApi(recipe_api.RecipeApi):
  def __init__(self, **kwargs):
    super().__init__(**kwargs)
    self.bot_config = None
    self.bot_type = None
    self.buildername = None

  def apply_bot_config(self, builder_id, builder_config):
    self.bot_config = libyuv_builders.BUILDERS_DB.builders_by_group[
      builder_id.group
    ][builder_id.builder]
    self.bot_type = self.bot_config.bot_type
    self.buildername = builder_id.builder
    self.m.chromium_tests.configure_build(builder_config)
    if self.m.tryserver.is_tryserver:
      self.m.chromium.apply_config('trybot_flavor')

  @property
  def should_use_remoteexec(self):
    return self.buildername not in _LOCAL_COMPILE_BUILDERS

  @property
  def should_test(self):
    return self.bot_type == 'builder_tester'

  def checkout(self):
    with self.m.context(cwd=self.m.chromium_checkout.default_checkout_dir):
      update_result = self.m.bot_update.ensure_checkout()
      self.m.chromium_checkout.set_paths_from_update_result(update_result)
    return update_result

  @contextlib.contextmanager
  def ensure_sdk(self):
    if self.bot_config.ensure_sdk:
      with self.m.osx_sdk(self.bot_config.ensure_sdk):
        yield
    else:
      yield

  def _run_android_unittest(self, source_dir: Path, build_dir: Path):
    with self.m.context(env=self.m.chromium.get_env(source_dir)):
      with self.m.chromium_android.handle_exit_codes():
        self.m.step(
          'libyuv_unittest',
          [
            build_dir / 'bin/run_libyuv_unittest',
            '--denylist-file',
            self.m.chromium_android.denylist_file(source_dir),
            '--verbose',
            '--adb-path',
            self.m.chromium_android.adb_path(source_dir),
          ],
        )

  def runtests(self, build_dir: Path):
    """Add a suite of test steps."""
    with self.m.context(cwd=self.m.chromium_checkout.checkout_dir):
      with self.m.defer.context() as defer:
        if self.m.chromium.c.TARGET_PLATFORM == 'android':
          source_dir = self.m.chromium_checkout.source_dir

          # Below code is a copy of chromium_android.common_tests_setup_steps
          # without some steps that are failing or flayky in libyuv.
          defer(self.m.chromium_android.create_adb_symlink, source_dir)
          defer(self.m.chromium_android.spawn_logcat_monitor, source_dir)
          defer(self.m.chromium_android.spawn_device_monitor, source_dir)
          defer(self.m.chromium_android.authorize_adb_devices, source_dir)

          defer(self._run_android_unittest, source_dir, build_dir)
          defer(self.m.chromium_android.shutdown_device_monitor)
          defer(self.m.chromium_android.logcat_dump, source_dir, build_dir)
          defer(
            self.m.chromium_android.stack_tool_steps,
            source_dir,
            force_latest_version=True,
          )
        else:
          # Ignoring --no-sandbox because libyuv uses absl/flags which
          # raises an error when flags are unknown to the binary.
          # This is fine, since these tests are not sandbox aware, it is
          # just self.m.chromium.runtest that adds the flag.
          defer(
            self.m.chromium.runtest,
            self.m.chromium_checkout.checkout_dir,
            build_dir,
            'libyuv_unittest',
            args=['--undefok=no-sandbox'],
          )
