# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next auth subcommands."""

import contextlib
import io
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import click
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.paths import CALLBACK_PORT  # noqa: E402
from omcp.catalog import user_catalog_path  # noqa: E402
from omcp.cli import cli  # noqa: E402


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
    return 'servers:\n' f'{servers_text}' 'profiles:\n' '  default:\n' f'{profile_members}\n'


@tag('omcp')
class TestOmcpNextAuthCommands(OTestCase):
    """Auth group and ``auth status`` contract."""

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

    @property
    def config_home(self) -> Path:
        """Default omcp-next config home for the isolated ``HOME``."""
        return self.isolated_home / '.config' / 'omcp-next'

    @property
    def state_home(self) -> Path:
        """Default omcp-next state home for the isolated ``HOME``."""
        return self.isolated_home / '.local' / 'state' / 'omcp-next'

    def _invoke(self, args: list[str]) -> tuple[int, str]:
        """Run the Click group and return exit code and captured stdout."""
        with self.captureStdout() as out:
            try:
                cli.main(args, standalone_mode=False)
                code = 0
            except SystemExit as exc:
                code = int(exc.code) if exc.code is not None else 0
            except click.ClickException as exc:
                code = exc.exit_code
        return code, out.getvalue()

    def _invoke_with_stderr(self, args: list[str]) -> tuple[int, str, str]:
        """Run the Click group and return exit code, stdout, and stderr."""
        stderr_buf = io.StringIO()
        with self.captureStdout() as out:
            with contextlib.redirect_stderr(stderr_buf):
                try:
                    cli.main(args, standalone_mode=False)
                    code = 0
                except SystemExit as exc:
                    code = int(exc.code) if exc.code is not None else 0
                except click.ClickException as exc:
                    code = exc.exit_code
        return code, out.getvalue(), stderr_buf.getvalue()

    def _mode(self, path: Path) -> int:
        """Return permission bits for an existing path."""
        return stat.S_IMODE(path.stat().st_mode)

    def _schedule_callback_for_auth_url(self, instance: str, auth_url: str) -> None:
        """Hit the local OAuth callback with ``state`` taken from an authorization URL."""
        query = parse_qs(urlsplit(auth_url).query)
        state = (query.get('state') or [''])[0]

        def _send() -> None:
            time.sleep(0.15)
            callback_url = (
                f'http://127.0.0.1:{CALLBACK_PORT}/auth/callback/{instance}' f'?code=fixture-auth-code&state={state}'
            )
            with urlopen(callback_url, timeout=3):
                pass

        threading.Thread(target=_send, daemon=True).start()

    def _write_catalog(self, yaml_text: str) -> None:
        """Write a catalog file under the isolated config home."""
        self.config_home.mkdir(parents=True, exist_ok=True)
        user_catalog_path(self.config_home).write_text(yaml_text, encoding='utf-8')

    def test_auth_without_subcommand_prints_help_and_exits_zero(self) -> None:
        """``auth`` with no subcommand prints help and exits zero."""
        code, out = self._invoke(['auth'])
        self.assertEqual(code, 0)
        self.assertIn('status', out)

    def test_unknown_auth_subcommand_exits_nonzero(self) -> None:
        """An unknown ``auth`` subcommand exits non-zero."""
        code, _out = self._invoke(['auth', 'not-a-command'])
        self.assertNotEqual(code, 0)

    def test_status_creates_generic_catalog_and_reports_probe_none(self) -> None:
        """``auth status`` bootstraps the catalog and reports probe with kind ``none``."""
        catalog_path = user_catalog_path(self.config_home)
        self.assertFalse(catalog_path.exists())
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('probe', out)
        self.assertIn('none', out)
        self.assertFalse((self.config_home / 'credentials').exists())
        self.assertFalse((self.config_home / 'oauth').exists())
        self.assertFalse(self.state_home.exists())

    def test_status_reports_missing_token_file_without_failing(self) -> None:
        """Missing Grafana token is ``missing`` but status still exits zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('grafana', out)
        self.assertIn('token_file', out)
        self.assertIn('missing', out)

    def test_auth_status_relative_xdg_config_home_exits_nonzero_without_traceback(self) -> None:
        """``auth status`` prints the same XDG path message as ``identity``."""
        os.environ['XDG_CONFIG_HOME'] = 'relative-config'
        code, _out, err = self._invoke_with_stderr(['auth', 'status'])
        self.assertEqual(code, 1)
        self.assertIn('XDG_CONFIG_HOME must be an absolute path', err)

    def test_auth_login_relative_xdg_config_home_exits_nonzero(self) -> None:
        """``auth login`` catches ``PathConfigError`` instead of traceback."""
        os.environ['XDG_CONFIG_HOME'] = 'relative-config'
        code, _out, err = self._invoke_with_stderr(['auth', 'login', 'any'])
        self.assertEqual(code, 1)
        self.assertIn('XDG_CONFIG_HOME must be an absolute path', err)

    def test_status_reports_hosted_expires_at_suffix(self) -> None:
        """Present hosted tokens append ``expires_at`` and the integer timestamp."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        token_path = self.config_home / 'oauth' / 'attio.json'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(
            json.dumps({'access_token': 'hosted-access', 'expires_at': 1893456000}) + '\n',
            encoding='utf-8',
        )
        code, out = self._invoke(['auth', 'status', 'attio'])
        self.assertEqual(code, 0)
        self.assertIn('expires_at', out)
        self.assertIn('1893456000', out)

    def test_status_reports_present_token_file(self) -> None:
        """A one-line token file is reported as ``present``."""
        self._write_catalog(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        token_path = self.config_home / 'credentials' / 'grafana'
        token_path.parent.mkdir(parents=True)
        token_path.write_text('grafana-token-value\n', encoding='utf-8')
        _code, out = self._invoke(['auth', 'status'])
        self.assertIn('present', out)

    def test_status_reports_invalid_google_grant_without_failing(self) -> None:
        """Invalid Gmail user grant is ``invalid`` but status exits zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        cred_path = self.config_home / 'credentials' / 'gmail-personal'
        cred_path.parent.mkdir(parents=True)
        cred_path.write_text('{}', encoding='utf-8')
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('gmail-personal', out)
        self.assertIn('user_oauth', out)
        self.assertIn('invalid', out)

    def test_status_reports_user_oauth_app_client_presence(self) -> None:
        """Gmail user status reports ``app_client`` presence."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        _code, out_missing = self._invoke(['auth', 'status'])
        self.assertIn('app_client', out_missing)
        self.assertIn('missing', out_missing)
        app_dir = self.config_home / 'credentials' / 'apps' / 'google'
        app_dir.mkdir(parents=True)
        app_dir.joinpath('client_id').write_text('cid', encoding='utf-8')
        app_dir.joinpath('client_secret').write_text('csec', encoding='utf-8')
        _code2, out_present = self._invoke(['auth', 'status'])
        self.assertIn('app_client', out_present)
        self.assertIn('present', out_present)

    def test_status_google_row_without_identity_exits_nonzero(self) -> None:
        """Gmail without ``identity`` makes ``auth status`` exit non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail:
    type: gmail
    port: 9181
""",
            ),
        )
        code, _out = self._invoke(['auth', 'status'])
        self.assertNotEqual(code, 0)

    def test_status_oauth_row_without_url_exits_nonzero(self) -> None:
        """Type ``oauth`` without ``url`` makes ``auth status`` exit non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  my-oauth:
    type: oauth
    port: 9175
""",
            ),
        )
        code, _out = self._invoke(['auth', 'status'])
        self.assertNotEqual(code, 0)

    def test_status_unknown_instance_exits_nonzero(self) -> None:
        """``auth status`` with an unknown instance name exits non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  probe:
    type: probe
    port: 9298
""",
            ),
        )
        code, _out = self._invoke(['auth', 'status', 'missing'])
        self.assertNotEqual(code, 0)

    def test_status_does_not_read_legacy_mcp_oauth_home(self) -> None:
        """Legacy OAuth JSON under the developer home is not used for status."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        legacy = self.isolated_home / '.mcp' / 'oauth'
        legacy.mkdir(parents=True)
        legacy.joinpath('attio.json').write_text(
            '{"access_token": "legacy-token-value"}',
            encoding='utf-8',
        )
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('missing', out)

    def test_status_ignores_token_env_fallbacks(self) -> None:
        """``CLICKUP_ACCESS_TOKEN`` does not satisfy missing ClickUp token files."""
        os.environ['CLICKUP_ACCESS_TOKEN'] = 'fixture-token'
        self._write_catalog(
            _catalog_yaml(
                """\
  clickup:
    type: clickup
    port: 9160
""",
            ),
        )
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('missing', out)

    def test_status_one_instance_prints_only_that_instance(self) -> None:
        """``auth status <instance>`` prints only the named instance."""
        self._write_catalog(
            _catalog_yaml(
                """\
  probe:
    type: probe
    port: 9298
""",
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        _code, out = self._invoke(['auth', 'status', 'grafana'])
        self.assertIn('grafana', out)
        self.assertNotIn('probe', out)

    def test_status_unknown_type_reports_unknown_kind(self) -> None:
        """Unknown catalog types report kind ``unknown`` and exit zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  custom-mcp:
    type: custom-mcp
    port: 9150
""",
            ),
        )
        code, out = self._invoke(['auth', 'status'])
        self.assertEqual(code, 0)
        self.assertIn('custom-mcp', out)
        self.assertIn('unknown', out)

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.login.httpx.post')
    def test_google_login_writes_authorized_user_grant_only(
        self,
        token_post: Mock,
        browser_open: Mock,
    ) -> None:
        """Gmail user login writes ``authorized_user`` JSON only under credentials."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        app_dir = self.config_home / 'credentials' / 'apps' / 'google'
        app_dir.mkdir(parents=True)
        app_dir.joinpath('client_id').write_text('google-client-id', encoding='utf-8')
        app_dir.joinpath('client_secret').write_text('google-client-secret', encoding='utf-8')

        token_post.return_value = Mock(
            json=lambda: {
                'access_token': 'access-token-value',
                'refresh_token': 'refresh-token-value',
                'scope': 'https://www.googleapis.com/auth/gmail.modify',
            },
            raise_for_status=lambda: None,
        )

        def _open_browser(url: str, _new: int = 0, _autoraise: bool = True) -> bool:
            self._schedule_callback_for_auth_url('gmail-personal', url)
            return True

        browser_open.side_effect = _open_browser

        code, _out = self._invoke(['auth', 'login', 'gmail-personal'])
        self.assertEqual(code, 0)
        cred_path = self.config_home / 'credentials' / 'gmail-personal'
        hosted_path = self.config_home / 'oauth' / 'gmail-personal.json'
        self.assertTrue(cred_path.is_file())
        self.assertFalse(hosted_path.exists())
        self.assertEqual(self._mode(cred_path), 0o600)
        payload = json.loads(cred_path.read_text(encoding='utf-8'))
        self.assertEqual(payload.get('type'), 'authorized_user')

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.login.httpx.post')
    def test_dropbox_login_writes_key_value_grant(self, token_post: Mock, browser_open: Mock) -> None:
        """Dropbox login writes a KEY=value grant at the credentials path."""
        self._write_catalog(
            _catalog_yaml(
                """\
  dropbox:
    type: dropbox
    port: 9172
""",
            ),
        )
        app_dir = self.config_home / 'credentials' / 'apps' / 'dropbox'
        app_dir.mkdir(parents=True)
        app_dir.joinpath('client_id').write_text('dropbox-app-key', encoding='utf-8')
        app_dir.joinpath('client_secret').write_text('dropbox-app-secret', encoding='utf-8')

        token_post.return_value = Mock(
            json=lambda: {
                'access_token': 'access-token-value',
                'refresh_token': 'refresh-token-value',
            },
            raise_for_status=lambda: None,
        )

        def _open_browser(url: str, _new: int = 0, _autoraise: bool = True) -> bool:
            self._schedule_callback_for_auth_url('dropbox', url)
            return True

        browser_open.side_effect = _open_browser

        code, _out = self._invoke(['auth', 'login', 'dropbox'])
        self.assertEqual(code, 0)
        cred_path = self.config_home / 'credentials' / 'dropbox'
        text = cred_path.read_text(encoding='utf-8')
        self.assertIn('app_key=', text)
        self.assertIn('app_secret=', text)
        self.assertIn('refresh_token=', text)
        self.assertEqual(self._mode(cred_path), 0o600)

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.discovery.httpx.get')
    @patch('omcp.auth.login.httpx.post')
    def test_hosted_login_writes_config_home_oauth_json(
        self,
        http_post: Mock,
        http_get: Mock,
        browser_open: Mock,
    ) -> None:
        """Hosted ``attio`` login writes token JSON under config-home ``oauth/``."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        protected = Mock()
        protected.json.return_value = {'authorization_servers': ['https://login.example.test']}
        auth_meta = Mock()
        auth_meta.json.return_value = {
            'authorization_endpoint': 'https://login.example.test/authorize',
            'token_endpoint': 'https://login.example.test/token',
            'registration_endpoint': 'https://login.example.test/register',
        }
        http_get.side_effect = [protected, auth_meta]
        registration_response = Mock(
            json=lambda: {'client_id': 'registered-client-id'},
            raise_for_status=lambda: None,
        )
        token_response = Mock(
            json=lambda: {
                'access_token': 'hosted-access-token',
                'refresh_token': 'hosted-refresh-token',
            },
            raise_for_status=lambda: None,
        )
        http_post.side_effect = [registration_response, token_response]

        def _open_browser(url: str, _new: int = 0, _autoraise: bool = True) -> bool:
            self._schedule_callback_for_auth_url('attio', url)
            return True

        browser_open.side_effect = _open_browser

        code, _out = self._invoke(['auth', 'login', 'attio'])
        self.assertEqual(code, 0)
        token_path = self.config_home / 'oauth' / 'attio.json'
        self.assertTrue(token_path.is_file())
        self.assertEqual(self._mode(token_path), 0o600)
        self.assertIn('access_token', token_path.read_text(encoding='utf-8'))

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.discovery.httpx.get')
    @patch('omcp.auth.login.httpx.post')
    def test_hosted_login_registers_public_client_when_no_app_client(
        self,
        http_post: Mock,
        http_get: Mock,
        browser_open: Mock,
    ) -> None:
        """Hosted login registers a public client when no app client file exists."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        protected = Mock()
        protected.json.return_value = {'authorization_servers': ['https://login.example.test']}
        auth_meta = Mock()
        auth_meta.json.return_value = {
            'authorization_endpoint': 'https://login.example.test/authorize',
            'token_endpoint': 'https://login.example.test/token',
            'registration_endpoint': 'https://login.example.test/register',
        }
        http_get.side_effect = [protected, auth_meta]

        registration_response = Mock(
            json=lambda: {'client_id': 'registered-client-id'},
            raise_for_status=lambda: None,
        )
        token_response = Mock(
            json=lambda: {
                'access_token': 'hosted-access-token',
                'refresh_token': 'hosted-refresh-token',
            },
            raise_for_status=lambda: None,
        )
        http_post.side_effect = [registration_response, token_response]

        def _open_browser(url: str, _new: int = 0, _autoraise: bool = True) -> bool:
            self._schedule_callback_for_auth_url('attio', url)
            return True

        browser_open.side_effect = _open_browser

        code, _out = self._invoke(['auth', 'login', 'attio'])
        self.assertEqual(code, 0)
        self.assertGreaterEqual(http_post.call_count, 1)
        token_path = self.config_home / 'oauth' / 'attio.json'
        stored = json.loads(token_path.read_text(encoding='utf-8'))
        self.assertEqual(stored.get('client_id'), 'registered-client-id')

    def test_google_login_missing_app_client_exits_nonzero(self) -> None:
        """Google login without an app client exits non-zero and writes no grant."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        code, _out = self._invoke(['auth', 'login', 'gmail-personal'])
        self.assertNotEqual(code, 0)
        cred_path = self.config_home / 'credentials' / 'gmail-personal'
        self.assertFalse(cred_path.exists())

    def test_dropbox_login_missing_app_client_exits_nonzero(self) -> None:
        """Dropbox login without an app client exits non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  dropbox:
    type: dropbox
    port: 9172
""",
            ),
        )
        code, _out = self._invoke(['auth', 'login', 'dropbox'])
        self.assertNotEqual(code, 0)

    def test_login_on_token_file_kind_names_credential_path(self) -> None:
        """Login on a token-file instance names the resolved credential path on stderr."""
        self._write_catalog(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        expected = str(self.config_home / 'credentials' / 'grafana')
        code, _out, err = self._invoke_with_stderr(['auth', 'login', 'grafana'])
        self.assertNotEqual(code, 0)
        self.assertIn(expected, err)

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.discovery.httpx.get')
    @patch('omcp.auth.login.httpx.post')
    def test_login_does_not_create_state_home_or_read_legacy_mcp(
        self,
        http_post: Mock,
        http_get: Mock,
        browser_open: Mock,
    ) -> None:
        """Login does not create the state home or write a legacy developer OAuth tree."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        protected = Mock()
        protected.json.return_value = {'authorization_servers': ['https://login.example.test']}
        auth_meta = Mock()
        auth_meta.json.return_value = {
            'authorization_endpoint': 'https://login.example.test/authorize',
            'token_endpoint': 'https://login.example.test/token',
            'registration_endpoint': 'https://login.example.test/register',
        }
        http_get.side_effect = [protected, auth_meta]
        registration_response = Mock(
            json=lambda: {'client_id': 'registered-client-id'},
            raise_for_status=lambda: None,
        )
        token_response = Mock(
            json=lambda: {'access_token': 'hosted-access-token', 'refresh_token': 'hosted-refresh-token'},
            raise_for_status=lambda: None,
        )
        http_post.side_effect = [registration_response, token_response]

        def _open_browser(url: str, _new: int = 0, _autoraise: bool = True) -> bool:
            self._schedule_callback_for_auth_url('attio', url)
            return True

        browser_open.side_effect = _open_browser

        legacy_root = self.isolated_home / ('.' + 'mcp')
        legacy_before = list(legacy_root.rglob('*')) if legacy_root.exists() else []
        code, _out = self._invoke(['auth', 'login', 'attio'])
        self.assertEqual(code, 0)
        self.assertFalse(self.state_home.exists())
        legacy_after = list(legacy_root.rglob('*')) if legacy_root.exists() else []
        self.assertEqual(legacy_before, legacy_after)

    @patch('omcp.auth.login.webbrowser.open')
    def test_login_ignores_oauth_client_env(self, browser_open: Mock) -> None:
        """``MCP_GOOGLE_OAUTH_*`` env vars are not used when the app client file is missing."""
        os.environ['MCP_GOOGLE_OAUTH_CLIENT_ID'] = 'env-client-id'
        os.environ['MCP_GOOGLE_OAUTH_CLIENT_SECRET'] = 'env-client-secret'
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        code, _out = self._invoke(['auth', 'login', 'gmail-personal'])
        self.assertNotEqual(code, 0)
        browser_open.assert_not_called()

    @patch('omcp.auth.login.webbrowser.open')
    @patch('omcp.auth.login.httpx.post')
    def test_browser_open_failure_exits_nonzero(self, token_post: Mock, browser_open: Mock) -> None:
        """When the browser cannot open, login exits non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        app_dir = self.config_home / 'credentials' / 'apps' / 'google'
        app_dir.mkdir(parents=True)
        app_dir.joinpath('client_id').write_text('google-client-id', encoding='utf-8')
        app_dir.joinpath('client_secret').write_text('google-client-secret', encoding='utf-8')
        browser_open.return_value = False
        code, _out = self._invoke(['auth', 'login', 'gmail-personal'])
        self.assertNotEqual(code, 0)
        token_post.assert_not_called()

    def _hosted_grant_fixture(
        self,
        instance: str,
        *,
        access_token: str = 'old-access-token',
        refresh_token: str = 'stored-refresh-token',
    ) -> Path:
        """Write a hosted OAuth grant JSON file for one catalog instance."""
        token_path = self.config_home / 'oauth' / f'{instance}.json'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'token_endpoint': 'https://login.example.test/token',
            'client_id': 'hosted-client-id',
        }
        token_path.write_text(json.dumps(payload) + '\n', encoding='utf-8')
        return token_path

    @patch('omcp.auth.login.httpx.post')
    def test_refresh_rewrites_hosted_token_from_mocked_endpoint(self, token_post: Mock) -> None:
        """Hosted refresh replaces the token file when the endpoint returns a new access token."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        token_path = self._hosted_grant_fixture('attio')
        before = token_path.read_bytes()
        token_post.return_value = Mock(
            json=lambda: {'access_token': 'new-access-token-value'},
            raise_for_status=lambda: None,
        )
        code, _out = self._invoke(['auth', 'refresh', 'attio'])
        self.assertEqual(code, 0)
        after = token_path.read_bytes()
        self.assertNotEqual(before, after)
        stored = json.loads(after.decode('utf-8'))
        self.assertEqual(stored.get('access_token'), 'new-access-token-value')
        self.assertEqual(self._mode(token_path), 0o600)

    @patch('omcp.auth.login.httpx.post')
    def test_refresh_rewrites_google_grant_only_when_refresh_token_changes(self, token_post: Mock) -> None:
        """Google refresh leaves the grant unchanged until the endpoint returns a new refresh token."""
        self._write_catalog(
            _catalog_yaml(
                """\
  gmail-personal:
    type: gmail
    port: 9180
    identity: user
""",
            ),
        )
        cred_path = self.config_home / 'credentials' / 'gmail-personal'
        cred_path.parent.mkdir(parents=True)
        cred_path.write_text(
            json.dumps(
                {
                    'type': 'authorized_user',
                    'client_id': 'google-client-id',
                    'client_secret': 'google-client-secret',
                    'refresh_token': 'stored-refresh-token',
                    'token_uri': 'https://oauth2.googleapis.com/token',
                    'scopes': ['https://www.googleapis.com/auth/gmail.modify'],
                },
            )
            + '\n',
            encoding='utf-8',
        )
        before = cred_path.read_bytes()

        token_post.return_value = Mock(
            json=lambda: {'access_token': 'rotated-access-token'},
            raise_for_status=lambda: None,
        )
        code, _out = self._invoke(['auth', 'refresh', 'gmail-personal'])
        self.assertEqual(code, 0)
        self.assertEqual(cred_path.read_bytes(), before)

        token_post.return_value = Mock(
            json=lambda: {
                'access_token': 'rotated-access-token',
                'refresh_token': 'new-refresh-token-value',
            },
            raise_for_status=lambda: None,
        )
        code2, _out2 = self._invoke(['auth', 'refresh', 'gmail-personal'])
        self.assertEqual(code2, 0)
        self.assertNotEqual(cred_path.read_bytes(), before)
        payload = json.loads(cred_path.read_text(encoding='utf-8'))
        self.assertEqual(payload.get('refresh_token'), 'new-refresh-token-value')

    @patch('omcp.auth.login.httpx.post')
    def test_refresh_rewrites_dropbox_grant_only_when_refresh_token_changes(self, token_post: Mock) -> None:
        """Dropbox refresh leaves the KEY=value grant unchanged until refresh token rotates."""
        self._write_catalog(
            _catalog_yaml(
                """\
  dropbox:
    type: dropbox
    port: 9172
""",
            ),
        )
        cred_path = self.config_home / 'credentials' / 'dropbox'
        cred_path.parent.mkdir(parents=True)
        cred_path.write_text(
            'app_key=dropbox-app-key\napp_secret=dropbox-app-secret\nrefresh_token=stored-refresh-token\n',
            encoding='utf-8',
        )
        before = cred_path.read_bytes()

        token_post.return_value = Mock(
            json=lambda: {'access_token': 'rotated-access-token'},
            raise_for_status=lambda: None,
        )
        code, _out = self._invoke(['auth', 'refresh', 'dropbox'])
        self.assertEqual(code, 0)
        self.assertEqual(cred_path.read_bytes(), before)

        token_post.return_value = Mock(
            json=lambda: {
                'access_token': 'rotated-access-token',
                'refresh_token': 'new-refresh-token-value',
            },
            raise_for_status=lambda: None,
        )
        code2, _out2 = self._invoke(['auth', 'refresh', 'dropbox'])
        self.assertEqual(code2, 0)
        self.assertNotEqual(cred_path.read_bytes(), before)
        self.assertIn('refresh_token=new-refresh-token-value', cred_path.read_text(encoding='utf-8'))

    def test_refresh_missing_grant_exits_nonzero(self) -> None:
        """Refreshing a hosted instance with no grant file exits non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        code, _out = self._invoke(['auth', 'refresh', 'attio'])
        self.assertNotEqual(code, 0)

    @patch('omcp.auth.login.httpx.post')
    def test_refresh_all_skips_logged_out_instances(self, token_post: Mock) -> None:
        """Refresh-all hits the token endpoint only for instances that already have grants."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
                """\
  datadog:
    type: datadog
    port: 9171
""",
            ),
        )
        self._hosted_grant_fixture('attio')
        token_post.return_value = Mock(
            json=lambda: {'access_token': 'bulk-refresh-access-token'},
            raise_for_status=lambda: None,
        )
        code, _out = self._invoke(['auth', 'refresh'])
        self.assertEqual(code, 0)
        self.assertEqual(token_post.call_count, 1)

    def test_refresh_on_token_file_kind_exits_nonzero(self) -> None:
        """``auth refresh`` on a token-file instance exits non-zero."""
        self._write_catalog(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        token_path = self.config_home / 'credentials' / 'grafana'
        token_path.parent.mkdir(parents=True)
        token_path.write_text('grafana-token-value\n', encoding='utf-8')
        code, _out = self._invoke(['auth', 'refresh', 'grafana'])
        self.assertNotEqual(code, 0)

    def test_logout_deletes_login_grant(self) -> None:
        """``auth logout`` removes an existing hosted OAuth grant."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        token_path = self._hosted_grant_fixture('attio')
        code, _out = self._invoke(['auth', 'logout', 'attio'])
        self.assertEqual(code, 0)
        self.assertFalse(token_path.exists())

    def test_logout_missing_login_grant_exits_zero(self) -> None:
        """Logout succeeds when the login grant file is already absent."""
        self._write_catalog(
            _catalog_yaml(
                """\
  attio:
    type: attio
    port: 9170
""",
            ),
        )
        code, _out = self._invoke(['auth', 'logout', 'attio'])
        self.assertEqual(code, 0)

    def test_logout_refuses_to_delete_token_file(self) -> None:
        """Logout does not delete a user-placed Grafana token file."""
        self._write_catalog(
            _catalog_yaml(
                """\
  grafana:
    type: grafana
    port: 9190
""",
            ),
        )
        token_path = self.config_home / 'credentials' / 'grafana'
        token_path.parent.mkdir(parents=True)
        token_path.write_text('grafana-token-value\n', encoding='utf-8')
        before = token_path.read_bytes()
        code, _out = self._invoke(['auth', 'logout', 'grafana'])
        self.assertNotEqual(code, 0)
        self.assertEqual(token_path.read_bytes(), before)

    def test_logout_refuses_to_delete_service_account_json(self) -> None:
        """Logout does not delete a service-account credentials file."""
        self._write_catalog(
            _catalog_yaml(
                """\
  googlesheets:
    type: googlesheets
    port: 9194
    identity: service_account
""",
            ),
        )
        cred_path = self.config_home / 'credentials' / 'googlesheets'
        cred_path.parent.mkdir(parents=True)
        cred_path.write_text('{"type": "service_account"}\n', encoding='utf-8')
        before = cred_path.read_bytes()
        code, _out, err = self._invoke_with_stderr(['auth', 'logout', 'googlesheets'])
        self.assertNotEqual(code, 0)
        self.assertIn(str(cred_path), err)
        self.assertEqual(cred_path.read_bytes(), before)

    def test_logout_requires_instance_argument(self) -> None:
        """``auth logout`` without an instance name exits non-zero."""
        code, _out = self._invoke(['auth', 'logout'])
        self.assertNotEqual(code, 0)
