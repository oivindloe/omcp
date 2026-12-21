# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP Streamable HTTP server for the diagnostic probe."""

import os
from typing import cast

from fastmcp import FastMCP  # pylint: disable=import-error
from http_run import run_http  # pylint: disable=import-error
from tool_guard import run_tool  # pylint: disable=import-error

from . import tools

mcp = FastMCP('probe')


@mcp.tool()
def probe_ping() -> dict[str, bool | str] | dict[str, str]:
    """Expose the dependency-free probe response as an MCP tool."""
    return cast('dict[str, bool | str] | dict[str, str]', run_tool(tools.probe_ping, tool='probe_ping'))


def run_server() -> None:
    """Run the probe on the catalog port from ``MCP_HTTP_PORT`` (compose sets this)."""
    port = int(os.environ.get('MCP_HTTP_PORT', '9298'))
    run_http(mcp, host='0.0.0.0', port=port)  # nosec B104


if __name__ == '__main__':
    run_server()
