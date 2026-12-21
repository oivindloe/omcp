# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Retry Google API calls that hit per-user rate limits (HTTP 429/403 quota)."""

import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

logger = logging.getLogger(__name__)

T = TypeVar('T')

# Sheets default "Read requests per minute per user" window.
DEFAULT_RETRY_AFTER_SEC = 60.0
# Cap cumulative sleep so MCP tools do not hang indefinitely.
MAX_RATE_LIMIT_WAIT_SEC = 300.0

# Drive / legacy Google APIs often signal quota with 403 + these reasons.
_RATE_LIMIT_REASONS = frozenset({'rateLimitExceeded', 'userRateLimitExceeded'})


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


def execute_with_rate_limit_retry(fn: Callable[[], T]) -> T:
    """Call ``fn``, sleeping and retrying on rate limits within the wait budget.

    Cumulative sleep is capped at ``MAX_RATE_LIMIT_WAIT_SEC``. If the next
    wait would exceed the remaining budget, the error is re-raised immediately
    (no sleep) so the MCP client sees an error for very large waits.
    """
    waited = 0.0
    while True:
        try:
            return fn()
        except HttpError as exc:
            if not is_rate_limit_error(exc):
                raise
            delay = retry_after_seconds(exc)
            if waited + delay > MAX_RATE_LIMIT_WAIT_SEC:
                logger.warning(
                    'google api rate limit: wait %.1fs would exceed max %.1fs (already waited %.1fs); giving up',
                    delay,
                    MAX_RATE_LIMIT_WAIT_SEC,
                    waited,
                    extra={'dontFailTest': True},
                )
                raise
            logger.info(
                'google api rate limit: waiting %.1fs before retry (waited %.1fs / max %.1fs)',
                delay,
                waited,
                MAX_RATE_LIMIT_WAIT_SEC,
                extra={'dontFailTest': True},
            )
            time.sleep(delay)
            waited += delay


def wrap_http_request(request: HttpRequest) -> HttpRequest:
    """Replace ``request.execute`` so rate limits are retried inside the MCP."""
    original_execute = request.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Execute the HTTP request with rate-limit retry around the original call."""
        return execute_with_rate_limit_retry(lambda: original_execute(*args, **kwargs))

    request.execute = execute
    return request
