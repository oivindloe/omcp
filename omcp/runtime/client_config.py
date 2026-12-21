# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Print Cursor and Claude MCP client wiring for selected catalog instances."""

import json

import click

from omcp.catalog import Catalog


def cursor_servers(catalog: Catalog, instances: list[str]) -> dict[str, dict[str, str]]:
    """Return Cursor mcpServers entries for the selected instances."""
    servers: dict[str, dict[str, str]] = {}
    for instance in instances:
        server = catalog.servers[instance]
        servers[instance] = {'url': f'http://localhost:{server.port}/mcp'}
    return servers


def claude_servers(catalog: Catalog, instances: list[str]) -> dict[str, object]:
    """Return Claude mcpServers entries with type http and the same URLs."""
    cursor = cursor_servers(catalog, instances)
    return {
        'mcpServers': {name: {'type': 'http', 'url': cfg['url']} for name, cfg in cursor.items()},
    }


def show_cursor(catalog: Catalog, instances: list[str]) -> None:
    """Print Cursor MCP JSON for the selected instances."""
    payload = {'mcpServers': cursor_servers(catalog, instances)}
    click.echo(json.dumps(payload, indent=2))


def show_claude(catalog: Catalog, instances: list[str]) -> None:
    """Print Claude MCP JSON for the selected instances."""
    click.echo(json.dumps(claude_servers(catalog, instances), indent=2))
