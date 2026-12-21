# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP tools for cleaned personal Gmail reads and four allowed writes.

Send, trash, and delete are not registered. Success payloads are the projected objects.
Failures use the shared Docs envelope. Calls go through tool_guard, which records
them with call_log, and do not enter an async job registry.
"""

import json
import os
from collections.abc import Callable
from typing import cast

from fastmcp import FastMCP
from googleapiclient.errors import HttpError
from http_run import run_http  # pylint: disable=import-error
from tool_guard import (  # pylint: disable=import-error
    TRANSIENT_EXCEPTIONS,
    ToolFailure,
    run_tool,
)

from .auth import AuthConfigurationError, build_gmail
from .gmail_client import GmailClient

_AUTH_MESSAGE = 'Personal OAuth credentials need re-consent with gmail.modify'
_ATTACHMENT_MESSAGE = 'Decoded attachment exceeds the 10 MiB limit'
_API_FAILURE = 'Gmail operation failed'


def _failure_json(code: str, message: str) -> str:
    """Serialize a stable failure without credential or transport details."""
    return json.dumps({'success': False, 'code': code, 'message': message})


def _safe_failure(exc: BaseException) -> str:
    """Map expected inputs and Google statuses while hiding sensitive details."""
    if isinstance(exc, AuthConfigurationError):
        return _failure_json('auth_configuration', _AUTH_MESSAGE)
    if isinstance(exc, ValueError):
        raw = str(exc)
        if raw.startswith('invalid_input:'):
            return _failure_json('invalid_input', raw.split(':', 1)[1].strip())
        # The client suffix can contain decoded bytes. Keep the code and drop that text.
        if raw.startswith('attachment_too_large:'):
            return _failure_json('attachment_too_large', _ATTACHMENT_MESSAGE)
    if isinstance(exc, HttpError):
        status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
        code = f'google_http_{status}' if status else 'google_http'
        message = f'Google API request failed (HTTP {status})' if status else 'Google API request failed'
        return _failure_json(code, message)
    return _failure_json('api_failure', _API_FAILURE)


def _call(fn: Callable[[], str], *, tool: str, retries: int = 2) -> str:
    """Run one tool body through the shared guard and return JSON text.

    Reads keep the default transport retries. Writes pass ``retries=0``.
    Expected failures become the stable envelope. There is no async job registry.
    """

    def wrapped() -> str:
        """Preserve transport retries and turn other failures into a stable envelope."""
        try:
            return fn()
        except TRANSIENT_EXCEPTIONS:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            raise ToolFailure(_safe_failure(exc)) from exc

    try:
        result = run_tool(wrapped, tool=tool, retries=retries)
    except ToolFailure as exc:
        return cast(str, exc.payload)
    if isinstance(result, dict):
        return _failure_json('api_failure', _API_FAILURE)
    return cast(str, result)


def get_client() -> GmailClient:
    """Build a Gmail client from the personal mailbox credential."""
    return GmailClient(build_gmail())


mcp = FastMCP(
    'Gmail',
    instructions=(
        'The mailbox is the personal account. Messages are already cleaned. '
        'The only writes are modify_labels, create_draft, create_label, and update_label. '
        'Send, trash, and delete (including label delete) are unavailable.'
    ),
)


@mcp.tool()
def list_messages(query: str, max_results: int = 20, page_token: str | None = None) -> str:
    """Return one page of cleaned message summaries for the personal mailbox."""

    def body() -> str:
        """Serialize the client summary page without a success wrapper."""
        return json.dumps(get_client().list_messages(query, max_results=max_results, page_token=page_token))

    return _call(body, tool='list_messages')


@mcp.tool()
def get_message(message_id: str) -> str:
    """Return one cleaned message, including its bounded body."""

    def body() -> str:
        """Serialize the full message projection without a success wrapper."""
        return json.dumps(get_client().get_message(message_id))

    return _call(body, tool='get_message')


@mcp.tool()
def list_labels() -> str:
    """Return label id, name, type, and color and visibility when present."""

    def body() -> str:
        """Serialize the projected label catalog without a success wrapper."""
        return json.dumps(get_client().list_labels())

    return _call(body, tool='list_labels')


@mcp.tool()
def get_attachment(message_id: str, attachment_id: str) -> str:
    """Return one attachment as bounded standard base64."""

    def body() -> str:
        """Serialize the attachment projection without a success wrapper."""
        return json.dumps(get_client().get_attachment(message_id, attachment_id))

    return _call(body, tool='get_attachment')


@mcp.tool()
def modify_labels(
    message_id: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
) -> str:
    """Add or remove labels on one message.

    User labels are accepted by id or exact name. These system labels are also
    accepted: INBOX (remove to archive, add to return it to the inbox), UNREAD
    (remove to mark read, add to mark unread), STARRED (add to star, remove to
    unstar), IMPORTANT (add to mark important, remove to clear importance), and
    SPAM (add to mark as spam, remove to clear spam). Gmail may remove INBOX when
    SPAM is added and may restore INBOX when SPAM is removed. label_ids is
    Gmail's result. Trash, sent, draft, chat, and category labels are rejected.
    """

    def body() -> str:
        """Serialize the projected message id and label ids after one label change."""
        return json.dumps(
            get_client().modify_labels(
                message_id,
                add=[] if add is None else add,
                remove=[] if remove is None else remove,
            )
        )

    return _call(body, tool='modify_labels', retries=0)


@mcp.tool()
def create_draft(
    to: list[str],
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str = '',
) -> str:
    """Save one unsent plain-text draft. This does not send mail."""

    def draft() -> str:
        """Serialize the created draft ids without a success wrapper."""
        return json.dumps(get_client().create_draft(to, body, cc=cc, bcc=bcc, subject=subject))

    return _call(draft, tool='create_draft', retries=0)


@mcp.tool()
def create_label(
    name: str,
    background_color: str | None = None,
    text_color: str | None = None,
    label_list_visibility: str | None = None,
    message_list_visibility: str | None = None,
) -> str:
    """Create one user label.

    Colors must be an exact ``background_color`` and ``text_color`` pair from
    Gmail's label palette, for example ``#16a766``/``#ffffff`` or
    ``#fb4c2f``/``#ffffff``. See ``list_labels`` for existing colors. Allowed
    visibility values are ``labelShow``, ``labelShowIfUnread``, and ``labelHide``,
    and ``show`` and ``hide``. Nested names may use ``/``; the parent must already
    exist.
    """

    def body() -> str:
        """Serialize the created label without a success wrapper."""
        return json.dumps(
            get_client().create_label(
                name,
                background_color=background_color,
                text_color=text_color,
                label_list_visibility=label_list_visibility,
                message_list_visibility=message_list_visibility,
            )
        )

    return _call(body, tool='create_label', retries=0)


@mcp.tool()
def update_label(
    label: str,
    name: str | None = None,
    background_color: str | None = None,
    text_color: str | None = None,
    clear_color: bool = False,
    label_list_visibility: str | None = None,
    message_list_visibility: str | None = None,
) -> str:
    """Change one existing user label by exact id or exact name.

    System labels are rejected. Colors must be an exact ``background_color`` and
    ``text_color`` pair from Gmail's label palette, for example ``#16a766``/
    ``#ffffff`` or ``#fb4c2f``/``#ffffff``. See ``list_labels`` for existing
    colors. Allowed visibility values are ``labelShow``, ``labelShowIfUnread``,
    and ``labelHide``, and ``show`` and ``hide``. ``clear_color=True`` removes
    the color. Nested names may use ``/``; the parent must already exist.
    """

    def body() -> str:
        """Serialize the updated label without a success wrapper."""
        return json.dumps(
            get_client().update_label(
                label,
                name=name,
                background_color=background_color,
                text_color=text_color,
                clear_color=clear_color,
                label_list_visibility=label_list_visibility,
                message_list_visibility=message_list_visibility,
            )
        )

    return _call(body, tool='update_label', retries=0)


def run_server() -> None:
    """Serve Gmail tools through the shared stateless HTTP runner."""
    host = os.environ.get('MCP_HTTP_HOST', '0.0.0.0')  # nosec B104
    port = int(os.environ.get('MCP_HTTP_PORT', '9191'))
    run_http(mcp, host=host, port=port)


if __name__ == '__main__':
    run_server()
