# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Pure tool functions that wrap ClickUpClient for the local-clickup MCP server."""

import os
from typing import Any

from .client import ClickUpClient, parse_task_id
from .schema_types import AssigneeList, CustomFieldValue


def get_task(client: ClickUpClient, task_ref: str) -> Any:
    """Fetch a single task by bare id or ClickUp task URL."""
    task_id = parse_task_id(task_ref)
    return client.get_task(task_id)


def search_tasks(
    client: ClickUpClient,
    *,
    list_ids: list[str] | None = None,
    space_ids: list[str] | None = None,
    statuses: list[str] | None = None,
    include_closed: bool = False,
    page: int = 0,
) -> Any:
    """Search/filter team tasks in the client's workspace.

    Optional filters are forwarded to ``GET /team/{workspace}/task`` using
    ClickUp ``list_ids[]`` / ``space_ids[]`` / ``statuses[]`` query encoding.
    """
    return client.list_team_tasks(
        list_ids=list_ids,
        space_ids=space_ids,
        statuses=statuses,
        include_closed=include_closed,
        page=page,
    )


def _summarize_list(raw: dict[str, Any]) -> dict[str, str]:
    """Keep id/name only so hierarchy responses stay bounded."""
    return {
        'id': str(raw.get('id', '')),
        'name': str(raw.get('name', '')),
    }


DEFAULT_HIERARCHY_MAX_SPACES = 40


def get_workspace_hierarchy(
    client: ClickUpClient,
    *,
    max_spaces: int | None = None,
) -> dict[str, Any]:
    """Build a bounded spaces → folders → lists summary for navigation.

    Uses the client helpers for spaces, folders, and folderless lists.
    Returns ids and names only — no task dumps. Caps spaces (default 40 /
    ``CLICKUP_HIERARCHY_MAX_SPACES``) to limit REST fan-out against rate limits.
    """
    if max_spaces is None:
        raw = os.environ.get('CLICKUP_HIERARCHY_MAX_SPACES', '').strip()
        max_spaces = int(raw) if raw else DEFAULT_HIERARCHY_MAX_SPACES

    spaces_payload = client.get_spaces() or {}
    raw_spaces = spaces_payload.get('spaces', []) if isinstance(spaces_payload, dict) else []
    truncated = False
    if isinstance(raw_spaces, list) and len(raw_spaces) > max_spaces:
        raw_spaces = raw_spaces[:max_spaces]
        truncated = True

    spaces_out: list[dict[str, Any]] = []

    for space in raw_spaces:
        if not isinstance(space, dict):
            continue
        space_id = str(space.get('id', ''))
        folders_payload = client.get_folders(space_id) or {}
        raw_folders = folders_payload.get('folders', []) if isinstance(folders_payload, dict) else []
        folders_out: list[dict[str, Any]] = []
        for folder in raw_folders:
            if not isinstance(folder, dict):
                continue
            # Folder payloads often embed lists; fall back to a folder lists call if needed.
            embedded = folder.get('lists')
            if isinstance(embedded, list):
                list_items = embedded
            else:
                lists_payload = client.get_lists_in_folder(str(folder.get('id', ''))) or {}
                list_items = lists_payload.get('lists', []) if isinstance(lists_payload, dict) else []
            folders_out.append(
                {
                    'id': str(folder.get('id', '')),
                    'name': str(folder.get('name', '')),
                    'lists': [_summarize_list(item) for item in list_items if isinstance(item, dict)],
                }
            )

        folderless_payload = client.get_folderless_lists(space_id) or {}
        raw_folderless = folderless_payload.get('lists', []) if isinstance(folderless_payload, dict) else []
        spaces_out.append(
            {
                'id': space_id,
                'name': str(space.get('name', '')),
                'folders': folders_out,
                'folderless_lists': [_summarize_list(item) for item in raw_folderless if isinstance(item, dict)],
            }
        )

    result: dict[str, Any] = {
        'workspace_id': client.workspace_id,
        'spaces': spaces_out,
    }
    if truncated:
        result['truncated'] = True
        result['max_spaces'] = max_spaces
    return result


def get_list(client: ClickUpClient, list_id: str) -> Any:
    """Fetch list details (including statuses from the API response)."""
    return client.get_list(list_id)


def list_tags(client: ClickUpClient, space_id: str) -> Any:
    """List tags available on a space."""
    return client.list_space_tags(space_id)


def list_custom_fields(client: ClickUpClient, list_id: str) -> Any:
    """List custom fields defined for a list."""
    return client.list_custom_fields(list_id)


def get_task_comments(client: ClickUpClient, task_ref: str) -> Any:
    """Fetch comments for a task by bare id or ClickUp URL."""
    task_id = parse_task_id(task_ref)
    return client.get_task_comments(task_id)


def create_task(
    client: ClickUpClient,
    list_id: str,
    name: str,
    description: str | None = None,
    status: str | None = None,
    assignees: AssigneeList | None = None,
) -> Any:
    """Create a task in a list; optional fields are omitted when None."""
    payload: dict[str, Any] = {'name': name}
    if description is not None:
        payload['description'] = description
    if status is not None:
        payload['status'] = status
    if assignees is not None:
        payload['assignees'] = assignees
    return client.create_task(list_id, payload)


def update_task(client: ClickUpClient, task_ref: str, **fields: Any) -> Any:
    """Partially update a task; only kwargs provided are sent in the payload.

    A bare ``assignees`` list is rewritten to ClickUp's update shape
    ``{\"add\": [...], \"rem\": []}``. Prefer ``assignees_add`` /
    ``assignees_rem`` when both directions are needed.
    """
    task_id = parse_task_id(task_ref)
    payload = dict(fields)
    assignees_add = payload.pop('assignees_add', None)
    assignees_rem = payload.pop('assignees_rem', None)
    if assignees_add is not None or assignees_rem is not None:
        payload['assignees'] = {
            'add': list(assignees_add or []),
            'rem': list(assignees_rem or []),
        }
    elif 'assignees' in payload and isinstance(payload['assignees'], list):
        payload['assignees'] = {'add': list(payload['assignees']), 'rem': []}
    return client.update_task(task_id, payload)


def add_tag_to_task(client: ClickUpClient, task_ref: str, tag_name: str) -> Any:
    """Add a tag to a task by bare id or ClickUp URL."""
    task_id = parse_task_id(task_ref)
    return client.add_tag(task_id, tag_name)


def remove_tag_from_task(client: ClickUpClient, task_ref: str, tag_name: str) -> Any:
    """Remove a tag from a task by bare id or ClickUp URL."""
    task_id = parse_task_id(task_ref)
    return client.remove_tag(task_id, tag_name)


def set_custom_field(
    client: ClickUpClient,
    task_ref: str,
    field_id: str,
    value: CustomFieldValue,
) -> Any:
    """Set a custom field value on a task."""
    task_id = parse_task_id(task_ref)
    return client.set_custom_field(task_id, field_id, value)


def create_task_comment(client: ClickUpClient, task_ref: str, comment_text: str) -> Any:
    """Post a comment on a task by bare id or ClickUp URL."""
    task_id = parse_task_id(task_ref)
    return client.create_task_comment(task_id, {'comment_text': comment_text})
