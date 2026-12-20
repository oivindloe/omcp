# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the Linux install.sh script (no live network installs)."""

import os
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

    def test_install_sh_installs_from_omcp_main(self) -> None:
        """The installer pins uv tool install to the public main branch URL."""
        text = INSTALL_SH.read_text(encoding='utf-8')
        self.assertIn('git+https://github.com/oivindloe/omcp.git@main', text)
        self.assertTrue('$HOME/.local/bin' in text or '${HOME}/.local/bin' in text)
