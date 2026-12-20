# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next catalog auth kind classification."""

import os
import tempfile
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.errors import AuthError  # noqa: E402
from omcp.auth.kinds import AuthBinding, AuthKind, classify_instance  # noqa: E402
from omcp.catalog import load_catalog_text  # noqa: E402


def _catalog_yaml(*server_blocks: str) -> str:
    """Build minimal catalog YAML with one profile listing every server."""
    names: list[str] = []
    servers_text = ''
    for block in server_blocks:
        lines = block.splitlines()
        first = lines[0]
        name = first.split(':', 1)[0].strip()
        names.append(name)
        servers_text += block.rstrip() + '\n'
    profile_members = '\n'.join(f'    - {n}' for n in names)
    return (
        'servers:\n'
        f'{servers_text}'
        'profiles:\n'
        '  default:\n'
        f'{profile_members}\n'
        '  other:\n'
        f'{profile_members}\n'
    )


@tag('omcp')
class TestOmcpAuthKinds(OTestCase):
    """Classify catalog instances into public auth kinds."""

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

    def _classify_first(self, yaml_text: str) -> AuthBinding:
        """Load a one-server fixture and classify that instance."""
        catalog = load_catalog_text(yaml_text)
        server = next(iter(catalog.servers.values()))
        return classify_instance(
            server,
            config_home=self.config_home,
            home=self.isolated_home,
        )

    def test_probe_and_obsidian_have_no_auth(self) -> None:
        """Probe and obsidian instances require no credentials."""
        for block in (
            """\
  probe:
    type: probe
    port: 9298
""",
            """\
  obsidian:
    type: obsidian
    port: 9191
""",
        ):
            binding = self._classify_first(_catalog_yaml(block))
            self.assertEqual(binding.kind, AuthKind.NONE)
            self.assertFalse(binding.login)
            self.assertIsNone(binding.credential_path)

    def test_grafana_defaults_to_token_file_path(self) -> None:
        """Grafana without token_file binds the default credential path."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.TOKEN_FILE)
        self.assertFalse(binding.login)
        expected = (self.config_home / 'credentials' / 'grafana').resolve()
        self.assertEqual(binding.credential_path, expected)

    def test_gmail_user_identity_is_login_capable(self) -> None:
        """Gmail with user identity is user OAuth backed by the google app."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  gmail:
    type: gmail
    port: 9192
    identity: user
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.USER_OAUTH)
        self.assertTrue(binding.login)
        self.assertEqual(binding.app_name, 'google')

    def test_googledrive_service_account_is_not_login(self) -> None:
        """Google Drive with service_account identity is not login-capable."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  googledrive:
    type: googledrive
    port: 9193
    identity: service_account
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.SERVICE_ACCOUNT)
        self.assertFalse(binding.login)

    def test_google_row_without_identity_raises(self) -> None:
        """Gmail rows must declare identity during auth classification."""
        with self.assertRaises(AuthError):
            self._classify_first(
                _catalog_yaml(
                    """\
  gmail:
    type: gmail
    port: 9192
""",
                ),
            )

    def test_user_identity_on_googlesheets_raises(self) -> None:
        """Sheets-type Google servers cannot use user identity."""
        with self.assertRaises(AuthError):
            self._classify_first(
                _catalog_yaml(
                    """\
  googlesheets:
    type: googlesheets
    port: 9194
    identity: user
""",
                ),
            )

    def test_atlassian_token_file_skips_hosted_login(self) -> None:
        """A non-empty Atlassian token_file uses token-file auth, not hosted OAuth."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  atlassian:
    type: atlassian
    port: 9195
    token_file: creds/atlassian.token
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.TOKEN_FILE)
        self.assertFalse(binding.login)
        expected = (self.config_home / 'creds' / 'atlassian.token').resolve()
        self.assertEqual(binding.credential_path, expected)

    def test_hosted_blank_oauth_app_leaves_app_client_unset(self) -> None:
        """Whitespace oauth_app is omitted so hosted login may use a public client."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  atlassian:
    type: atlassian
    port: 9195
    oauth_app: ""
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.HOSTED_OAUTH)
        self.assertIsNone(binding.app_client_path)

    def test_atlassian_blank_token_file_is_hosted_oauth(self) -> None:
        """Atlassian without token_file is hosted OAuth with the type default URL."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  atlassian:
    type: atlassian
    port: 9195
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.HOSTED_OAUTH)
        self.assertTrue(binding.login)
        self.assertEqual(binding.upstream_url, 'https://mcp.atlassian.com/v2/mcp')
        hosted = (self.config_home / 'oauth' / 'atlassian.json').resolve()
        self.assertEqual(binding.credential_path, hosted)

    def test_oauth_type_requires_http_url(self) -> None:
        """OAuth product rows need an http(s) url; a valid url classifies as hosted OAuth."""
        with self.assertRaises(AuthError):
            self._classify_first(
                _catalog_yaml(
                    """\
  fpa-circuit:
    type: oauth
    port: 9196
""",
                ),
            )
        binding = self._classify_first(
            _catalog_yaml(
                """\
  fpa-circuit:
    type: oauth
    port: 9196
    url: https://mcp.example.test/mcp
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.HOSTED_OAUTH)
        self.assertEqual(binding.upstream_url, 'https://mcp.example.test/mcp')

    def test_unknown_type_stays_classifiable(self) -> None:
        """Unknown server types classify as unknown without raising."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  custom-mcp:
    type: custom-mcp
    port: 9197
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.UNKNOWN)
        self.assertFalse(binding.login)

    def test_dropbox_uses_dropbox_app_client(self) -> None:
        """Dropbox is user OAuth with the dropbox app client default."""
        binding = self._classify_first(
            _catalog_yaml(
                """\
  dropbox:
    type: dropbox
    port: 9198
""",
            ),
        )
        self.assertEqual(binding.kind, AuthKind.USER_OAUTH)
        self.assertTrue(binding.login)
        self.assertEqual(binding.app_name, 'dropbox')
