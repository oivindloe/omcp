# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next config and state home resolution."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.paths import PathConfigError, config_home, state_home  # noqa: E402


@tag('omcp')
class TestOmcpNextPaths(OTestCase):
    """XDG-aware ``config_home`` and ``state_home`` without creating directories."""

    isolated_home: Path

    def setUp(self) -> None:
        super().setUp()
        tmp_home = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp_home.cleanup)
        self.isolated_home = Path(tmp_home.name)
        self._saved_environ = os.environ.copy()
        os.environ['HOME'] = str(self.isolated_home)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('XDG_CACHE_HOME', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

    def test_homes_default_from_home(self) -> None:
        """Default homes derive from ``HOME`` when XDG variables are unset."""
        expected_config = (self.isolated_home / '.config' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / '.local' / 'state' / 'omcp-next').resolve()
        self.assertEqual(config_home(), expected_config)
        self.assertEqual(state_home(), expected_state)
        self.assertFalse(expected_config.exists())
        self.assertFalse(expected_state.exists())

    def test_xdg_config_and_state_overrides(self) -> None:
        """Absolute XDG bases override the ``HOME`` defaults."""
        xdg_config = self.isolated_home / 'cfg-override'
        xdg_state = self.isolated_home / 'state-override'
        os.environ['XDG_CONFIG_HOME'] = str(xdg_config)
        os.environ['XDG_STATE_HOME'] = str(xdg_state)
        self.assertEqual(config_home(), (xdg_config / 'omcp-next').resolve())
        self.assertEqual(state_home(), (xdg_state / 'omcp-next').resolve())

    def test_empty_xdg_values_count_as_unset(self) -> None:
        """Empty XDG values are treated as unset."""
        os.environ['XDG_CONFIG_HOME'] = ''
        os.environ['XDG_STATE_HOME'] = ''
        expected_config = (self.isolated_home / '.config' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / '.local' / 'state' / 'omcp-next').resolve()
        self.assertEqual(config_home(), expected_config)
        self.assertEqual(state_home(), expected_state)

    def test_relative_xdg_config_home_raises(self) -> None:
        """A relative ``XDG_CONFIG_HOME`` raises ``PathConfigError``."""
        os.environ['XDG_CONFIG_HOME'] = 'relative-config'
        with self.assertRaises(PathConfigError):
            config_home()

    def test_relative_xdg_state_home_raises(self) -> None:
        """A relative ``XDG_STATE_HOME`` raises ``PathConfigError``."""
        os.environ['XDG_STATE_HOME'] = 'relative-state'
        with self.assertRaises(PathConfigError):
            state_home()

    def test_missing_home_raises(self) -> None:
        """Unset ``HOME`` raises ``PathConfigError`` for config home."""
        os.environ.pop('HOME', None)
        with self.assertRaises(PathConfigError):
            config_home()

    def test_empty_home_raises(self) -> None:
        """Empty ``HOME`` raises ``PathConfigError`` for state home."""
        os.environ['HOME'] = ''
        with self.assertRaises(PathConfigError):
            state_home()

    def test_darwin_homes_default_from_home(self) -> None:
        """Darwin defaults use Apple Library paths when XDG variables are unset."""
        expected_config = (self.isolated_home / 'Library' / 'Application Support' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / 'Library' / 'Caches' / 'omcp-next').resolve()
        with patch.object(sys, 'platform', 'darwin'):
            self.assertEqual(config_home(), expected_config)
            self.assertEqual(state_home(), expected_state)
        self.assertFalse(expected_config.exists())
        self.assertFalse(expected_state.exists())

    def test_darwin_xdg_config_and_state_overrides(self) -> None:
        """Absolute XDG bases override Darwin defaults."""
        xdg_config = self.isolated_home / 'cfg-override'
        xdg_state = self.isolated_home / 'state-override'
        os.environ['XDG_CONFIG_HOME'] = str(xdg_config)
        os.environ['XDG_STATE_HOME'] = str(xdg_state)
        with patch.object(sys, 'platform', 'darwin'):
            self.assertEqual(config_home(), (xdg_config / 'omcp-next').resolve())
            self.assertEqual(state_home(), (xdg_state / 'omcp-next').resolve())

    def test_darwin_empty_xdg_values_use_apple_defaults(self) -> None:
        """Empty XDG values fall back to Apple defaults on Darwin."""
        os.environ['XDG_CONFIG_HOME'] = ''
        os.environ['XDG_STATE_HOME'] = ''
        expected_config = (self.isolated_home / 'Library' / 'Application Support' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / 'Library' / 'Caches' / 'omcp-next').resolve()
        with patch.object(sys, 'platform', 'darwin'):
            self.assertEqual(config_home(), expected_config)
            self.assertEqual(state_home(), expected_state)

    def test_darwin_relative_xdg_config_home_raises(self) -> None:
        """A relative ``XDG_CONFIG_HOME`` raises on Darwin."""
        os.environ['XDG_CONFIG_HOME'] = 'relative-config'
        with patch.object(sys, 'platform', 'darwin'):
            with self.assertRaises(PathConfigError):
                config_home()

    def test_darwin_relative_xdg_state_home_raises(self) -> None:
        """A relative ``XDG_STATE_HOME`` raises on Darwin."""
        os.environ['XDG_STATE_HOME'] = 'relative-state'
        with patch.object(sys, 'platform', 'darwin'):
            with self.assertRaises(PathConfigError):
                state_home()

    def test_darwin_xdg_cache_home_does_not_change_state_home(self) -> None:
        """``XDG_CACHE_HOME`` does not replace the Darwin state base."""
        cache_override = self.isolated_home / 'cache-override'
        os.environ['XDG_CACHE_HOME'] = str(cache_override)
        expected_state = (self.isolated_home / 'Library' / 'Caches' / 'omcp-next').resolve()
        with patch.object(sys, 'platform', 'darwin'):
            self.assertEqual(state_home(), expected_state)
