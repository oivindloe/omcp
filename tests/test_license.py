# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the Apache-2.0 LICENSE file checker."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from check_license import failures  # noqa: E402


def test_license_check_fails_when_license_missing(tmp_path: Path) -> None:
    """Missing LICENSE should be reported by failures()."""
    assert failures(tmp_path)


def test_license_check_fails_when_license_is_not_apache(tmp_path: Path) -> None:
    """A non-Apache LICENSE should be reported by failures()."""
    (tmp_path / "LICENSE").write_text("All Rights Reserved\n", encoding="utf-8")
    assert failures(tmp_path)


def test_committed_license_is_apache_2() -> None:
    """The repository LICENSE must pass the checker."""
    assert (REPO_ROOT / "LICENSE").is_file()
    assert not failures(REPO_ROOT)


def _write_minimal_apache_license(directory: Path) -> None:
    """Write a LICENSE file that satisfies the Apache 2.0 file check."""
    (directory / "LICENSE").write_text(
        "Apache License\nVersion 2.0, January 2004\n",
        encoding="utf-8",
    )


def test_license_check_fails_when_python_file_lacks_header(tmp_path: Path) -> None:
    """Python sources without the shared header should fail the check."""
    _write_minimal_apache_license(tmp_path)
    (tmp_path / "pkg.py").write_text('"""no header."""\n', encoding="utf-8")
    assert failures(tmp_path)


def test_license_check_fails_when_shell_file_lacks_header(tmp_path: Path) -> None:
    """Shell scripts must have the shared header immediately after an optional shebang."""
    _write_minimal_apache_license(tmp_path)
    (tmp_path / "tool.sh").write_text("#!/usr/bin/env bash\nset -e\n", encoding="utf-8")
    assert failures(tmp_path)


def test_committed_sources_have_apache_headers() -> None:
    """Every committed Python and shell file must carry the shared header."""
    assert not failures(REPO_ROOT)
