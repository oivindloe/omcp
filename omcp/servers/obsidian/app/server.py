# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP Streamable HTTP server for one Obsidian vault."""

import os
from pathlib import Path
from typing import cast

from fastmcp import FastMCP  # pylint: disable=import-error
from http_run import run_http  # pylint: disable=import-error
from tool_guard import run_tool  # pylint: disable=import-error

from .vault import Vault

mcp = FastMCP('obsidian')


def _vault() -> Vault:
    """Open the vault mounted for this process."""
    return Vault(Path(os.environ.get('OBSIDIAN_VAULT', '/vault')))


@mcp.tool()
def list_directory(path: str = '') -> dict[str, object]:
    """List one directory inside the vault. An empty path is the vault root."""
    return cast(dict[str, object], run_tool(lambda: _vault().list_directory(path), tool='list_directory'))


@mcp.tool()
def read_file(path: str) -> dict[str, object]:
    """Read one vault file as UTF-8 text or base64."""
    return cast(dict[str, object], run_tool(lambda: _vault().read_file(path), tool='read_file'))


@mcp.tool()
def write_file(path: str, content: str) -> dict[str, object]:
    """Create or replace one UTF-8 file. The parent directory must exist."""
    return cast(dict[str, object], run_tool(lambda: _vault().write_file(path, content), tool='write_file'))


@mcp.tool()
def edit_file(path: str, old: str, new: str) -> dict[str, object]:
    """Replace the single occurrence of old text in one existing file."""
    return cast(dict[str, object], run_tool(lambda: _vault().edit_file(path, old, new), tool='edit_file'))


@mcp.tool()
def append_file(path: str, content: str) -> dict[str, object]:
    """Append UTF-8 text, creating the file when it is missing."""
    return cast(dict[str, object], run_tool(lambda: _vault().append_file(path, content), tool='append_file'))


@mcp.tool()
def search(query: str, kind: str) -> dict[str, object]:
    """Search filenames or file contents. kind is filename or content."""
    return cast(dict[str, object], run_tool(lambda: _vault().search(query, kind), tool='search'))


@mcp.tool()
def create_directory(path: str) -> dict[str, object]:
    """Create a directory and any missing parents inside the vault."""
    return cast(dict[str, object], run_tool(lambda: _vault().create_directory(path), tool='create_directory'))


@mcp.tool()
def remove_empty_directory(path: str) -> dict[str, object]:
    """Remove one empty directory. Refuses the vault root and non-empty directories."""
    return cast(
        dict[str, object],
        run_tool(lambda: _vault().remove_empty_directory(path), tool='remove_empty_directory'),
    )


def run_server() -> None:
    """Run the vault server on the catalog port from ``MCP_HTTP_PORT``."""
    raw_port = os.environ.get('MCP_HTTP_PORT')
    if raw_port is None or not raw_port.strip():
        raise RuntimeError('MCP_HTTP_PORT must be set')
    port = int(raw_port)
    run_http(mcp, host='0.0.0.0', port=port)  # nosec B104


if __name__ == '__main__':
    run_server()
