# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next atomic grant writes and deletes."""

import stat
import tempfile
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.errors import AuthError  # noqa: E402
from omcp.auth.formats import (  # noqa: E402
    DropboxGrant,
    GoogleGrant,
    HostedToken,
    dump_dropbox_grant,
    dump_google_grant,
    dump_hosted_token,
    read_dropbox_grant,
    read_google_grant,
    read_hosted_token,
)
from omcp.auth.store import delete_secret_file, write_secret_file  # noqa: E402


@tag('omcp')
class TestOmcpAuthStore(OTestCase):
    """Atomic secret file writes with private directory modes."""

    def test_write_secret_file_creates_private_parents_and_file(self) -> None:
        """New grant paths get 0700 parents, 0600 file, and exact payload bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            grant_path = Path(tmp) / 'credentials' / 'gmail'
            payload = 'authorized-user-fixture\n'
            write_secret_file(grant_path, payload)
            parent_mode = stat.S_IMODE(grant_path.parent.stat().st_mode)
            file_mode = stat.S_IMODE(grant_path.stat().st_mode)
            self.assertEqual(parent_mode, 0o700)
            self.assertEqual(file_mode, 0o600)
            self.assertEqual(grant_path.read_text(encoding='utf-8'), payload)

    def test_write_secret_file_replaces_existing_grant(self) -> None:
        """A second write atomically replaces content and keeps mode 0600."""
        with tempfile.TemporaryDirectory() as tmp:
            grant_path = Path(tmp) / 'credentials' / 'dropbox'
            write_secret_file(grant_path, 'first\n')
            write_secret_file(grant_path, 'second\n')
            file_mode = stat.S_IMODE(grant_path.stat().st_mode)
            self.assertEqual(file_mode, 0o600)
            self.assertEqual(grant_path.read_text(encoding='utf-8'), 'second\n')

    def test_write_secret_file_raises_auth_error_when_parent_not_writable(self) -> None:
        """Write failures become AuthError with the target path, not a raw OSError."""
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / 'readonly'
            parent.mkdir(mode=0o555)
            grant_path = parent / 'grant'
            with self.assertRaises(AuthError) as ctx:
                write_secret_file(grant_path, 'payload\n')
            self.assertEqual(str(ctx.exception), str(grant_path.resolve()))

    def test_write_secret_file_raises_auth_error_when_creating_parent_dir_fails(self) -> None:
        """Parent mkdir failures become AuthError naming the grant path, not PermissionError."""
        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp)
            config_home.chmod(0o555)
            grant_path = config_home / 'oauth' / 'attio.json'
            with self.assertRaises(AuthError) as ctx:
                write_secret_file(grant_path, 'payload\n')
            self.assertEqual(str(ctx.exception), str(grant_path.resolve()))

    def test_delete_secret_file_raises_auth_error_when_unlink_not_permitted(self) -> None:
        """Delete failures become AuthError naming the grant path, not PermissionError."""
        with tempfile.TemporaryDirectory() as tmp:
            oauth_dir = Path(tmp) / 'oauth'
            oauth_dir.mkdir(mode=0o755)
            grant_path = oauth_dir / 'attio.json'
            write_secret_file(grant_path, '{"access_token":"x"}\n')
            oauth_dir.chmod(0o555)
            with self.assertRaises(AuthError) as ctx:
                delete_secret_file(grant_path)
            self.assertEqual(str(ctx.exception), str(grant_path.resolve()))

    def test_write_secret_file_leaves_existing_parent_mode_unchanged(self) -> None:
        """Absolute overrides do not chmod a parent directory that already existed."""
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / 'shared'
            parent.mkdir(mode=0o755)
            before_mode = stat.S_IMODE(parent.stat().st_mode)
            grant_path = parent / 'override-grant'
            write_secret_file(grant_path, 'absolute-override-payload\n')
            after_mode = stat.S_IMODE(parent.stat().st_mode)
            self.assertEqual(after_mode, before_mode)
            self.assertEqual(stat.S_IMODE(grant_path.stat().st_mode), 0o600)

    def test_delete_secret_file_removes_existing_grant(self) -> None:
        """Delete returns true once, then false when the grant is already absent."""
        with tempfile.TemporaryDirectory() as tmp:
            grant_path = Path(tmp) / 'oauth' / 'attio.json'
            write_secret_file(grant_path, '{"access_token":"x"}\n')
            self.assertTrue(delete_secret_file(grant_path))
            self.assertFalse(grant_path.exists())
            self.assertFalse(delete_secret_file(grant_path))

    def test_google_dropbox_and_hosted_dumps_round_trip(self) -> None:
        """Dump helpers plus write_secret_file recover required grant fields on read."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            google = GoogleGrant(
                client_id='cid',
                client_secret='csecret',
                refresh_token='rtok',
                token_uri='https://oauth2.googleapis.com/token',
                scopes=('https://www.googleapis.com/auth/gmail.modify',),
            )
            dropbox = DropboxGrant(
                app_key='akey',
                app_secret='asecret',
                refresh_token='drtok',
            )
            hosted = HostedToken(
                access_token='atok',
                refresh_token='hrtok',
                expires_at=1893456000,
                token_endpoint='https://app.attio.com/oauth/token',
                client_id='hid',
                client_secret='hsec',
                scope='openid',
            )

            google_path = root / 'credentials' / 'gmail'
            dropbox_path = root / 'credentials' / 'dropbox'
            hosted_path = root / 'oauth' / 'attio.json'
            write_secret_file(google_path, dump_google_grant(google))
            write_secret_file(dropbox_path, dump_dropbox_grant(dropbox))
            write_secret_file(hosted_path, dump_hosted_token(hosted))

            loaded_google = read_google_grant(google_path)
            loaded_dropbox = read_dropbox_grant(dropbox_path)
            loaded_hosted = read_hosted_token(hosted_path)
            self.assertIsNotNone(loaded_google)
            self.assertIsNotNone(loaded_dropbox)
            self.assertIsNotNone(loaded_hosted)
            assert loaded_google is not None
            assert loaded_dropbox is not None
            assert loaded_hosted is not None
            self.assertEqual(loaded_google.client_id, google.client_id)
            self.assertEqual(loaded_google.client_secret, google.client_secret)
            self.assertEqual(loaded_google.refresh_token, google.refresh_token)
            self.assertEqual(loaded_dropbox.app_key, dropbox.app_key)
            self.assertEqual(loaded_dropbox.app_secret, dropbox.app_secret)
            self.assertEqual(loaded_dropbox.refresh_token, dropbox.refresh_token)
            self.assertEqual(loaded_hosted.access_token, hosted.access_token)
            self.assertEqual(loaded_hosted.refresh_token, hosted.refresh_token)
            self.assertEqual(loaded_hosted.expires_at, hosted.expires_at)
