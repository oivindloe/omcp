# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""First-party MCP stdio bridge that enforces tool allow/deny regex policies.

Allow and deny patterns are trusted operator configuration: they are compiled
with the standard library regex engine and are not treated as untrusted input.
"""

import asyncio
import json
import os
import re
from dataclasses import dataclass
from re import Pattern
from typing import Self

from mcp import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server
from mcp_proxy.proxy_server import create_proxy_server


@dataclass(frozen=True)
class ToolPolicy:
    """Decide whether complete MCP tool names pass configured regex rules."""

    allow_patterns: tuple[Pattern[str], ...]
    deny_patterns: tuple[Pattern[str], ...]

    @classmethod
    def from_json(cls, allow_json: str, deny_json: str) -> Self:
        """Parse and compile JSON arrays, failing closed on malformed input."""
        return cls(
            allow_patterns=_parse_patterns('MCP_TOOL_ALLOW_PATTERNS', allow_json),
            deny_patterns=_parse_patterns('MCP_TOOL_DENY_PATTERNS', deny_json),
        )

    @classmethod
    def from_environment(cls) -> Self:
        """Load policy from env vars, treating missing/blank values as empty lists."""
        return cls.from_json(
            _environment_json('MCP_TOOL_ALLOW_PATTERNS'),
            _environment_json('MCP_TOOL_DENY_PATTERNS'),
        )

    def allows(self, tool_name: str) -> bool:
        """Apply allow selection first and deny overrides second."""
        selected = not self.allow_patterns or any(pattern.fullmatch(tool_name) for pattern in self.allow_patterns)
        denied = any(pattern.fullmatch(tool_name) for pattern in self.deny_patterns)
        return selected and not denied


def _environment_json(name: str) -> str:
    """Return a policy JSON string, defaulting blank/missing values to an empty array."""
    value = os.environ.get(name, '').strip()
    return value if value else '[]'


def _parse_patterns(env_name: str, raw_json: str) -> tuple[Pattern[str], ...]:
    """Decode a JSON string array and compile each entry as a fullmatch regex."""
    try:
        decoded = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f'{env_name} must be valid JSON: {exc}') from exc
    if not isinstance(decoded, list):
        raise ValueError(f'{env_name} must be a JSON array')
    patterns: list[Pattern[str]] = []
    for index, entry in enumerate(decoded):
        if not isinstance(entry, str):
            raise ValueError(f'{env_name} entries must be strings (index {index})')
        try:
            patterns.append(re.compile(entry))
        except re.error as exc:
            raise ValueError(f'{env_name} has invalid regex at index {index}: {exc}') from exc
    return tuple(patterns)


async def install_tool_policy(
    app: Server[object],
    remote_session: ClientSession,
    policy: ToolPolicy,
) -> None:
    """Replace only discovery and invocation handlers with policy checks.

    Assumptions: both ListToolsRequest and CallToolRequest are present, or
    neither is. Missing both means upstream has no tools capability; leave the
    app unchanged. Exactly one present is treated as an inconsistent proxy and
    fails closed with ValueError.
    """
    has_list = types.ListToolsRequest in app.request_handlers
    has_call = types.CallToolRequest in app.request_handlers
    if not has_list and not has_call:
        return
    if has_list != has_call:
        raise ValueError(
            'Proxy must expose both ListToolsRequest and CallToolRequest handlers, '
            f'or neither (list={has_list}, call={has_call})'
        )

    original_call = app.request_handlers[types.CallToolRequest]

    async def list_tools(request: types.ListToolsRequest) -> types.ServerResult:
        """Forward tools/list (including cursor) and drop policy-rejected names."""
        cursor = request.params.cursor if request.params is not None else None
        upstream = await remote_session.list_tools(cursor=cursor)
        visible = [tool for tool in upstream.tools if policy.allows(tool.name)]
        return types.ServerResult(upstream.model_copy(update={'tools': visible}))

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        """Reject blocked tools locally; otherwise invoke the original proxy handler."""
        if not policy.allows(request.params.name):
            return types.ServerResult(
                types.CallToolResult(
                    content=[
                        types.TextContent(
                            type='text',
                            text=f'Tool not found: {request.params.name}',
                        )
                    ],
                    isError=True,
                )
            )
        return await original_call(request)

    app.request_handlers[types.ListToolsRequest] = list_tools
    app.request_handlers[types.CallToolRequest] = call_tool


def _merge_extra_headers(headers: dict[str, str]) -> dict[str, str]:
    """Add MCP_EXTRA_HEADERS_JSON when a vendor needs a second credential header."""
    raw = os.environ.get('MCP_EXTRA_HEADERS_JSON', '').strip()
    if not raw:
        return headers
    try:
        extra = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f'MCP_EXTRA_HEADERS_JSON must be valid JSON: {exc}') from exc
    if not isinstance(extra, dict):
        raise ValueError('MCP_EXTRA_HEADERS_JSON must be a JSON object')
    merged = dict(headers)
    for key, value in extra.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError('MCP_EXTRA_HEADERS_JSON values must be strings')
        merged[key] = value
    return merged


def _required_environment(name: str) -> str:
    """Read a non-empty required environment variable without logging its value."""
    value = os.environ.get(name, '').strip()
    if not value:
        raise ValueError(f'{name} must be set')
    return value


async def run_filtered_bridge() -> None:
    """Connect upstream over Streamable HTTP, wrap tools, and serve over stdio."""
    policy = ToolPolicy.from_environment()
    upstream_url = _required_environment('MCP_UPSTREAM_URL')
    header_name = _required_environment('MCP_AUTH_HEADER_NAME')
    header_value = _required_environment('MCP_AUTH_HEADER_VALUE')
    headers = _merge_extra_headers({header_name: header_value})

    async with streamablehttp_client(url=upstream_url, headers=headers) as streams:
        read, write, _session_id = streams
        async with ClientSession(read, write) as session:
            app = await create_proxy_server(session)
            await install_tool_policy(app, session, policy)
            async with stdio_server() as (read_stream, write_stream):
                await app.run(
                    read_stream,
                    write_stream,
                    app.create_initialization_options(),
                )


def main() -> None:
    """Parse policy and run the authenticated filtered stdio bridge."""
    asyncio.run(run_filtered_bridge())


if __name__ == '__main__':
    main()
