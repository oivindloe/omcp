# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the repository cleanliness checker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from check_cleanliness import failures  # noqa: E402


def _init_tracked_repo(directory: Path) -> None:
    """Create a git repo and record that it uses a minimal user identity."""
    subprocess.run(["git", "init", "-b", "main"], cwd=directory, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=directory,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "test"],
        cwd=directory,
        check=True,
        capture_output=True,
    )


def _track_text_file(directory: Path, relative: str, body: str) -> None:
    """Write ``body`` into ``relative`` and stage it for ``git ls-files``."""
    target = directory / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", relative], cwd=directory, check=True, capture_output=True)


def test_cleanliness_check_fails_on_private_key_fixture(tmp_path: Path) -> None:
    """A private-key block in a tracked file should fail the cleanliness check."""
    _init_tracked_repo(tmp_path)
    begin = "-----BEGIN"
    kind = "RSA"
    key_label = "PRIVATE" + " KEY"
    end = "-----END"
    body = f"{begin} {kind} {key_label}-----\ndata\n{end} {kind} {key_label}-----\n"
    _track_text_file(tmp_path, "secret.pem", body)
    assert failures(tmp_path)


def test_cleanliness_check_fails_on_knox_fixture(tmp_path: Path) -> None:
    """References to the forbidden storage token should fail the cleanliness check."""
    _init_tracked_repo(tmp_path)
    token = "kn" + "ox"
    _track_text_file(tmp_path, "paths.txt", f"use /opt/{token}/config\n")
    assert failures(tmp_path)


def test_cleanliness_check_fails_on_yolo_and_circuit_path_fixtures(tmp_path: Path) -> None:
    """Personal yolo and circuit paths should fail the cleanliness check."""
    cases = [
        "~/" + "yolo",
        "/" + "yolo" + "/",
        "~/" + "circuit",
        "/" + "circuit" + "/",
    ]
    for index, fragment in enumerate(cases):
        repo = tmp_path / f"repo-{index}"
        repo.mkdir()
        _init_tracked_repo(repo)
        _track_text_file(repo, "note.txt", f"path={fragment}\n")
        assert failures(repo), fragment


def test_cleanliness_check_fails_on_mcp_home_and_compose_project_fixtures(tmp_path: Path) -> None:
    """Legacy mcp home and compose project names should fail the cleanliness check."""
    for index, fragment in enumerate(["~/" + ".mcp", "local" + "-mcp"]):
        repo = tmp_path / f"mcp-{index}"
        repo.mkdir()
        _init_tracked_repo(repo)
        _track_text_file(repo, "stack.txt", f"{fragment}\n")
        assert failures(repo)


def test_cleanliness_check_fails_on_oivindloe_hostname_fixture(tmp_path: Path) -> None:
    """Hostnames under the personal domain should fail the cleanliness check."""
    _init_tracked_repo(tmp_path)
    host = "api." + "oivindloe" + ".com"
    _track_text_file(tmp_path, "url.txt", f"https://{host}/hook\n")
    assert failures(tmp_path)


def test_cleanliness_check_allows_github_owner_and_copyright_name(tmp_path: Path) -> None:
    """GitHub owner slug and copyright name stay allowed in tracked files."""
    _init_tracked_repo(tmp_path)
    body = "repo: oivindloe/omcp\n# Copyright 2026 Øivind Loe\n"
    _track_text_file(tmp_path, "allowed.txt", body)
    assert not failures(tmp_path)


def test_cleanliness_check_fails_on_live_secret_assignment_fixture(tmp_path: Path) -> None:
    """Live secret assignments in tracked files should fail the cleanliness check."""
    _init_tracked_repo(tmp_path)
    field = "api" + "_key"
    secret_value = "x" * 12
    body = f"{field} = '{secret_value}'\n"
    _track_text_file(tmp_path, "config.env", body)
    assert failures(tmp_path)


def test_cleanliness_check_fails_on_common_token_pattern_fixtures(tmp_path: Path) -> None:
    """Common live token prefixes should fail the cleanliness check."""
    cases = [
        "ghp_" + "A" * 24,
        "github_pat_" + "B" * 24,
        "AKIA" + "C" * 16,
        "xox" + "b-" + "D" * 8,
    ]
    for index, token_line in enumerate(cases):
        repo = tmp_path / f"token-{index}"
        repo.mkdir()
        _init_tracked_repo(repo)
        _track_text_file(repo, "tokens.txt", f"{token_line}\n")
        assert failures(repo), token_line[:8]


def test_cleanliness_check_fails_when_allowed_identifier_shares_line_with_forbidden(
    tmp_path: Path,
) -> None:
    """Allowed public identifiers must not suppress forbidden tokens on the same line."""
    _init_tracked_repo(tmp_path)
    personal_path = "~/" + "yolo"
    body = f"repo: oivindloe/omcp backup={personal_path}\n"
    _track_text_file(tmp_path, "mixed.txt", body)
    assert failures(tmp_path)


def test_committed_tree_passes_cleanliness_check() -> None:
    """The omcp worktree must pass the cleanliness check."""
    assert not failures(REPO_ROOT)
