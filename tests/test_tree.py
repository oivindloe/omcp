# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Ensure the public omcp repository stays free of private runtime files."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_FORBIDDEN_BASENAMES = frozenset(
    {"servers.yml", "Dockerfile", "docker-compose.yml", "compose.yml"}
)


def _tracked_files() -> list[str]:
    """Return paths tracked in the omcp git repository."""
    completed = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _forbidden_reason(path: str) -> str | None:
    """Return a short label when ``path`` must not appear in the public tree."""
    basename = path.rsplit("/", 1)[-1]
    if basename in _FORBIDDEN_BASENAMES:
        return basename
    if path == "olib" or path.startswith("olib/"):
        return "olib"
    if path == "services/mcp" or path.startswith("services/mcp/"):
        return "services/mcp"
    return None


def test_public_tree_omits_catalog_runtime_and_olib() -> None:
    """Tracked files must not include catalog, Docker runtime, olib, or services/mcp."""
    violations: list[str] = []
    for tracked in _tracked_files():
        reason = _forbidden_reason(tracked)
        if reason:
            violations.append(f"{tracked} ({reason})")
    assert not violations, "forbidden paths in public tree: " + ", ".join(violations)
