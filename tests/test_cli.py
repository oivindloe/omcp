# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the omcp-next CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from omcp.cli import run


def test_help_exits_zero(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--help`` exits zero and documents omcp-next and identity."""
    code = run(["--help"])
    out = capsys.readouterr().out
    assert code == 0
    assert "omcp-next" in out
    assert "identity" in out


def test_short_help_exits_zero(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``-h`` exits zero."""
    assert run(["-h"]) == 0


def test_no_arguments_prints_help_and_exits_zero(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No arguments prints usage including identity and exits zero."""
    code = run([])
    out = capsys.readouterr().out
    assert code == 0
    assert "identity" in out


def test_version_prints_omcp_next_0_1_0(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--version`` prints the locked version line."""
    code = run(["--version"])
    out = capsys.readouterr().out
    assert code == 0
    assert out == "omcp-next 0.1.0\n"


def test_identity_prints_product_command_and_config_home(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``identity`` prints the three locked lines with absolute config_home."""
    expected_home = (isolated_home / ".config" / "omcp-next").resolve()
    code = run(["identity"])
    out = capsys.readouterr().out
    assert code == 0
    assert out == (
        "product: omcp\n"
        "command: omcp-next\n"
        f"config_home: {expected_home}\n"
    )


def test_identity_does_not_create_config_home_or_mcp_home(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``identity`` does not create config or legacy mcp directories."""
    run(["identity"])
    capsys.readouterr()
    assert not (isolated_home / ".config" / "omcp-next").exists()
    assert not (isolated_home / ".mcp").exists()


def test_unknown_argument_exits_nonzero(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unknown arguments exit non-zero."""
    code = run(["not-a-command"])
    assert code != 0


def test_extra_argument_after_version_exits_nonzero(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Extra tokens after ``--version`` exit non-zero."""
    assert run(["--version", "extra"]) != 0


def test_identity_ignores_xdg_config_home(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``identity`` uses ``$HOME/.config/omcp-next``, not ``XDG_CONFIG_HOME``."""
    alternate = isolated_home / "xdg"
    alternate.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(alternate))
    expected = (isolated_home / ".config" / "omcp-next").resolve()
    code = run(["identity"])
    out = capsys.readouterr().out
    assert code == 0
    assert f"config_home: {expected}\n" in out
