# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the Linux install.sh script (no live network installs)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


def test_install_sh_rejects_non_linux_uname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-Linux uname exits non-zero and does not install omcp-next."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uname_script = fake_bin / "uname"
    uname_script.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    uname_script.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.pathsep.join([str(fake_bin), "/usr/bin", "/bin"]))
    completed = subprocess.run(
        ["bash", str(INSTALL_SH)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
    assert not (home / ".local" / "bin" / "omcp-next").exists()


def test_install_sh_requires_linux_uname() -> None:
    """The installer checks the kernel name with uname -s and Linux."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "uname -s" in text
    assert "Linux" in text


def test_install_sh_installs_from_omcp_main() -> None:
    """The installer pins uv tool install to the public main branch URL."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "git+https://github.com/oivindloe/omcp.git@main" in text
    assert "$HOME/.local/bin" in text or "${HOME}/.local/bin" in text
