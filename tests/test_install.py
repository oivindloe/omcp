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
            env = {
                **os.environ,
                'UV_TOOL_DIR': str(tool_root),
                'UV_TOOL_BIN_DIR': str(tool_bin),
            }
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
            )
            self.assertEqual(version.returncode, 0, msg=version.stdout + version.stderr)
            self.assertEqual(version.stdout.strip(), 'omcp-next 0.3.0')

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
