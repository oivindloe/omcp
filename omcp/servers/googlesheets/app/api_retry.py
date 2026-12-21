# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Retry Google API calls that hit rate limits (429/403 quota) or transient 5xx."""

import logging
import os
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from call_log import log_retry  # pylint: disable=import-error
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from . import api_trace, deadline, job_progress, workbook_gate

logger = logging.getLogger(__name__)

T = TypeVar('T')

# Sheets default "Read requests per minute per user" window.
DEFAULT_RETRY_AFTER_SEC = 60.0
# Cap cumulative quota sleep so MCP tools do not hang indefinitely.
MAX_RATE_LIMIT_WAIT_SEC = 300.0

# Drive / legacy Google APIs often signal quota with 403 + these reasons.
_RATE_LIMIT_REASONS = frozenset({'rateLimitExceeded', 'userRateLimitExceeded'})

# Google documents these as retryable with exponential backoff. A 503 is the
# common one: the request usually never reached the spreadsheet.
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
DEFAULT_RETRY_ATTEMPTS = 5
DEFAULT_RETRY_MAX_WAIT_SEC = 60.0
# Sheets abandons one request after 180s of processing. An attempt that already
# ran this long is that timeout, not a blip worth an immediate retry.
DEFAULT_LONG_ATTEMPT_SEC = 150.0
DEFAULT_CALC_READ_ATTEMPTS = 3
DEFAULT_CALC_READ_QUIET_SEC = 90.0
_BASE_BACKOFF_SEC = 1.0
_JITTER_RATIO = 0.2


def is_rate_limit_error(exc: BaseException) -> bool:
    """Return True for Google API rate/quota limits (HTTP 429 or 403 reasons).

    Assumption: ``HttpError.error_details`` may be a list of dicts with a
    ``reason`` field (Drive-style) or empty for plain 429s.
    """
    if not isinstance(exc, HttpError):
        return False
    status = int(getattr(exc.resp, 'status', 0) or 0)
    if status == 429:
        return True
    if status != 403:
        return False
    details = getattr(exc, 'error_details', None) or []
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get('reason') in _RATE_LIMIT_REASONS:
                return True
    return False


def retry_after_seconds(exc: HttpError) -> float:
    """Seconds to wait before retrying a rate-limited response.

    Prefer the ``Retry-After`` response header when present and a positive
    number of seconds; otherwise use the one-minute quota window. Non-numeric
    values (e.g. HTTP-date) fall back to the default.
    """
    raw = None
    resp = getattr(exc, 'resp', None)
    if resp is not None:
        raw = resp.get('retry-after') if hasattr(resp, 'get') else None
    if raw is not None:
        try:
            value = float(str(raw).strip())
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return DEFAULT_RETRY_AFTER_SEC


def _retry_attempts() -> int:
    """Return total attempts per Google request, including the first."""
    raw = os.environ.get('GOOGLE_SHEETS_RETRY_ATTEMPTS', '').strip()
    if not raw:
        return DEFAULT_RETRY_ATTEMPTS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_RETRY_ATTEMPTS must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_SHEETS_RETRY_ATTEMPTS must be >= 1, got {value}')
    return value


def _positive_number(name: str, default: float) -> float:
    """Return a positive numeric env override, or the default when unset."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'{name} must be a positive number, got {value}')
    return value


def long_attempt_sec() -> float:
    """Return how long an attempt must run before it counts as the processing limit."""
    return _positive_number('GOOGLE_SHEETS_LONG_ATTEMPT_SEC', DEFAULT_LONG_ATTEMPT_SEC)


def calc_read_attempts() -> int:
    """Return how many long calculated-read attempts one job may make."""
    return int(_positive_number('GOOGLE_SHEETS_CALC_READ_ATTEMPTS', DEFAULT_CALC_READ_ATTEMPTS))


def calc_read_quiet_sec() -> float:
    """Return the quiet gap between long calculated-read attempts."""
    return _positive_number('GOOGLE_SHEETS_CALC_READ_QUIET_SEC', DEFAULT_CALC_READ_QUIET_SEC)


def _retry_max_wait_sec() -> float:
    """Return the cumulative transient-retry sleep budget in seconds."""
    raw = os.environ.get('GOOGLE_SHEETS_RETRY_MAX_WAIT_SEC', '').strip()
    if not raw:
        return DEFAULT_RETRY_MAX_WAIT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_RETRY_MAX_WAIT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_SHEETS_RETRY_MAX_WAIT_SEC must be > 0, got {value}')
    return value


def is_transient_server_error(exc: BaseException) -> bool:
    """Return True for Google 5xx responses worth retrying (500/502/503/504)."""
    if not isinstance(exc, HttpError):
        return False
    return int(getattr(exc.resp, 'status', 0) or 0) in TRANSIENT_STATUSES


def backoff_delay(attempt: int) -> float:
    """Return 1-based exponential backoff with +/-20% jitter.

    Jitter spreads concurrent MCP tool calls that all hit the same Google
    incident, so they do not retry in lockstep.
    """
    base = _BASE_BACKOFF_SEC * (2 ** (attempt - 1))
    jitter = random.uniform(1.0 - _JITTER_RATIO, 1.0 + _JITTER_RATIO)  # nosec B311
    return base * jitter


def _long_attempt(kind: str, status: int, elapsed: float, *, sheet: bool) -> bool:
    """Return True when this HTTP attempt already ran into Sheets' processing limit.

    ``elapsed`` is the socket call, not time spent waiting on the workbook gate.
    Only a Sheets mutation takes the long-write path. Drive and Apps Script
    keep the short backoff: they have no confirm_unread contract.
    """
    if elapsed < long_attempt_sec():
        return False
    if kind == workbook_gate.KIND_WRITE and sheet:
        return status in TRANSIENT_STATUSES
    return kind == workbook_gate.KIND_COMPUTED_READ and status in {503, 504}


def _attempt_elapsed(started: float) -> float:
    """Return how long the HTTP attempt ran.

    The trace wrapper records the socket call when this request went through
    the production stack. Direct callers, and failures before that wrapper,
    fall back to the clock around ``fn``.
    """
    traced = api_trace.take_attempt_sec()
    if traced is not None:
        return traced
    return time.monotonic() - started


def execute_with_retry(
    fn: Callable[[], T],
    *,
    spreadsheet_id: str | None = None,
    kind: str = '',
) -> T:
    """Call ``fn``, retrying rate limits and transient 5xx within their budgets.

    ``spreadsheet_id`` names the workbook whose busy gate should count transient
    5xx as churn; requests that are not Sheets calls pass None. ``kind`` is the
    workbook-gate class of this request. A calculated read or Sheets write that
    already ran for ``long_attempt_sec`` is not treated as a short blip: the
    write is not sent again, and the calculated read waits quietly between a
    few tries. Another calculated try is skipped when the job budget cannot
    cover the quiet gap plus one more long attempt. A calculated read whose
    socket dies after that same long threshold ends as ``calculation_not_readable``
    instead of a transport timeout the tool guard would run again.

    Two independent budgets ensure a mixed sequence cannot starve either class:
    quota waits are capped by ``MAX_RATE_LIMIT_WAIT_SEC`` (5 minutes, using
    ``Retry-After`` when present) and transient 5xx retries by attempt count
    plus a cumulative wait cap. The quiet calculated-read gap is outside that
    short-retry budget. It is skipped when the gap plus another long attempt
    would run past the job deadline. Assumption: the caller's HTTP socket
    timeout still bounds each individual attempt.

    Sheets ``batchUpdate`` has no idempotency key, so a retried mutating request
    can apply twice if the write landed before the 5xx reached us. A write that
    already ran past the processing limit is not retried for that reason.
    """
    max_attempts = _retry_attempts()
    max_transient_wait = _retry_max_wait_sec()
    quota_waited = 0.0
    transient_waited = 0.0
    quota_attempt = 0
    attempt = 0
    sheet = spreadsheet_id is not None
    while True:
        attempt += 1
        # Drop a duration left by an earlier request on this context.
        api_trace.take_attempt_sec()
        started = time.monotonic()
        try:
            return fn()
        except HttpError as exc:
            elapsed = _attempt_elapsed(started)
            status = int(getattr(exc.resp, 'status', 0) or 0)
            if _long_attempt(kind, status, elapsed, sheet=sheet):
                workbook_gate.note_transient_5xx(spreadsheet_id)
                job_progress.note_http_attempt(attempt, status)
                if kind == workbook_gate.KIND_WRITE:
                    raise deadline.ConfirmUnread('confirm_unread:stage=write_rpc') from exc
                if attempt >= calc_read_attempts():
                    raise deadline.CalculationNotReadable('calculation_not_readable') from exc
                delay = calc_read_quiet_sec()
                left = deadline.remaining()
                # The next try has to run long enough to receive Sheets'
                # processing-limit response. A shorter socket dies first, and
                # the tool guard would then retry the whole read.
                if left is not None and left < delay + long_attempt_sec():
                    raise deadline.CalculationNotReadable('calculation_not_readable') from exc
                log_retry(
                    http_status=status,
                    attempt=attempt,
                    attempts=calc_read_attempts(),
                    wait_sec=delay,
                    api=api_trace.current(),
                )
                time.sleep(delay)
                continue
            if is_rate_limit_error(exc):
                delay = retry_after_seconds(exc)
                if quota_waited + delay > MAX_RATE_LIMIT_WAIT_SEC:
                    logger.warning(
                        'google api rate limit: wait %.1fs would exceed max %.1fs (already waited %.1fs); giving up',
                        delay,
                        MAX_RATE_LIMIT_WAIT_SEC,
                        quota_waited,
                        extra={'dontFailTest': True},
                    )
                    raise
                # Quota waits have their own counter and no attempt cap, so the
                # line omits a denominator instead of borrowing the transient
                # one, which would read as "stuck on attempt 1" during a storm.
                quota_attempt += 1
                left = deadline.remaining()
                if left is not None and delay >= left:
                    logger.warning(
                        'google api %d: backoff %.1fs exceeds remaining job budget %.1fs; giving up',
                        status,
                        delay,
                        left,
                        extra={'dontFailTest': True},
                    )
                    raise
                log_retry(http_status=status, attempt=quota_attempt, wait_sec=delay, api=api_trace.current())
                time.sleep(delay)
                quota_waited += delay
                # Quota waits do not consume the independent transient budget.
                attempt -= 1
                continue
            if is_transient_server_error(exc):
                # Counted before the give-up checks: a 5xx that exhausts the
                # budget is the strongest churn evidence there is.
                workbook_gate.note_transient_5xx(spreadsheet_id)
                if attempt >= max_attempts:
                    logger.warning(
                        'google api %d: giving up after %d attempts (waited %.1fs)',
                        status,
                        max_attempts,
                        transient_waited,
                        extra={'dontFailTest': True},
                    )
                    raise
                delay = backoff_delay(attempt)
                if transient_waited + delay > max_transient_wait:
                    logger.warning(
                        'google api %d: backoff %.1fs would exceed max %.1fs (already waited %.1fs); giving up',
                        status,
                        delay,
                        max_transient_wait,
                        transient_waited,
                        extra={'dontFailTest': True},
                    )
                    raise
                left = deadline.remaining()
                if left is not None and delay >= left:
                    logger.warning(
                        'google api %d: backoff %.1fs exceeds remaining job budget %.1fs; giving up',
                        status,
                        delay,
                        left,
                        extra={'dontFailTest': True},
                    )
                    raise
                log_retry(
                    http_status=status,
                    attempt=attempt,
                    attempts=max_attempts,
                    wait_sec=delay,
                    api=api_trace.current(),
                )
                time.sleep(delay)
                transient_waited += delay
                continue
            raise
        except OSError as exc:
            # A calculated read that already ran past the processing limit and
            # then lost the socket will not get a better answer from an
            # immediate tool-body retry.
            elapsed = _attempt_elapsed(started)
            if kind == workbook_gate.KIND_COMPUTED_READ and elapsed >= long_attempt_sec():
                raise deadline.CalculationNotReadable('calculation_not_readable') from exc
            raise


def wrap_http_request(request: HttpRequest) -> HttpRequest:
    """Wrap execute so rate limits and transient 5xx are retried inside the MCP."""
    # A retry re-invokes execute() on the same HttpRequest, which is safe for the
    # in-memory JSON bodies every current Sheets/Apps Script call uses; revisit if
    # a resumable MediaUpload is introduced (chunk/resumable_progress state
    # persists on the request object across execute() calls).
    original_execute = request.execute
    spreadsheet_id, kind = workbook_gate.classify(request.uri, request.method)

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Execute the HTTP request with API retry around the original call."""
        return execute_with_retry(
            lambda: original_execute(*args, **kwargs),
            spreadsheet_id=spreadsheet_id,
            kind=kind,
        )

    request.execute = execute  # type: ignore[method-assign]
    return request
