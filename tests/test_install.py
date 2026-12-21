# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the Linux install.sh script (no live network installs)."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / 'install.sh'


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess environment without pytest ``PYTHONPATH`` leakage."""
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    if extra:
        env.update(extra)
    return env


def _python_via_uv(min_spec: str = '>=3.12') -> str:
    """Resolve a Python interpreter with uv, installing 3.12 when needed (like ``install.sh``)."""
    env = _subprocess_env()
    find = subprocess.run(
        ['uv', 'python', 'find', min_spec],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if find.returncode == 0:
        path = find.stdout.strip()
        if path:
            return path
    install = subprocess.run(
        ['uv', 'python', 'install', '3.12'],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if install.returncode != 0:
        raise AssertionError(install.stdout + install.stderr)
    find = subprocess.run(
        ['uv', 'python', 'find', min_spec],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if find.returncode != 0 or not find.stdout.strip():
        raise AssertionError(find.stdout + find.stderr)
    return find.stdout.strip()


@tag('omcp')
class TestInstallSh(OTestCase):
    """Static and guarded checks for ``install.sh`` without live installs."""

    def test_install_sh_rejects_non_linux_uname(self) -> None:
        """Non-Linux uname exits non-zero and does not install omcp-next."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / 'bin'
            fake_bin.mkdir()
            uname_script = fake_bin / 'uname'
            uname_script.write_text('#!/bin/sh\necho Darwin\n', encoding='utf-8')
            uname_script.chmod(0o755)
            home = tmp_path / 'home'
            home.mkdir()
            env = {
                'HOME': str(home),
                'PATH': os.pathsep.join([str(fake_bin), '/usr/bin', '/bin']),
            }
            with patch.dict(os.environ, env, clear=False):
                completed = subprocess.run(
                    ['bash', str(INSTALL_SH)],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            self.assertNotEqual(completed.returncode, 0)
            self.assertFalse((home / '.local' / 'bin' / 'omcp-next').exists())

    def test_install_sh_requires_linux_uname(self) -> None:
        """The installer checks the kernel name with uname -s and Linux."""
        text = INSTALL_SH.read_text(encoding='utf-8')
        self.assertIn('uname -s', text)
        self.assertIn('Linux', text)

    def test_install_sh_installs_from_omcp_main_archive(self) -> None:
        """The installer downloads the main source archive and uses uv tool install."""
        text = INSTALL_SH.read_text(encoding='utf-8')
        self.assertIn(
            'https://github.com/oivindloe/omcp/archive/refs/heads/main.tar.gz',
            text,
        )
        self.assertIn('tar', text)
        self.assertIn('uv tool install', text)
        self.assertNotIn('git+https://github.com/oivindloe/omcp.git', text)
        self.assertTrue('$HOME/.local/bin' in text or '${HOME}/.local/bin' in text)

    def test_shipped_omcp_package_compiles_on_python_3_12(self) -> None:
        """Shipped ``omcp`` sources must parse on Python 3.12 (``uv tool install`` default)."""
        py312 = _python_via_uv()
        completed = subprocess.run(
            [py312, '-m', 'compileall', '-q', str(REPO_ROOT / 'omcp')],
            capture_output=True,
            text=True,
            check=False,
            env=_subprocess_env(),
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stdout + completed.stderr)

    def test_uv_tool_install_from_tree_without_olib_checkout(self) -> None:
        """uv tool install succeeds when the tree has only an empty olib directory."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            extract_dir = tmp_path / 'tree'
            extract_dir.mkdir()
            archive = subprocess.run(
                ['git', 'archive', '--format=tar', 'HEAD'],
                cwd=REPO_ROOT,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ['tar', '-x', '-C', str(extract_dir)],
                input=archive.stdout,
                check=True,
            )
            init_py = extract_dir / 'omcp' / '__init__.py'
            self.assertTrue(init_py.is_file())
            version_line = next(
                line for line in init_py.read_text(encoding='utf-8').splitlines() if '__version__' in line
            )
            archived_version = version_line.split('=', 1)[1].strip().strip("'\"")
            olib_dir = extract_dir / 'olib'
            olib_dir.mkdir(exist_ok=True)
            for child in olib_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            tool_root = tmp_path / 'uv-tools'
            tool_bin = tmp_path / 'uv-bin'
            tool_bin.mkdir()
            env = _subprocess_env(
                {
                    'UV_TOOL_DIR': str(tool_root),
                    'UV_TOOL_BIN_DIR': str(tool_bin),
                },
            )
            install = subprocess.run(
                ['uv', 'tool', 'install', '--force', '--python', '>=3.12', str(extract_dir)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                install.returncode,
                0,
                msg=install.stdout + install.stderr,
            )
            omcp_next = tool_bin / 'omcp-next'
            self.assertTrue(omcp_next.exists())
            version = subprocess.run(
                [str(omcp_next), '--version'],
                capture_output=True,
                text=True,
                check=False,
                env=_subprocess_env(),
            )
            self.assertEqual(version.returncode, 0, msg=version.stdout + version.stderr)
            self.assertEqual(version.stdout.strip(), f'omcp-next {archived_version}')
            installed_roots = list(tool_root.glob('omcp/lib/python*/site-packages/omcp'))
            self.assertEqual(len(installed_roots), 1)
            probe_dockerfile = installed_roots[0] / 'servers' / 'probe' / 'Dockerfile'
            self.assertTrue(probe_dockerfile.is_file())

            isolated_home = tmp_path / 'install-home'
            isolated_home.mkdir()
            init_env = {**env, 'HOME': str(isolated_home)}
            init_env.pop('XDG_CONFIG_HOME', None)
            init_env.pop('XDG_STATE_HOME', None)
            init_run = subprocess.run(
                [str(omcp_next), 'init'],
                env=init_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_run.returncode, 0, msg=init_run.stdout + init_run.stderr)
            servers_yml = isolated_home / '.config' / 'omcp-next' / 'servers.yml'
            self.assertTrue(servers_yml.is_file())
            catalog_text = servers_yml.read_text(encoding='utf-8')
            self.assertIn('probe', catalog_text)
            self.assertIn('9298', catalog_text)
