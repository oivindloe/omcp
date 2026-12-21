# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Write private runtime ``.env`` files for Compose interpolation."""

import os
import re
from pathlib import Path


def instance_env_prefix(instance: str) -> str:
    """Return ``OMCP_`` plus the instance id uppercased with hyphens turned into underscores."""
    return 'OMCP_' + instance.upper().replace('-', '_')


_QUOTE_RE = re.compile(r'[\s#"$\n\\]')


def _format_env_line(key: str, value: str) -> str:
    """Format one ``KEY=value`` line, quoting values that need escaping."""
    if _QUOTE_RE.search(value):
        escaped = value.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$').replace('\n', '\\n')
        return f'{key}="{escaped}"'
    return f'{key}={value}'


def write_runtime_env(path: Path, values: dict[str, str]) -> None:
    """Write runtime ``.env`` with mode 0600. Create parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [_format_env_line(key, values[key]) for key in sorted(values)]
    body = '\n'.join(lines)
    if body:
        body += '\n'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    try:
        handle = os.fdopen(fd, 'w', encoding='utf-8')
    except OSError:
        os.close(fd)
        raise
    with handle:
        handle.write(body)
