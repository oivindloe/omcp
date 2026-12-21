# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next auth credential path resolution."""

import os
import tempfile
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.paths import (  # noqa: E402
    default_app_client_path,
    default_credential_path,
    expand_catalog_path,
    hosted_token_path,
    resolve_app_client_path,
    resolve_credential_path,
)


@tag('omcp')
class TestOmcpAuthPaths(OTestCase):
    """Default and catalog-overridden credential paths without creating files."""

    isolated_home: Path
    config_home: Path

    def setUp(self) -> None:
        super().setUp()
        tmp_home = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp_home.cleanup)
        self.isolated_home = Path(tmp_home.name)
        self.config_home = self.isolated_home / 'omcp-config'
        self._saved_environ = os.environ.copy()
        os.environ['HOME'] = str(self.isolated_home)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('K' + 'NOX', None)
        os.environ.pop('MCP_GOOGLE_OAUTH_CLIENT_ID', None)
        os.environ.pop('MCP_GOOGLE_OAUTH_CLIENT_SECRET', None)
        os.environ.pop('MCP_DROPBOX_OAUTH_CLIENT_ID', None)
        os.environ.pop('MCP_DROPBOX_OAUTH_CLIENT_SECRET', None)
        os.environ.pop('CLICKUP_ACCESS_TOKEN', None)
        os.environ.pop('SENTRY_ACCESS_TOKEN', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

    def test_default_credential_app_and_hosted_paths(self) -> None:
        """Default paths sit under the config home and are not created."""
        cred = default_credential_path(self.config_home, 'grafana')
        app = default_app_client_path(self.config_home, 'google')
        hosted = hosted_token_path(self.config_home, 'attio')
        self.assertEqual(cred, (self.config_home / 'credentials' / 'grafana').resolve())
        self.assertEqual(app, (self.config_home / 'credentials' / 'apps' / 'google').resolve())
        self.assertEqual(hosted, (self.config_home / 'oauth' / 'attio.json').resolve())
        self.assertFalse(cred.exists())
        self.assertFalse(app.exists())
        self.assertFalse(hosted.exists())

    def test_expand_absolute_tilde_and_relative_catalog_paths(self) -> None:
        """Absolute, HOME, and config-home-relative catalog strings resolve as locked."""
        home = self.isolated_home
        cfg = self.config_home
        abs_path = expand_catalog_path('/tmp/abs-token', config_home=cfg, home=home)
        self.assertEqual(abs_path, Path('/tmp/abs-token').resolve())
        self.assertEqual(expand_catalog_path('~', config_home=cfg, home=home), home.resolve())
        self.assertEqual(
            expand_catalog_path('~/token', config_home=cfg, home=home),
            (home / 'token').resolve(),
        )
        self.assertEqual(
            expand_catalog_path('creds/grafana', config_home=cfg, home=home),
            (cfg / 'creds' / 'grafana').resolve(),
        )

    def test_blank_credential_pointer_uses_instance_default(self) -> None:
        """Omitted or blank credential pointers use the instance default path."""
        expected = default_credential_path(self.config_home, 'grafana')
        for pointer in (None, '', '  '):
            resolved = resolve_credential_path(
                pointer,
                config_home=self.config_home,
                home=self.isolated_home,
                instance='grafana',
            )
            self.assertEqual(resolved, expected)

    def test_oauth_app_short_name_and_path(self) -> None:
        """Short oauth_app names and path overrides resolve to the expected locations."""
        short = resolve_app_client_path(
            'google',
            config_home=self.config_home,
            home=self.isolated_home,
            default_app='google',
        )
        self.assertEqual(short, default_app_client_path(self.config_home, 'google'))
        home_client = resolve_app_client_path(
            '~/apps/google-client',
            config_home=self.config_home,
            home=self.isolated_home,
            default_app='google',
        )
        self.assertEqual(home_client, (self.isolated_home / 'apps' / 'google-client').resolve())
        rel_client = resolve_app_client_path(
            'apps/google',
            config_home=self.config_home,
            home=self.isolated_home,
            default_app='google',
        )
        self.assertEqual(rel_client, (self.config_home / 'apps' / 'google').resolve())

    def test_hosted_token_path_ignores_catalog_override(self) -> None:
        """Hosted token files always use the config-home oauth path."""
        pointer = str(self.config_home / 'credentials' / 'attio')
        resolve_credential_path(
            pointer,
            config_home=self.config_home,
            home=self.isolated_home,
            instance='attio',
        )
        hosted = hosted_token_path(self.config_home, 'attio')
        self.assertEqual(hosted, (self.config_home / 'oauth' / 'attio.json').resolve())

    def test_personal_style_absolute_override_outside_config_home(self) -> None:
        """An absolute credential path outside the config home is returned unchanged."""
        outside = self.isolated_home / 'secrets' / 'grafana-token'
        resolved = resolve_credential_path(
            str(outside),
            config_home=self.config_home,
            home=self.isolated_home,
            instance='grafana',
        )
        self.assertEqual(resolved, outside.resolve())
