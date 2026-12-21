# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Shared FastMCP HTTP runner: stateless Streamable HTTP + disconnect hardening."""

import logging
from typing import Any

import anyio
from call_log import configure_call_logging  # pylint: disable=import-error

logger = logging.getLogger(__name__)

_DISCONNECT_ERRORS = (anyio.BrokenResourceError, anyio.ClosedResourceError)
_patch_applied = False


def apply_disconnect_hardening() -> None:
    """Idempotently patch MCP SDK writes so client disconnects do not crash the session.

    Assumption: mcp.shared.session.BaseSession._send_response and
    send_notification are the hot paths that raise BrokenResourceError /
    ClosedResourceError after the client closes the stream. Safe to call from
    every server process start.
    """
    global _patch_applied  # pylint: disable=global-statement
    if _patch_applied:
        return

    from mcp.shared.session import BaseSession  # pylint: disable=import-error

    original_send_response = BaseSession._send_response  # pylint: disable=protected-access
    original_send_notification = BaseSession.send_notification

    async def _send_response_safe(self: Any, request_id: Any, response: Any) -> None:
        """Forward _send_response; ignore disconnect write failures."""
        try:
            await original_send_response(self, request_id, response)
        except _DISCONNECT_ERRORS:
            logger.info(
                'mcp session write closed while sending response (client disconnect)',
                extra={'dontFailTest': True},
            )

    async def _send_notification_safe(
        self: Any,
        notification: Any,
        related_request_id: Any = None,
    ) -> None:
        """Forward send_notification; ignore disconnect write failures."""
        try:
            await original_send_notification(self, notification, related_request_id)
        except _DISCONNECT_ERRORS:
            logger.info(
                'mcp session write closed while sending notification (client disconnect)',
                extra={'dontFailTest': True},
            )

    BaseSession._send_response = _send_response_safe  # type: ignore[method-assign]  # pylint: disable=protected-access
    BaseSession.send_notification = _send_notification_safe  # type: ignore[method-assign]
    _patch_applied = True


def run_http(mcp: Any, *, host: str, port: int, **extra: Any) -> None:
    """Run a FastMCP server over Streamable HTTP in stateless mode.

    Always sets ``stateless_http=True`` (callers must not rely on sticky
    ``Mcp-Session-Id``). Configures app logging and applies disconnect hardening
    once before starting. Extra kwargs are forwarded to ``mcp.run`` after the
    required defaults; uvicorn access logging is always disabled in favor of
    per-tool call lines, which only appear when logging is configured here.
    """
    configure_call_logging()
    apply_disconnect_hardening()
    uvicorn_config = dict(extra.pop('uvicorn_config', None) or {})
    uvicorn_config['access_log'] = False
    # stateless_http last so callers cannot accidentally override via **extra.
    mcp.run(
        transport='http',
        host=host,
        port=port,
        **extra,
        uvicorn_config=uvicorn_config,
        stateless_http=True,
    )
