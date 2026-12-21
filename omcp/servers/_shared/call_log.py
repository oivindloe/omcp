# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Format first-party MCP tool call summary lines for container logs."""

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, TextIO

logger = logging.getLogger(__name__)

_GREEN = '\033[32m'
_RED = '\033[31m'
_YELLOW = '\033[33m'
# Light purple: reserved for state transitions, so they never read as a call status.
_MAGENTA = '\033[95m'
_RESET = '\033[0m'

_TRANSPORT_W = 3
_STATUS_W = 4
_DURATION_W = 7

# Token-boundary match so values like ``subjob=`` do not suppress the correlator.
_JOB_SUMMARY_RE = re.compile(r'(^|\s)job=')

CallStatus = Literal['ok', 'fail', 'wait']

# `wait` means the MCP replied before the work finished (soft-timeout handoff),
# which is neither a success nor a failure for the agent.
_STATUS_COLORS: dict[CallStatus, str] = {'ok': _GREEN, 'fail': _RED, 'wait': _YELLOW}


@dataclass
class CallContext:
    """Correlation for one tool call, shared between request thread and job worker.

    ``deferred`` flips to True when the job soft-timeouts, which is what makes
    ``job=`` appear on that call's later log lines. Assumption: the request
    thread and the worker hold the *same* object by reference, because threads
    do not inherit context variables — `async_jobs.run_job` builds it and the
    worker installs it. The bool is a single one-way ``False`` → ``True`` flip
    and CPython attribute assignment is atomic, so the only consequence of the
    cross-thread write is the accepted race where a worker finishing in the
    same instant logs without the ``job=`` tag.
    """

    tool: str
    job_id: str = ''
    deferred: bool = False


_call_context: ContextVar[CallContext | None] = ContextVar('mcp_call_context', default=None)


@contextmanager
def call_context(ctx: CallContext) -> Iterator[None]:
    """Install ``ctx`` as the current call context for this thread or task."""
    token = _call_context.set(ctx)
    try:
        yield
    finally:
        _call_context.reset(token)


def current_call_context() -> CallContext | None:
    """Return the installed call context, or None when no ``call_context`` is installed."""
    return _call_context.get()


def _job_fragment() -> str:
    """Return a short ``job=`` fragment once the current job has deferred."""
    ctx = current_call_context()
    if ctx is None or not ctx.deferred or not ctx.job_id:
        return ''
    return f'job={ctx.job_id[:8]}'


# First-party logger names inside every server image: the shared modules are
# COPY'd to /app as top-level modules (so their loggers are named after the
# module), and each server's own code lives in the ``app`` package. These are the
# loggers whose output must reach the container log.
APP_LOGGER_NAMES = ('app', 'async_jobs', 'call_log', 'http_run', 'tool_guard')


class _CallLineHandler(logging.StreamHandler[TextIO]):
    """Marker stderr handler so repeated configuration cannot duplicate lines."""


def configure_call_logging(level: int = logging.INFO) -> None:
    """Make shared MCP app logs (including INFO call lines) reach the container log.

    Nothing else configures logging in these single-purpose server images:
    FastMCP configures only its own ``fastmcp`` logger (and sets
    ``propagate=False``), and uvicorn only its ``uvicorn.*`` loggers. Without
    this, the loggers above inherit the root logger's default WARNING level with
    no handler, so every INFO call line is discarded and only WARNING+ survives
    via ``logging.lastResort``.

    Assumptions: the root logger is deliberately left untouched so third-party
    INFO chatter (mcp, httpx, google clients) stays muted. Propagation is
    disabled because the serving stack installs a ``basicConfig``-style root
    handler by the time requests arrive, which would otherwise print every call
    line a second time as ``INFO:call_log:…``. Safe to call on every server
    start.
    """
    for name in APP_LOGGER_NAMES:
        app_logger = logging.getLogger(name)
        if not any(isinstance(handler, _CallLineHandler) for handler in app_logger.handlers):
            handler = _CallLineHandler()
            handler.setFormatter(logging.Formatter('%(message)s'))
            app_logger.addHandler(handler)
        app_logger.setLevel(level)
        app_logger.propagate = False


def sanitize_log_fragment(text: str) -> str:
    """Collapse whitespace/control characters so a fragment cannot split log lines.

    Assumption: callers may pass user-controlled tokens (e.g. helm context);
    the emitted call line must remain a single physical line.
    """
    return ' '.join(text.split())


def colorize_state(text: str) -> str:
    """Wrap a state-transition token (e.g. ``busy enter``) in the light purple color.

    Transitions such as the workbook busy gate are neither call results nor
    retries, so they get their own color instead of borrowing ok/fail/wait
    meaning. Callers color only the event token, leaving the ``key=value``
    fields plain so log greps keep matching.
    """
    return f'{_MAGENTA}{text}{_RESET}'


def format_call_line(
    *,
    transport: str,
    status: CallStatus,
    duration_ms: int,
    tool: str,
    summary: str | None = None,
) -> str:
    """Build one aligned MCP call line with optional unpadded summary."""
    color = _STATUS_COLORS[status]
    status_field = f'{color}{status}{_RESET}' + (' ' * max(0, _STATUS_W - len(status)))
    duration = f'{duration_ms}ms'
    if duration_ms < 100_000:
        duration = duration.rjust(_DURATION_W)
    safe_tool = sanitize_log_fragment(tool) or tool
    line = f'{transport.ljust(_TRANSPORT_W)[:_TRANSPORT_W]} call {status_field} {duration} {safe_tool}'
    if not summary:
        return line
    safe_summary = sanitize_log_fragment(summary)
    return f'{line} {safe_summary}' if safe_summary else line


def log_tool_call(
    *,
    tool: str,
    status: CallStatus,
    duration_ms: int,
    transport: str = 'mcp',
    summary: str | None = None,
) -> None:
    """Emit the INFO call line without allowing logging failures to escape.

    Appends the deferred job correlator unless the caller already supplied one.
    """
    try:
        fragments = [summary] if summary else []
        if not (summary and _JOB_SUMMARY_RE.search(summary)):
            job_fragment = _job_fragment()
            if job_fragment:
                fragments.append(job_fragment)
        logger.info(
            format_call_line(
                transport=transport,
                status=status,
                duration_ms=duration_ms,
                tool=tool,
                summary=' '.join(fragments) or None,
            ),
            extra={'dontFailTest': True},
        )
    except Exception:  # nosec B110  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


def resolve_summary(summary: str | Callable[[Any], str] | None, result: Any) -> str | None:
    """Resolve an optional static or result-derived summary without raising."""
    if summary is None:
        return None
    try:
        text = summary(result) if callable(summary) else summary
        text = sanitize_log_fragment(text or '')
        return text or None
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def format_retry_line(
    *,
    transport: str = 'mcp',
    http_status: int,
    attempt: int,
    attempts: int | None = None,
    wait_sec: float,
    tool: str = '',
    api: str = '',
) -> str:
    """Build the compact retry line printed before each backoff sleep.

    Deliberately not the aligned call grammar: retries are diagnostic, so they
    stay greppable (`mcp retry`) without owning a column contract. ``attempts``
    is optional because not every retry class is bounded by an attempt count
    (quota waits are bounded by a cumulative wait budget instead); omitting it
    drops the ``/N`` suffix rather than advertising a cap that does not apply.
    ``api`` names the Google method when the caller knows it, so a retry storm
    can be attributed to metadata, values, or grid requests.
    """
    head = f'{transport.ljust(_TRANSPORT_W)[:_TRANSPORT_W]} {_YELLOW}retry{_RESET} {http_status}'
    safe_tool = sanitize_log_fragment(tool)
    if safe_tool:
        head = f'{head} {safe_tool}'
    safe_api = sanitize_log_fragment(api)
    if safe_api:
        head = f'{head} {safe_api}'
    counter = f'attempt={attempt}' if attempts is None else f'attempt={attempt}/{attempts}'
    return f'{head} {counter} wait={wait_sec:.1f}s'


def log_retry(
    *,
    http_status: int,
    attempt: int,
    attempts: int | None = None,
    wait_sec: float,
    transport: str = 'mcp',
    api: str = '',
) -> None:
    """Emit one retry line attributed to the current tool and optional API."""
    ctx = current_call_context()
    try:
        logger.info(
            format_retry_line(
                transport=transport,
                http_status=http_status,
                attempt=attempt,
                attempts=attempts,
                wait_sec=wait_sec,
                tool=ctx.tool if ctx is not None else '',
                api=api,
            ),
            extra={'dontFailTest': True},
        )
    except Exception:  # nosec B110  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
