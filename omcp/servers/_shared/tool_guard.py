# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Shared MCP tool guard: catch-all failures become {\"error\": msg}, with transient retries."""

import logging
import ssl
import time
from collections.abc import Callable
from typing import Any, TypeVar

from call_log import log_tool_call, resolve_summary  # pylint: disable=import-error

logger = logging.getLogger(__name__)

T = TypeVar('T')

TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    ConnectionResetError,
    BrokenPipeError,
    ssl.SSLError,
)

_DEFAULT_RETRIES = 2
_BACKOFF_SEC = 0.25


class ToolFailure(Exception):
    """Raised by a tool body that already owns its agent-visible failure payload.

    ``run_tool`` turns unexpected exceptions into ``{"error": …}``, and a body
    that returns a payload instead is recorded as a successful call. Some
    failures are neither: a spent job deadline has a correct, stable payload the
    agent must receive verbatim, yet operators must still see the call as failed.
    Raising this keeps the payload bytes intact while ``run_tool`` logs ``fail``
    and re-raises, leaving the caller to record the outcome (Sheets maps it to
    ``async_jobs.JobFailure`` so the job status is ``failed`` too).

    Servers that never raise it are unaffected; ``run_tool`` behaves exactly as
    before for them.
    """

    def __init__(self, payload: Any) -> None:
        """Store the payload the caller must deliver unchanged."""
        super().__init__('tool body failed')
        self.payload = payload


def run_tool(
    fn: Callable[..., T],
    *args: Any,
    tool: str | None = None,
    transport: str = 'mcp',
    summary: str | Callable[[Any], str] | None = None,
    retries: int = _DEFAULT_RETRIES,
    **kwargs: Any,
) -> T | dict[str, str]:
    """Invoke ``fn``; on failure return ``{\"error\": msg}`` instead of raising.

    Retries only ``TRANSIENT_EXCEPTIONS`` up to ``retries`` times with a short
    fixed backoff. All other exceptions fail immediately as ``{\"error\": …}``;
    when ``tool`` is set, the total attempt duration and optional summary are
    logged. Assumption: callers wrap the entire tool body so FastMCP never sees
    a raise — the one exception is ``ToolFailure``, which is logged as a failed
    call and re-raised for the caller to convert into its own payload.
    """
    started = time.monotonic()
    attempts = max(0, retries) + 1
    last_exc: BaseException | None = None
    result: T | dict[str, str]
    for attempt in range(attempts):
        try:
            result = fn(*args, **kwargs)
            break
        except ToolFailure as exc:
            # Deliberate, final failure: never retried, and logged here because
            # this is the only layer that knows `tool` and the elapsed time.
            if tool is not None:
                log_tool_call(
                    tool=tool,
                    status='fail',
                    duration_ms=int((time.monotonic() - started) * 1000),
                    transport=transport,
                    summary=resolve_summary(summary, exc.payload),
                )
            raise
        except TRANSIENT_EXCEPTIONS as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                break
            time.sleep(_BACKOFF_SEC)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            # confirm_unread is a finished write whose read timed out. Retrying
            # the tool body would apply a non-idempotent mutation again.
            if getattr(exc, 'code', None) in {'confirm_unread', 'calculation_not_readable'}:
                raise
            msg = str(exc).strip() or type(exc).__name__
            logger.error('mcp tool failed: %s', msg, extra={'dontFailTest': True})
            result = {'error': msg}
            break
    else:
        raise AssertionError('run_tool retry loop completed without a result')

    if last_exc is not None and 'result' not in locals():
        msg = str(last_exc).strip() or type(last_exc).__name__
        logger.error('mcp tool failed after retries: %s', msg, extra={'dontFailTest': True})
        result = {'error': msg}

    if tool is not None:
        is_guard_failure = isinstance(result, dict) and set(result) == {'error'}
        log_tool_call(
            tool=tool,
            status='fail' if is_guard_failure else 'ok',
            duration_ms=int((time.monotonic() - started) * 1000),
            transport=transport,
            summary=resolve_summary(summary, result),
        )
    return result
