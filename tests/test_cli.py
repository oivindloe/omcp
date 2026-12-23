# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the omcp-next Click CLI."""

import ast
import contextlib
import importlib
import io
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import click
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.cli import cli, main  # noqa: E402


def _omcp_module_paths_reachable_from_cli() -> list[Path]:
    """Return ``.py`` paths for ``omcp.*`` modules reachable from ``omcp.cli``."""
    root_pkg = importlib.import_module('omcp')
    pkg_file = root_pkg.__file__
    if pkg_file is None:
        raise AssertionError('omcp package has no __file__')
    pkg_dir = Path(pkg_file).resolve().parent
    sources: list[Path] = []
    seen: set[str] = set()
    queue = ['omcp.cli']

    while queue:
        name = queue.pop(0)
        if name in seen or not name.startswith('omcp'):
            continue
        seen.add(name)
        mod = importlib.import_module(name)
        mod_file = getattr(mod, '__file__', None)
        if mod_file and str(mod_file).endswith('.py'):
            path = Path(mod_file).resolve()
            sources.append(path)
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == 'omcp' or alias.name.startswith('omcp.'):
                            queue.append(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == 'omcp' or node.module.startswith('omcp.'):
                        queue.append(node.module)
    # Limit to the installable package tree.
    return [p for p in sources if p.is_relative_to(pkg_dir)]


def _olib_imports_in_sources(paths: list[Path]) -> list[str]:
    """Return human-readable ``olib`` import sites found in ``paths``."""
    hits: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mod = alias.name
                    if mod == 'olib' or mod.startswith('olib.'):
                        hits.append(f'{path}: import {mod}')
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                if mod == 'olib' or mod.startswith('olib.'):
                    hits.append(f'{path}: from {mod}')
    return hits


@tag('omcp')
class TestOmcpNextCli(OTestCase):
    """Click CLI contract for ``omcp-next``."""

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

    def _invoke(self, args: list[str]) -> int:
        """Run the Click group with ``args`` and return its exit code."""
        with self.captureStdout():
            try:
                cli.main(args, standalone_mode=False)
            except SystemExit as exc:
                return int(exc.code) if exc.code is not None else 0
            except click.ClickException as exc:
                return exc.exit_code
        return 0

    def _stdout(self, args: list[str]) -> str:
        """Capture stdout from invoking the Click group."""
        with self.captureStdout() as out:
            try:
                cli.main(args, standalone_mode=False)
            except SystemExit, click.ClickException:
                pass
        return out.getvalue()

    def test_help_exits_zero(self) -> None:
        """``--help`` exits zero and documents omcp-next and identity."""
        code = self._invoke(['--help'])
        out = self._stdout(['--help'])
        self.assertEqual(code, 0)
        self.assertIn('omcp-next', out)
        self.assertIn('identity', out)
        self.assertIn('auth', out)
        self.assertIn('up', out)
        self.assertIn('down', out)
        self.assertIn('rebuild', out)
        self.assertIn('doctor', out)

    def test_short_help_exits_zero(self) -> None:
        """``-h`` exits zero."""
        self.assertEqual(self._invoke(['-h']), 0)

    def test_no_arguments_prints_help_and_exits_zero(self) -> None:
        """No arguments prints usage including identity and exits zero."""
        code = self._invoke([])
        out = self._stdout([])
        self.assertEqual(code, 0)
        self.assertIn('identity', out)

    def test_version_prints_omcp_next_0_5_0(self) -> None:
        """``--version`` prints the locked version line."""
        code = self._invoke(['--version'])
        out = self._stdout(['--version'])
        self.assertEqual(code, 0)
        self.assertEqual(out, 'omcp-next 0.5.0\n')

    def test_auth_help_lists_login_status_refresh_and_logout(self) -> None:
        """``auth --help`` documents login, status, refresh, and logout."""
        code = self._invoke(['auth', '--help'])
        out = self._stdout(['auth', '--help'])
        self.assertEqual(code, 0)
        self.assertIn('login', out)
        self.assertIn('status', out)
        self.assertIn('refresh', out)
        self.assertIn('logout', out)

    def test_identity_on_darwin_prints_apple_homes(self) -> None:
        """``identity`` on Darwin prints the four locked lines with Apple homes."""
        expected_config = (self.isolated_home / 'Library' / 'Application Support' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / 'Library' / 'Caches' / 'omcp-next').resolve()
        with patch.object(sys, 'platform', 'darwin'):
            code = self._invoke(['identity'])
            out = self._stdout(['identity'])
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            (
                'product: omcp\n'
                'command: omcp-next\n'
                f"config_home: {expected_config}\n"
                f"state_home: {expected_state}\n"
            ),
        )
        self.assertFalse(expected_config.exists())
        self.assertFalse(expected_state.exists())

    def test_identity_prints_product_command_and_both_homes(self) -> None:
        """``identity`` prints the four locked lines with absolute homes."""
        expected_config = (self.isolated_home / '.config' / 'omcp-next').resolve()
        expected_state = (self.isolated_home / '.local' / 'state' / 'omcp-next').resolve()
        code = self._invoke(['identity'])
        out = self._stdout(['identity'])
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            (
                'product: omcp\n'
                'command: omcp-next\n'
                f"config_home: {expected_config}\n"
                f"state_home: {expected_state}\n"
            ),
        )

    def test_identity_does_not_create_either_home_or_mcp_home(self) -> None:
        """``identity`` does not create config, state, or legacy mcp directories."""
        self._invoke(['identity'])
        self.assertFalse((self.isolated_home / '.config' / 'omcp-next').exists())
        self.assertFalse((self.isolated_home / '.local' / 'state' / 'omcp-next').exists())
        self.assertFalse((self.isolated_home / '.mcp').exists())

    def test_unknown_argument_exits_nonzero(self) -> None:
        """Unknown arguments exit non-zero and print a short error on stderr."""
        stderr = io.StringIO()
        with patch.object(sys, 'argv', ['omcp-next', 'not-a-command']):
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    main()
        code = raised.exception.code
        self.assertIsNotNone(code)
        self.assertNotEqual(code, 0)
        err = stderr.getvalue()
        self.assertTrue(err.strip(), msg='expected a non-empty stderr message')
        self.assertIn('not-a-command', err)

    def test_identity_honors_xdg_homes(self) -> None:
        """``identity`` prints homes derived from absolute XDG variables."""
        xdg_config = self.isolated_home / 'xdg-config'
        xdg_state = self.isolated_home / 'xdg-state'
        os.environ['XDG_CONFIG_HOME'] = str(xdg_config)
        os.environ['XDG_STATE_HOME'] = str(xdg_state)
        expected_config = (xdg_config / 'omcp-next').resolve()
        expected_state = (xdg_state / 'omcp-next').resolve()
        code = self._invoke(['identity'])
        out = self._stdout(['identity'])
        self.assertEqual(code, 0)
        self.assertIn(f"config_home: {expected_config}\n", out)
        self.assertIn(f"state_home: {expected_state}\n", out)

    def test_identity_relative_xdg_exits_nonzero(self) -> None:
        """Relative ``XDG_CONFIG_HOME`` makes ``identity`` exit non-zero."""
        os.environ['XDG_CONFIG_HOME'] = 'relative-config'
        stderr = io.StringIO()
        with self.captureStdout():
            with contextlib.redirect_stderr(stderr):
                code = self._invoke(['identity'])
        self.assertNotEqual(code, 0)
        self.assertTrue(stderr.getvalue().strip())
        self.assertFalse((self.isolated_home / '.config' / 'omcp-next').exists())

    def test_cli_module_does_not_import_olib(self) -> None:
        """Reachable ``omcp`` modules from ``omcp.cli`` must not import ``olib``."""
        imports = _olib_imports_in_sources(_omcp_module_paths_reachable_from_cli())
        self.assertEqual(imports, [])

    def test_cli_does_not_import_server_or_auth_proxy_packages(self) -> None:
        """Reachable ``omcp`` modules from ``omcp.cli`` must not import server trees."""
        forbidden_prefixes = ('omcp.servers', 'omcp.auth_proxy')
        sources = _omcp_module_paths_reachable_from_cli()
        hits: list[str] = []
        for path in sources:
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name
                        if mod == forbidden_prefixes[0] or mod.startswith(f'{forbidden_prefixes[0]}.'):
                            hits.append(f'{path}: import {mod}')
                        if mod == forbidden_prefixes[1] or mod.startswith(f'{forbidden_prefixes[1]}.'):
                            hits.append(f'{path}: import {mod}')
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mod = node.module
                    if mod == forbidden_prefixes[0] or mod.startswith(f'{forbidden_prefixes[0]}.'):
                        hits.append(f'{path}: from {mod}')
                    if mod == forbidden_prefixes[1] or mod.startswith(f'{forbidden_prefixes[1]}.'):
                        hits.append(f'{path}: from {mod}')
        self.assertEqual(hits, [])
