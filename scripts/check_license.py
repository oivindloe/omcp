# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Verify LICENSE and Apache-2.0 source headers in the omcp tree."""

from __future__ import annotations

import pathlib
import sys

APACHE_HEADER_LINES: tuple[str, ...] = (
    "# Copyright 2026 Øivind Loe",
    "# SPDX-License-Identifier: Apache-2.0",
    "# Licensed under the Apache License, Version 2.0 (the \"License\");",
    "# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.",
    "# ~",
)

_SKIP_DIR_NAMES = frozenset({".venv", ".worktrees", ".git"})


def _iter_source_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Return ``.py`` and ``.sh`` files under ``root``, skipping ignored directories."""
    found: list[pathlib.Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".sh"}:
            continue
        if any(part in _SKIP_DIR_NAMES for part in path.relative_to(root).parts):
            continue
        found.append(path)
    return sorted(found)


def _header_start_index(lines: list[str]) -> int:
    """Return the line index where the shared header must begin (after an optional shebang)."""
    if lines and lines[0].startswith("#!"):
        return 1
    return 0


def _source_header_problems(path: pathlib.Path) -> list[str]:
    """Return problems with the Apache header on a single source file."""
    rel = path.as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"{rel}: cannot read source file: {exc}"]
    lines = text.splitlines()
    start = _header_start_index(lines)
    prefix = "\n".join(lines[: start + len(APACHE_HEADER_LINES)])
    if "All Rights Reserved" in prefix:
        return [f"{rel}: proprietary header is not allowed"]
    block = lines[start : start + len(APACHE_HEADER_LINES)]
    if block != list(APACHE_HEADER_LINES):
        if not any("SPDX-License-Identifier" in line for line in lines[: start + 10]):
            return [f"{rel}: missing SPDX-License-Identifier header line"]
        return [f"{rel}: missing or incorrect Apache-2.0 source header"]
    return []


def failures(root: pathlib.Path) -> list[str]:
    """Return one message per LICENSE or source-header problem under ``root``."""
    problems: list[str] = []
    license_path = root / "LICENSE"
    if not license_path.is_file():
        problems.append("LICENSE is missing")
        return problems
    text = license_path.read_text(encoding="utf-8")
    if "Apache License" not in text:
        problems.append("LICENSE does not contain 'Apache License'")
    if "Version 2.0, January 2004" not in text:
        problems.append("LICENSE does not contain 'Version 2.0, January 2004'")
    if problems:
        return problems
    for path in _iter_source_files(root):
        problems.extend(_source_header_problems(path))
    return problems


def main() -> int:
    """Run the license check against the repository root and print failures."""
    root = pathlib.Path(__file__).resolve().parents[1]
    found = failures(root)
    for message in found:
        print(message)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
