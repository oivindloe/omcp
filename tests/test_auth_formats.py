# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next credential file format readers."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.errors import AuthError  # noqa: E402
from omcp.auth.formats import (  # noqa: E402
    AppClient,
    Presence,
    app_client_presence,
    dropbox_grant_presence,
    google_grant_presence,
    hosted_token_presence,
    read_app_client,
    service_account_presence,
    token_file_presence,
)


def _path_exists_raises_when_parent_inaccessible() -> bool:
    """Return whether ``Path.exists`` raises when the parent directory is mode ``000``."""
    with tempfile.TemporaryDirectory() as tmp:
        locked = Path(tmp) / 'locked'
        locked.mkdir()
        locked.chmod(0o000)
        try:
            try:
                (locked / 'child').exists()
            except OSError:
                return True
            return False
        finally:
            locked.chmod(0o755)


@tag('omcp')
class TestOmcpAuthFormats(OTestCase):
    """Read credential files and OAuth app clients."""

    def _write(self, path: Path, text: str) -> None:
        """Create parent dirs and write UTF-8 fixture text."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def test_token_file_present_when_one_non_empty_line_exists(self) -> None:
        """One-line token is present; blank or missing paths are missing."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one_line = root / 'token'
            blank = root / 'blank'
            missing = root / 'missing'
            self._write(one_line, 'secret-token\n')
            self._write(blank, '\n\n')
            self.assertEqual(token_file_presence(one_line), Presence.PRESENT)
            self.assertEqual(token_file_presence(blank), Presence.MISSING)
            self.assertEqual(token_file_presence(missing), Presence.MISSING)

    def test_token_file_allows_more_than_two_non_empty_lines(self) -> None:
        """Three non-empty lines still count as present."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'multi'
            self._write(path, 'line1\nline2\nline3\n')
            self.assertEqual(token_file_presence(path), Presence.PRESENT)

    def test_non_utf8_token_file_is_invalid(self) -> None:
        """Binary token files are invalid, not a status traceback."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'binary-token'
            path.write_bytes(b'\xff\xfe')
            self.assertEqual(token_file_presence(path), Presence.INVALID)

    def test_token_file_presence_inaccessible_path_is_invalid(self) -> None:
        """When ``exists`` raises, token presence is invalid rather than a traceback."""
        path = Path('/fixture/config/credentials/grafana')
        with patch.object(Path, 'exists', side_effect=PermissionError(13, 'Permission denied')):
            self.assertEqual(token_file_presence(path), Presence.INVALID)

    def test_google_grant_presence_inaccessible_path_is_invalid(self) -> None:
        """When ``exists`` raises, Google grant presence is invalid."""
        path = Path('/fixture/config/credentials/gmail')
        with patch.object(Path, 'exists', side_effect=PermissionError(13, 'Permission denied')):
            self.assertEqual(google_grant_presence(path), Presence.INVALID)

    def test_hosted_token_presence_inaccessible_path_is_invalid(self) -> None:
        """When ``exists`` raises, hosted token presence is invalid."""
        path = Path('/fixture/config/oauth/attio.json')
        with patch.object(Path, 'exists', side_effect=PermissionError(13, 'Permission denied')):
            self.assertEqual(hosted_token_presence(path), Presence.INVALID)

    def test_app_client_presence_inaccessible_path_is_invalid(self) -> None:
        """When ``exists`` raises, app-client presence is invalid."""
        path = Path('/fixture/config/credentials/apps/google')
        with patch.object(Path, 'exists', side_effect=PermissionError(13, 'Permission denied')):
            self.assertEqual(app_client_presence(path), Presence.INVALID)

    def test_read_app_client_inaccessible_path_raises_auth_failure(self) -> None:
        """When ``exists`` raises, login paths surface AuthError naming the path."""
        path = Path('/fixture/config/credentials/apps/google')
        with patch.object(Path, 'exists', side_effect=PermissionError(13, 'Permission denied')):
            with self.assertRaises(AuthError) as ctx:
                read_app_client(path)
            self.assertIn(str(path.resolve()), str(ctx.exception))

    def test_non_utf8_google_grant_is_invalid(self) -> None:
        """Non-UTF-8 Gmail grant bytes are invalid via ``google_grant_presence``."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'gmail-grant'
            path.write_bytes(b'\xff\xfe')
            self.assertEqual(google_grant_presence(path), Presence.INVALID)

    def test_non_utf8_service_account_is_invalid(self) -> None:
        """Non-UTF-8 service-account files are invalid, not unreadable tracebacks."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sa.json'
            path.write_bytes(b'\xff\xfe')
            self.assertEqual(service_account_presence(path), Presence.INVALID)

    def test_token_file_invalid_when_path_is_not_a_file(self) -> None:
        """A directory at the token path is invalid, not missing."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'token-dir'
            path.mkdir()
            self.assertEqual(token_file_presence(path), Presence.INVALID)

    def test_service_account_present_when_file_exists(self) -> None:
        """Readable JSON without client_email is still present."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sa.json'
            self._write(path, '{"project_id": "fixture"}\n')
            self.assertEqual(service_account_presence(path), Presence.PRESENT)

    def test_google_grant_requires_authorized_user_fields(self) -> None:
        """Complete grant is present; missing refresh_token is invalid."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            complete = root / 'good.json'
            incomplete = root / 'bad.json'
            self._write(
                complete,
                json.dumps(
                    {
                        'type': 'authorized_user',
                        'client_id': 'cid',
                        'client_secret': 'csec',
                        'refresh_token': 'rtok',
                        'token_uri': 'https://oauth2.googleapis.com/token',
                        'scopes': ['https://www.googleapis.com/auth/gmail.modify'],
                    }
                ),
            )
            self._write(
                incomplete,
                json.dumps(
                    {
                        'type': 'authorized_user',
                        'client_id': 'cid',
                        'client_secret': 'csec',
                        'scopes': ['https://www.googleapis.com/auth/gmail.modify'],
                    }
                ),
            )
            self.assertEqual(google_grant_presence(complete), Presence.PRESENT)
            self.assertEqual(google_grant_presence(incomplete), Presence.INVALID)

    def test_dropbox_grant_requires_three_keys(self) -> None:
        """All three KEY=value keys are required for present."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            complete = root / 'good'
            incomplete = root / 'bad'
            self._write(
                complete,
                'app_key=key\napp_secret=sec\nrefresh_token=rt\n',
            )
            self._write(
                incomplete,
                'app_key=key\napp_secret=sec\n',
            )
            self.assertEqual(dropbox_grant_presence(complete), Presence.PRESENT)
            self.assertEqual(dropbox_grant_presence(incomplete), Presence.INVALID)

    def test_hosted_token_requires_access_token(self) -> None:
        """Hosted JSON needs a non-empty access_token."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / 'good.json'
            bad = root / 'bad.json'
            self._write(good, json.dumps({'access_token': 'atok'}))
            self._write(bad, json.dumps({'refresh_token': 'rtok'}))
            self.assertEqual(hosted_token_presence(good), Presence.PRESENT)
            self.assertEqual(hosted_token_presence(bad), Presence.INVALID)

    def test_non_utf8_app_client_directory_is_invalid(self) -> None:
        """Non-UTF-8 client_id or client_secret files mark the directory invalid."""
        with tempfile.TemporaryDirectory() as tmp:
            dir_client = Path(tmp) / 'dir'
            dir_client.mkdir()
            (dir_client / 'client_id').write_bytes(b'\xff\xfe')
            (dir_client / 'client_secret').write_text('sec', encoding='utf-8')
            self.assertEqual(app_client_presence(dir_client), Presence.INVALID)

    def test_app_client_reads_key_value_colon_json_and_directory(self) -> None:
        """Four on-disk shapes load the same client_id and client_secret."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kv = root / 'kv'
            colon = root / 'colon'
            js = root / 'client.json'
            dir_client = root / 'dir'
            self._write(kv, 'client_id=my-id\nclient_secret=my-sec\n')
            self._write(colon, 'client_id: my-id\nclient_secret: my-sec\n')
            self._write(js, json.dumps({'client_id': 'my-id', 'client_secret': 'my-sec'}))
            dir_client.mkdir(parents=True, exist_ok=True)
            (dir_client / 'client_id').write_text('my-id', encoding='utf-8')
            (dir_client / 'client_secret').write_text('my-sec', encoding='utf-8')

            expected = AppClient(client_id='my-id', client_secret='my-sec')
            self.assertEqual(read_app_client(kv), expected)
            self.assertEqual(read_app_client(colon), expected)
            self.assertEqual(read_app_client(js), expected)
            self.assertEqual(read_app_client(dir_client), expected)

    def test_app_client_accepts_app_key_and_app_secret(self) -> None:
        """app_key and app_secret map to the client pair."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'dropbox-app'
            self._write(path, 'app_key=akey\napp_secret=asec\n')
            loaded = read_app_client(path)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.client_id, 'akey')
            self.assertEqual(loaded.client_secret, 'asec')

    def test_invalid_app_client_message_names_path_only(self) -> None:
        """Incomplete app client raises AuthError naming the path, not secrets."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'incomplete'
            self._write(path, 'client_id=only-id\nclient_secret=s3cret-value\n')
            # Remove secret line to make invalid while keeping secret in disk only via partial file
            self._write(path, 'client_id=only-id\n')
            with self.assertRaises(AuthError) as ctx:
                read_app_client(path)
            msg = str(ctx.exception)
            self.assertIn(str(path.resolve()), msg)
            self.assertNotIn('s3cret-value', msg)

    @unittest.skipUnless(
        _path_exists_raises_when_parent_inaccessible(),
        'this platform returns false from exists() for an inaccessible parent',
    )
    def test_token_file_presence_mode_zero_parent_is_invalid(self) -> None:
        """On 3.12+, a credentials directory mode ``000`` marks the token path invalid."""
        with tempfile.TemporaryDirectory() as tmp:
            cred_dir = Path(tmp) / 'credentials'
            cred_dir.mkdir()
            cred_dir.chmod(0o000)
            try:
                path = cred_dir / 'grafana'
                self.assertEqual(token_file_presence(path), Presence.INVALID)
            finally:
                cred_dir.chmod(0o755)
