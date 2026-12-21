# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for skipping selected instances with missing credentials or prerequisites."""

import io
import os
import tempfile
import time
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.auth.errors import AuthError
from omcp.auth.formats import HostedToken, dump_hosted_token
from omcp.auth.store import write_secret_file
from omcp.catalog import load_catalog_text
from omcp.runtime.enable import enable_selected
from tests import django_setup

django_setup.configure_django()


def _probe_catalog() -> str:
    return """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""


@tag('omcp')
class TestRuntimeEnable(OTestCase):
    """``enable_selected`` skips only instances that cannot start."""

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
        os.environ.pop('CLICKUP_ACCESS_TOKEN', None)
        os.environ.pop('SENTRY_ACCESS_TOKEN', None)
        os.environ.pop('OMCP_HOST_UID', None)
        os.environ.pop('OMCP_HOST_GID', None)
        os.environ.pop('MCP_SERVERS', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

    def _enable(self, yaml_text: str, *, refresh_hosted: bool = False) -> tuple[list[str], list[str], str]:
        """Return enabled names, skipped names, and captured stderr from one catalog."""
        catalog = load_catalog_text(yaml_text)
        servers = [catalog.servers[name] for name in catalog.profiles['default']]
        buf = io.StringIO()
        with redirect_stderr(buf):
            result = enable_selected(
                servers,
                config_home=self.config_home,
                home=self.isolated_home,
                refresh_hosted=refresh_hosted,
            )
        enabled = [item.name for item in result.enabled]
        skipped = list(result.skipped)
        return enabled, skipped, buf.getvalue()

    def test_probe_starts_without_credentials(self) -> None:
        """Generic probe is enabled with no credential files."""
        enabled, skipped, _stderr = self._enable(_probe_catalog())
        self.assertEqual(enabled, ['probe'])
        self.assertEqual(skipped, [])

    def test_missing_token_file_skips_only_that_instance(self) -> None:
        """Missing Grafana token file skips Grafana and leaves probe enabled."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - probe
    - grafana
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(enabled, ['probe'])
        self.assertEqual(skipped, ['grafana'])
        self.assertIn('grafana', stderr)

    def test_clickup_env_token_does_not_enable_missing_file(self) -> None:
        """Process env tokens do not enable token-file instances."""
        os.environ['CLICKUP_ACCESS_TOKEN'] = 'fixture-token'
        text = """\
servers:
  clickup:
    type: clickup
    port: 9192
    workspace_id: '1'
profiles:
  default:
    - clickup
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(enabled, [])
        self.assertEqual(skipped, ['clickup'])
        self.assertIn('clickup', stderr)

    def test_missing_google_grant_skips_gmail_user(self) -> None:
        """Gmail user identity is skipped when the grant file is absent."""
        text = """\
servers:
  gmail:
    type: gmail
    port: 9193
    identity: user
profiles:
  default:
    - gmail
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['gmail'])
        self.assertIn('gmail', stderr)
        self.assertEqual(enabled, [])

    def test_invalid_google_grant_skips_gmail_user(self) -> None:
        """Invalid Gmail grant JSON skips that instance."""
        text = """\
servers:
  gmail:
    type: gmail
    port: 9193
    identity: user
profiles:
  default:
    - gmail
"""
        cred = self.config_home / 'credentials' / 'gmail'
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text('{}', encoding='utf-8')
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['gmail'])
        self.assertIn('gmail', stderr)
        self.assertEqual(enabled, [])

    def test_missing_dropbox_grant_skips_dropbox(self) -> None:
        """Dropbox is skipped when the grant file is missing."""
        text = """\
servers:
  dropbox:
    type: dropbox
    port: 9194
profiles:
  default:
    - dropbox
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['dropbox'])
        self.assertIn('dropbox', stderr)
        self.assertEqual(enabled, [])

    def test_missing_hosted_token_skips_attio(self) -> None:
        """Hosted Attio is skipped when the oauth token file is absent."""
        text = """\
servers:
  attio:
    type: attio
    port: 9195
profiles:
  default:
    - attio
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['attio'])
        self.assertIn('attio', stderr)
        self.assertEqual(enabled, [])

    def test_missing_obsidian_vault_skips_obsidian(self) -> None:
        """Obsidian is skipped when the vault path is not a directory."""
        vault = self.isolated_home / 'not-a-vault'
        vault.write_text('x', encoding='utf-8')
        text = f"""\
servers:
  obsidian:
    type: obsidian
    port: 9200
    vault: {vault}
profiles:
  default:
    - obsidian
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['obsidian'])
        self.assertIn('obsidian', stderr)
        self.assertEqual(enabled, [])

    def test_missing_kubeconfig_skips_kubernetes_and_helm(self) -> None:
        """Kubernetes and Helm skip when ``$HOME/.kube/config`` is absent."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  kubernetes:
    type: kubernetes
    port: 9271
  helm:
    type: helm
    port: 9188
profiles:
  default:
    - probe
    - kubernetes
    - helm
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(enabled, ['probe'])
        self.assertEqual(skipped, ['kubernetes', 'helm'])
        self.assertIn('kubernetes', stderr)
        self.assertIn('helm', stderr)

    def test_atlassian_token_file_with_three_lines_skips(self) -> None:
        """Static Atlassian token files allow one or two non-empty lines only."""
        token_path = self.config_home / 'credentials' / 'atlassian'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text('one\ntwo\nthree\n', encoding='utf-8')
        text = """\
servers:
  atlassian:
    type: atlassian
    port: 9209
    token_file: credentials/atlassian
profiles:
  default:
    - atlassian
"""
        enabled, skipped, stderr = self._enable(text)
        self.assertEqual(skipped, ['atlassian'])
        self.assertIn('atlassian', stderr)
        self.assertEqual(enabled, [])

    def test_hosted_near_expiry_refreshes_before_enable(self) -> None:
        """Near-expiry hosted tokens refresh when ``refresh_hosted`` is true."""
        token_path = self.config_home / 'oauth' / 'attio.json'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        expires_at = int(time.time()) + 10
        token = HostedToken(
            access_token='tokold1',
            refresh_token='rtfix01',
            expires_at=expires_at,
            token_endpoint='https://auth.example.test/token',
            client_id='client-id',
            client_secret='secfix1',
        )
        write_secret_file(token_path, dump_hosted_token(token))
        before = token_path.read_text(encoding='utf-8')
        text = """\
servers:
  attio:
    type: attio
    port: 9195
profiles:
  default:
    - attio
"""
        with patch('omcp.auth.login._post_form') as post_form:
            post_form.return_value = {
                'access_token': 'toknew1',
                'expires_in': 3600,
            }
            enabled, skipped, _stderr = self._enable(text, refresh_hosted=True)
        self.assertEqual(enabled, ['attio'])
        self.assertEqual(skipped, [])
        after = token_path.read_text(encoding='utf-8')
        self.assertNotEqual(before, after)
        self.assertIn('toknew1', after)

    def test_hosted_refresh_failure_stays_enabled_when_access_token_remains_valid(self) -> None:
        """Failed refresh keeps the instance when the current access token is still usable."""
        token_path = self.config_home / 'oauth' / 'attio.json'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        expires_at = int(time.time()) + 20
        hosted = HostedToken(
            access_token='tokold2',
            refresh_token='rtfix01',
            expires_at=expires_at,
            token_endpoint='https://auth.example.test/oauth',
            client_id='client-id',
        )
        write_secret_file(token_path, dump_hosted_token(hosted))
        text = """\
servers:
  attio:
    type: attio
    port: 9195
profiles:
  default:
    - attio
"""
        with patch('omcp.auth.login._post_form', side_effect=AuthError('refresh failed')):
            enabled, skipped, _stderr = self._enable(text, refresh_hosted=True)
        self.assertEqual(enabled, ['attio'])
        self.assertEqual(skipped, [])

    def test_hosted_refresh_failure_skips_when_no_usable_token_remains(self) -> None:
        """Failed refresh skips the instance when no usable access token remains."""
        token_path = self.config_home / 'oauth' / 'attio.json'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        expires_at = int(time.time()) - 60
        token = HostedToken(
            access_token='tokexp1',
            refresh_token='rtfix01',
            expires_at=expires_at,
            token_endpoint='https://auth.example.test/token',
            client_id='client-id',
        )
        write_secret_file(token_path, dump_hosted_token(token))
        text = """\
servers:
  attio:
    type: attio
    port: 9195
profiles:
  default:
    - attio
"""
        with patch('omcp.auth.login._post_form', side_effect=AuthError('refresh failed')):
            enabled, skipped, stderr = self._enable(text, refresh_hosted=True)
        self.assertEqual(enabled, [])
        self.assertEqual(skipped, ['attio'])
        self.assertIn('attio', stderr)
