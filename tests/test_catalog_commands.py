# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next catalog subcommands."""

import contextlib
import io
import os
import tempfile
from pathlib import Path

import click
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.catalog import load_catalog_text, user_catalog_path  # noqa: E402
from omcp.cli import cli  # noqa: E402


def _alpha_beta_fixture() -> str:
    """Catalog with servers probe-alpha then probe-beta in file order."""
    return """\
servers:
  probe-alpha:
    type: probe
    port: 9300
  probe-beta:
    type: probe
    port: 9301
profiles:
  default:
    - probe-alpha
"""


def _alternate_valid_fixture() -> str:
    """Valid catalog that differs from the packaged generic probe catalog."""
    return """\
servers:
  probe-alt:
    type: probe
    port: 9302
profiles:
  default:
    - probe-alt
"""


@tag('omcp')
class TestOmcpNextCatalogCommands(OTestCase):
    """init, list-servers, and list-profiles behavior."""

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

    def test_init_writes_generic_catalog_when_missing(self) -> None:
        """``init`` creates the generic catalog and prints its absolute path."""
        catalog_path = user_catalog_path(self.config_home)
        self.assertFalse(catalog_path.exists())
        code, out = self._invoke(['init'])
        self.assertEqual(code, 0)
        self.assertIn(str(catalog_path.resolve()), out)
        self.assertTrue(catalog_path.exists())
        catalog = load_catalog_text(catalog_path.read_text(encoding='utf-8'))
        probe = catalog.servers['probe']
        self.assertEqual(probe.type_name, 'probe')
        self.assertEqual(probe.port, 9298)
        self.assertEqual(catalog.profiles['default'], ('probe',))

    def test_second_init_leaves_existing_catalog_unchanged(self) -> None:
        """A second ``init`` does not overwrite an existing valid catalog."""
        self.config_home.mkdir(parents=True)
        catalog_path = user_catalog_path(self.config_home)
        original = _alternate_valid_fixture()
        catalog_path.write_text(original, encoding='utf-8')
        before = catalog_path.read_bytes()
        code, _out = self._invoke(['init'])
        self.assertEqual(code, 0)
        self.assertEqual(catalog_path.read_bytes(), before)

    def test_list_servers_creates_generic_catalog_when_missing(self) -> None:
        """``list-servers`` bootstraps the catalog when none exists yet."""
        catalog_path = user_catalog_path(self.config_home)
        self.assertFalse(catalog_path.exists())
        code, out = self._invoke(['list-servers'])
        self.assertEqual(code, 0)
        self.assertTrue(catalog_path.exists())
        self.assertIn('probe', out)
        self.assertIn('9298', out)
        self.assertIn('default', out)

    def test_list_profiles_creates_generic_catalog_when_missing(self) -> None:
        """``list-profiles`` bootstraps the catalog when none exists yet."""
        catalog_path = user_catalog_path(self.config_home)
        self.assertFalse(catalog_path.exists())
        code, out = self._invoke(['list-profiles'])
        self.assertEqual(code, 0)
        self.assertTrue(catalog_path.exists())
        self.assertIn('default', out)
        self.assertIn('probe', out)

    def test_list_servers_keeps_catalog_file_order(self) -> None:
        """``list-servers`` prints servers in catalog file order."""
        self.config_home.mkdir(parents=True)
        catalog_path = user_catalog_path(self.config_home)
        catalog_path.write_text(_alpha_beta_fixture(), encoding='utf-8')
        _code, out = self._invoke(['list-servers'])
        alpha_pos = out.index('probe-alpha')
        beta_pos = out.index('probe-beta')
        self.assertLess(alpha_pos, beta_pos)

    def test_invalid_existing_catalog_exits_nonzero_and_stays_unchanged(self) -> None:
        """``init`` leaves invalid on-disk catalog bytes unchanged and exits non-zero."""
        self.config_home.mkdir(parents=True)
        catalog_path = user_catalog_path(self.config_home)
        invalid = 'servers: [\n'
        catalog_path.write_text(invalid, encoding='utf-8')
        before = catalog_path.read_bytes()
        stderr_buf = io.StringIO()
        with self.captureStdout():
            with contextlib.redirect_stderr(stderr_buf):
                try:
                    cli.main(['init'], standalone_mode=False)
                    code = 0
                except SystemExit as exc:
                    code = int(exc.code) if exc.code is not None else 0
                except click.ClickException as exc:
                    code = exc.exit_code
        stderr = stderr_buf.getvalue()
        self.assertNotEqual(code, 0)
        self.assertTrue(stderr.strip())
        self.assertEqual(catalog_path.read_bytes(), before)

    def test_catalog_commands_do_not_create_state_home_or_mcp_home(self) -> None:
        """Catalog commands create only config-home artifacts, not state or legacy mcp dirs."""
        self._invoke(['init'])
        self.assertFalse(self.state_home.exists())
        self.assertFalse((self.isolated_home / '.mcp').exists())

    def test_identity_does_not_write_catalog(self) -> None:
        """``identity`` does not create the config home or write a catalog."""
        code, _out = self._invoke(['identity'])
        self.assertEqual(code, 0)
        self.assertFalse(self.config_home.exists())

    def test_catalog_commands_do_not_create_credentials_or_oauth(self) -> None:
        """``init`` does not create secret credential or oauth directories."""
        self._invoke(['init'])
        self.assertFalse((self.config_home / 'credentials').exists())
        self.assertFalse((self.config_home / 'oauth').exists())
