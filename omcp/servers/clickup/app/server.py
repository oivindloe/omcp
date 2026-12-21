# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP HTTP server for ClickUp REST tools."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP
from http_run import run_http  # pylint: disable=import-error
from tool_guard import run_tool

from . import tools
from .client import ClickUpClient
from .schema_types import AssigneeList, CustomFieldValue

# Process-scoped client avoids leaking file descriptors through per-call clients.
_shared_client: ClickUpClient | None = None


@asynccontextmanager
async def _clickup_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Yield server state; close the shared httpx client on shutdown."""
    try:
        yield {}
    finally:
        _close_shared_client()


mcp = FastMCP('clickup', lifespan=_clickup_lifespan)


def _client() -> ClickUpClient:
    """Return a process-scoped ClickUpClient built from env (lazy singleton)."""
    global _shared_client
    if _shared_client is None:
        _shared_client = ClickUpClient.from_env()
    return _shared_client


def _close_shared_client() -> None:
    """Close and clear the shared ClickUp httpx client (shutdown / tests)."""
    global _shared_client
    if _shared_client is not None:
        _shared_client.close()
        _shared_client = None


def _reset_shared_client_for_tests() -> None:
    """Test alias for ``_close_shared_client``."""
    _close_shared_client()


def _call(fn: Any, *args: Any, tool: str, **kwargs: Any) -> Any:
    """Run a tools.py function via shared run_tool (structured failure, no raise)."""

    def body() -> Any:
        return fn(_client(), *args, **kwargs)

    return run_tool(body, tool=tool)


@mcp.tool()
def clickup_get_task(task_ref: str):
    """Fetch a single ClickUp task by bare id or task URL."""
    return _call(tools.get_task, task_ref, tool='clickup_get_task')


@mcp.tool()
def clickup_search_tasks(
    list_ids: list[str] | None = None,
    space_ids: list[str] | None = None,
    statuses: list[str] | None = None,
    include_closed: bool = False,
    page: int = 0,
):
    """Search/filter tasks in the configured ClickUp workspace."""
    return _call(
        tools.search_tasks,
        list_ids=list_ids,
        space_ids=space_ids,
        statuses=statuses,
        include_closed=include_closed,
        page=page,
        tool='clickup_search_tasks',
    )


@mcp.tool()
def clickup_get_workspace_hierarchy():
    """Return spaces → folders → lists navigation summary for the workspace."""
    return _call(tools.get_workspace_hierarchy, tool='clickup_get_workspace_hierarchy')


@mcp.tool()
def clickup_get_list(list_id: str):
    """Fetch list details including available statuses."""
    return _call(tools.get_list, list_id, tool='clickup_get_list')


@mcp.tool()
def clickup_list_tags(space_id: str):
    """List tags available on a ClickUp space."""
    return _call(tools.list_tags, space_id, tool='clickup_list_tags')


@mcp.tool()
def clickup_list_custom_fields(list_id: str):
    """List custom fields defined for a ClickUp list."""
    return _call(tools.list_custom_fields, list_id, tool='clickup_list_custom_fields')


@mcp.tool()
def clickup_get_task_comments(task_ref: str):
    """Fetch comments for a task by bare id or ClickUp URL."""
    return _call(tools.get_task_comments, task_ref, tool='clickup_get_task_comments')


@mcp.tool()
def clickup_create_task(
    list_id: str,
    name: str,
    description: str | None = None,
    status: str | None = None,
    assignees: AssigneeList | None = None,
):
    """Create a task in a list; optional fields are omitted when unset."""
    return _call(
        tools.create_task,
        list_id,
        name,
        description=description,
        status=status,
        assignees=assignees,
        tool='clickup_create_task',
    )


@mcp.tool()
def clickup_update_task(
    task_ref: str,
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    assignees: AssigneeList | None = None,
    assignees_add: AssigneeList | None = None,
    assignees_rem: AssigneeList | None = None,
):
    """Partially update a task; only provided fields are sent.

    A bare ``assignees`` list becomes ``{\"add\": assignees, \"rem\": []}``.
    Use ``assignees_add`` / ``assignees_rem`` for explicit add/remove.
    """
    fields: dict[str, Any] = {}
    if name is not None:
        fields['name'] = name
    if description is not None:
        fields['description'] = description
    if status is not None:
        fields['status'] = status
    if assignees_add is not None or assignees_rem is not None:
        fields['assignees_add'] = assignees_add
        fields['assignees_rem'] = assignees_rem
    elif assignees is not None:
        fields['assignees'] = assignees
    return _call(tools.update_task, task_ref, tool='clickup_update_task', **fields)


@mcp.tool()
def clickup_add_tag_to_task(task_ref: str, tag_name: str):
    """Add a tag to a task by bare id or ClickUp URL."""
    return _call(tools.add_tag_to_task, task_ref, tag_name, tool='clickup_add_tag_to_task')


@mcp.tool()
def clickup_remove_tag_from_task(task_ref: str, tag_name: str):
    """Remove a tag from a task by bare id or ClickUp URL."""
    return _call(tools.remove_tag_from_task, task_ref, tag_name, tool='clickup_remove_tag_from_task')


@mcp.tool()
def clickup_set_custom_field(task_ref: str, field_id: str, value: CustomFieldValue):
    """Set a custom field value on a task."""
    return _call(tools.set_custom_field, task_ref, field_id, value, tool='clickup_set_custom_field')


@mcp.tool()
def clickup_create_task_comment(task_ref: str, comment_text: str):
    """Post a comment on a task by bare id or ClickUp URL."""
    return _call(tools.create_task_comment, task_ref, comment_text, tool='clickup_create_task_comment')


def run_server() -> None:
    """Serve ClickUp tools on the catalog port from ``MCP_HTTP_PORT``."""
    raw_port = os.environ.get('MCP_HTTP_PORT')
    if raw_port is None or not raw_port.strip():
        raise RuntimeError('MCP_HTTP_PORT must be set')
    port = int(raw_port)
    run_http(mcp, host='0.0.0.0', port=port)  # nosec B104


if __name__ == '__main__':
    run_server()
