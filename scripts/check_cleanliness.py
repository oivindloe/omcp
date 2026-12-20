# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Scan tracked files for secrets and personal references."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

_BEGIN = "-----BEGIN"
_PRIVATE = "PRIVATE" + " KEY"
_END = "-----"
_KNOX = "kn" + "ox"
_YOLO_HOME = "~/" + "yolo"
_YOLO_ABS = "/" + "yolo" + "/"
_CIRCUIT_HOME = "~/" + "circuit"
_CIRCUIT_ABS = "/" + "circuit" + "/"
_MCP_HOME = "~/" + ".mcp"
_LOCAL_MCP = "local" + "-mcp"
_PERSONAL_DOMAIN = "oivindloe" + ".com"

_PRIVATE_KEY = re.compile(
    re.escape(_BEGIN) + r" [A-Z0-9 ]*" + re.escape(_PRIVATE) + re.escape(_END)
)
_LIVE_SECRET = re.compile(
    r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{8,}['\"]"
)
_GITHUB_PAT = re.compile("ghp_" + r"[A-Za-z0-9]{20,}")
_GITHUB_FINE_PAT = re.compile("github_pat_" + r"[A-Za-z0-9_]{20,}")
_AWS_KEY = re.compile("AKIA" + r"[0-9A-Z]{16}")
_SLACK_TOKEN = re.compile("xox" + r"[baprs]-")
_KNOX_REF = re.compile(
    r"(?i)(^|[^A-Za-z0-9_])" + re.escape(_KNOX) + r"([^A-Za-z0-9_]|$)"
)
_PERSONAL_DOMAIN_REF = re.compile(
    r"(?i)(^|[^A-Za-z0-9.-])([A-Za-z0-9-]+\.)*" + re.escape(_PERSONAL_DOMAIN) + r"([^A-Za-z0-9.-]|$)"
)


def _is_git_checkout(root: pathlib.Path) -> bool:
    """Return True when ``root`` is inside a git work tree (including linked worktrees)."""
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0 and probe.stdout.strip() == "true"


def tracked_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Return paths tracked by git, or every file under ``root`` when not a repo."""
    if _is_git_checkout(root):
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        )
        return [root / line for line in completed.stdout.splitlines() if line.strip()]
    return sorted(path for path in root.rglob("*") if path.is_file())


def _line_failure_reason(line: str) -> str | None:
    """Return a short reason when ``line`` violates a cleanliness rule."""
    if _PRIVATE_KEY.search(line):
        return "private key material"
    if _LIVE_SECRET.search(line):
        return "live secret assignment"
    if (
        _GITHUB_PAT.search(line)
        or _GITHUB_FINE_PAT.search(line)
        or _AWS_KEY.search(line)
        or _SLACK_TOKEN.search(line)
    ):
        return "common live token pattern"
    if _KNOX_REF.search(line):
        return "forbidden storage product reference"
    if _YOLO_HOME in line or _YOLO_ABS in line:
        return "personal yolo path"
    if _CIRCUIT_HOME in line or _CIRCUIT_ABS in line:
        return "personal circuit path"
    if _MCP_HOME in line:
        return "legacy mcp home path"
    if _LOCAL_MCP in line:
        return "forbidden compose project name"
    if _PERSONAL_DOMAIN_REF.search(line):
        return "personal domain hostname"
    return None


def failures(root: pathlib.Path) -> list[str]:
    """Return ``path:line: reason`` messages for tracked text files under ``root``."""
    problems: list[str] = []
    for path in tracked_files(root):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        except OSError:
            continue
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = path.as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            reason = _line_failure_reason(line)
            if reason:
                problems.append(f"{relative}:{lineno}: {reason}")
    return problems


def main() -> int:
    """Run the cleanliness check against the repository root and print failures."""
    root = pathlib.Path(__file__).resolve().parents[1]
    found = failures(root)
    for message in found:
        print(message)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
