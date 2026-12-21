# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""ClickUp REST v2 client and task-id parsing helpers."""

import os
import re
from typing import Any
from urllib.parse import quote, urlparse

import httpx

DEFAULT_BASE_URL = 'https://api.clickup.com/api/v2'
DEFAULT_TIMEOUT_SEC = 20.0
DEFAULT_MAX_RESPONSE_BYTES = 2_000_000

# Bare ClickUp custom task ids (e.g. 868kbhjvp) and shared custom ids.
_BARE_TASK_ID_RE = re.compile(r'^[A-Za-z0-9_-]+$')
# Path segments under /t/<id> on app.clickup.com (and similar).
_URL_TASK_ID_RE = re.compile(r'/t/([A-Za-z0-9_-]+)')


class ClickUpClientError(Exception):
    """Raised for invalid task refs or non-success ClickUp API responses."""


def parse_task_id(task_ref: str) -> str:
    """Extract a ClickUp task id from a bare id or app.clickup.com task URL.

    Accepts bare ids like ``868kbhjvp`` and URLs like
    ``https://app.clickup.com/t/868kbhjvp`` (optional query/trailing path).
    Raises ``ClickUpClientError`` when the ref is empty or cannot be parsed.
    """
    ref = (task_ref or '').strip()
    if not ref:
        raise ClickUpClientError('task_ref is empty')

    if _BARE_TASK_ID_RE.fullmatch(ref) and '/' not in ref and '://' not in ref:
        return ref

    parsed = urlparse(ref)
    if parsed.scheme and parsed.netloc:
        match = _URL_TASK_ID_RE.search(parsed.path)
        if match:
            return match.group(1)
        raise ClickUpClientError(f'could not parse task id from URL: {task_ref!r}')

    # Handle path-only or junk that still looks like /t/<id>
    match = _URL_TASK_ID_RE.search(ref)
    if match:
        return match.group(1)

    raise ClickUpClientError(f'invalid task_ref: {task_ref!r}')


def _extract_api_message(response: httpx.Response) -> str:
    """Pull err/ECODE/message from a ClickUp JSON error body when present."""
    parts: list[str] = []
    try:
        body = response.json()
    except ValueError:
        # Non-JSON or empty bodies — fall back to truncated response text.
        text = (response.text or '').strip()
        return text[:500] if text else ''

    except TypeError:
        # Non-JSON or empty bodies — fall back to truncated response text.
        text = (response.text or '').strip()
        return text[:500] if text else ''

    if isinstance(body, dict):
        for key in ('err', 'ECODE', 'message'):
            value = body.get(key)
            if value is not None and str(value).strip():
                parts.append(f'{key}={value}')
    return '; '.join(parts)


def _format_http_error(response: httpx.Response) -> str:
    """Build a non-empty ClickUpClientError message for a non-2xx response."""
    status = response.status_code
    api_msg = _extract_api_message(response)
    pieces = [f'ClickUp API HTTP {status}']
    if api_msg:
        pieces.append(api_msg)

    if status in (401, 403):
        pieces.append('check CLICKUP_ACCESS_TOKEN and your catalog token_file')

    if status == 429:
        for header in (
            'X-RateLimit-Limit',
            'X-RateLimit-Remaining',
            'X-RateLimit-Reset',
        ):
            value = response.headers.get(header)
            if value is not None:
                pieces.append(f'{header}={value}')

    return ': '.join(pieces) if len(pieces) == 1 else f'{pieces[0]}: ' + ', '.join(pieces[1:])


def _bracket_list_params(name: str, values: list[Any] | None) -> list[tuple[str, str]]:
    """Encode ClickUp array query keys as ``name[]=v1&name[]=v2`` tuples for httpx."""
    if not values:
        return []
    key = name if name.endswith('[]') else f'{name}[]'
    return [(key, str(v)) for v in values]


class ClickUpClient:
    """Thin httpx wrapper around ClickUp REST API v2 (personal token auth)."""

    def __init__(
        self,
        token: str,
        workspace_id: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        """Create a client with raw ``Authorization: {token}`` (no Bearer prefix)."""
        self.token = token
        self.workspace_id = workspace_id
        self.base_url = base_url.rstrip('/')
        self.timeout_sec = timeout_sec
        self.max_response_bytes = max_response_bytes
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_sec,
            headers={'Authorization': token},
        )

    @classmethod
    def from_env(cls) -> ClickUpClient:
        """Build a client from CLICKUP_* environment variables.

        Requires ``CLICKUP_ACCESS_TOKEN`` and ``CLICKUP_WORKSPACE_ID``.
        Optional: ``CLICKUP_API_BASE``, ``CLICKUP_TIMEOUT_SEC``, ``CLICKUP_MAX_RESPONSE_BYTES``.
        """
        token = os.environ.get('CLICKUP_ACCESS_TOKEN', '').strip()
        if not token:
            raise ClickUpClientError('CLICKUP_ACCESS_TOKEN is not set')
        workspace_id = os.environ.get('CLICKUP_WORKSPACE_ID', '').strip()
        if not workspace_id:
            raise ClickUpClientError('CLICKUP_WORKSPACE_ID is not set')
        base_url = os.environ.get('CLICKUP_API_BASE', DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        timeout_raw = os.environ.get('CLICKUP_TIMEOUT_SEC', '').strip()
        timeout_sec = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT_SEC
        max_raw = os.environ.get('CLICKUP_MAX_RESPONSE_BYTES', '').strip()
        max_response_bytes = int(max_raw) if max_raw else DEFAULT_MAX_RESPONSE_BYTES
        return cls(
            token,
            workspace_id,
            base_url=base_url,
            timeout_sec=timeout_sec,
            max_response_bytes=max_response_bytes,
        )

    def close(self) -> None:
        """Close the underlying httpx client."""
        self._http.close()

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Issue an HTTP request and return parsed JSON, or raise on non-2xx.

        ``path`` should be absolute under the API base (e.g. ``/task/{id}``).
        Extra kwargs are forwarded to ``httpx.Client.request``.
        """
        if not path.startswith('/'):
            path = '/' + path
        response = self._http.request(method, path, **kwargs)
        if response.status_code < 200 or response.status_code >= 300:
            raise ClickUpClientError(_format_http_error(response))
        content = response.content or b''
        if len(content) > self.max_response_bytes:
            raise ClickUpClientError(
                f'ClickUp response too large: {len(content)} bytes '
                f'(limit {self.max_response_bytes}; set CLICKUP_MAX_RESPONSE_BYTES)'
            )
        if response.status_code == 204 or not content:
            return None
        return response.json()

    # --- Convenience wrappers used by Task 3 tools ---

    def get_task(self, task_id: str, **params: Any) -> Any:
        """GET /task/{task_id}."""
        return self.request('GET', f'/task/{task_id}', params=params or None)

    def create_task(self, list_id: str, payload: dict[str, Any]) -> Any:
        """POST /list/{list_id}/task."""
        return self.request('POST', f'/list/{list_id}/task', json=payload)

    def update_task(self, task_id: str, payload: dict[str, Any]) -> Any:
        """PUT /task/{task_id}."""
        return self.request('PUT', f'/task/{task_id}', json=payload)

    def get_list(self, list_id: str, **params: Any) -> Any:
        """GET /list/{list_id}."""
        return self.request('GET', f'/list/{list_id}', params=params or None)

    def list_space_tags(self, space_id: str) -> Any:
        """GET /space/{space_id}/tag."""
        return self.request('GET', f'/space/{space_id}/tag')

    def list_custom_fields(self, list_id: str) -> Any:
        """GET /list/{list_id}/field."""
        return self.request('GET', f'/list/{list_id}/field')

    def get_task_comments(self, task_id: str, **params: Any) -> Any:
        """GET /task/{task_id}/comment."""
        return self.request('GET', f'/task/{task_id}/comment', params=params or None)

    def create_task_comment(self, task_id: str, payload: dict[str, Any]) -> Any:
        """POST /task/{task_id}/comment."""
        return self.request('POST', f'/task/{task_id}/comment', json=payload)

    def add_tag(self, task_id: str, tag_name: str) -> Any:
        """POST /task/{task_id}/tag/{tag_name} (tag name is path-quoted)."""
        encoded = quote(tag_name, safe='')
        return self.request('POST', f'/task/{task_id}/tag/{encoded}')

    def remove_tag(self, task_id: str, tag_name: str) -> Any:
        """DELETE /task/{task_id}/tag/{tag_name} (tag name is path-quoted)."""
        encoded = quote(tag_name, safe='')
        return self.request('DELETE', f'/task/{task_id}/tag/{encoded}')

    def set_custom_field(self, task_id: str, field_id: str, value: Any) -> Any:
        """POST /task/{task_id}/field/{field_id} with ``{\"value\": value}``."""
        return self.request('POST', f'/task/{task_id}/field/{field_id}', json={'value': value})

    def list_team_tasks(
        self,
        *,
        list_ids: list[str] | None = None,
        space_ids: list[str] | None = None,
        statuses: list[str] | None = None,
        include_closed: bool = False,
        page: int = 0,
        **extra: Any,
    ) -> Any:
        """GET /team/{workspace_id}/task with ClickUp ``name[]`` array query params."""
        params: list[tuple[str, str]] = [
            ('include_closed', 'true' if include_closed else 'false'),
            ('page', str(page)),
        ]
        params.extend(_bracket_list_params('list_ids', list_ids))
        params.extend(_bracket_list_params('space_ids', space_ids))
        params.extend(_bracket_list_params('statuses', statuses))
        for key, value in extra.items():
            if value is None:
                continue
            params.append((key, str(value)))
        return self.request('GET', f'/team/{self.workspace_id}/task', params=params)

    def get_spaces(self, **params: Any) -> Any:
        """GET /team/{workspace_id}/space."""
        return self.request('GET', f'/team/{self.workspace_id}/space', params=params or None)

    def get_folders(self, space_id: str, **params: Any) -> Any:
        """GET /space/{space_id}/folder."""
        return self.request('GET', f'/space/{space_id}/folder', params=params or None)

    def get_folderless_lists(self, space_id: str, **params: Any) -> Any:
        """GET /space/{space_id}/list (lists not in a folder)."""
        return self.request('GET', f'/space/{space_id}/list', params=params or None)

    def get_lists_in_folder(self, folder_id: str, **params: Any) -> Any:
        """GET /folder/{folder_id}/list."""
        return self.request('GET', f'/folder/{folder_id}/list', params=params or None)
