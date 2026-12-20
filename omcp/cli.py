# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""omcp-next command-line interface."""

from __future__ import annotations

import sys

from omcp import __version__
from omcp.paths import config_home

USAGE = """\
usage: omcp-next [--help] [--version] [identity]

omcp-next — public omcp CLI

commands:
  identity    print product name, command name, and config directory
"""


def _reject_extra_args(args: list[str]) -> int | None:
    """Return exit code 1 when ``args`` has tokens after the recognized command."""
    if len(args) > 1:
        print(f"omcp-next: unexpected argument: {args[1]}", file=sys.stderr)
        return 1
    return None


def run(argv: list[str] | None = None) -> int:
    """Execute omcp-next with ``argv`` (default: ``sys.argv[1:]``)."""
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(USAGE, end="")
        return 0
    if args[0] in ("--help", "-h"):
        extra = _reject_extra_args(args)
        if extra is not None:
            return extra
        print(USAGE, end="")
        return 0
    if args[0] == "--version":
        extra = _reject_extra_args(args)
        if extra is not None:
            return extra
        print(f"omcp-next {__version__}")
        return 0
    if args[0] == "identity":
        extra = _reject_extra_args(args)
        if extra is not None:
            return extra
        home = config_home()
        print("product: omcp")
        print("command: omcp-next")
        print(f"config_home: {home}")
        return 0
    print(f"omcp-next: unknown argument: {args[0]}", file=sys.stderr)
    return 1


def main() -> None:
    """Console entry point; exits with the status from :func:`run`."""
    raise SystemExit(run())
