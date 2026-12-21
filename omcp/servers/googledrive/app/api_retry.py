# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Retry safe Google Drive metadata reads on quota and transient server responses.

Drive create/copy/move/rename/trash offer no idempotency key, so only safe
methods are ever retried here. A retried mutation could duplicate a file,
repeat a parent move, re-issue a trash, or repeat a rename.
"""

import os
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from call_log import log_retry  # pylint: disable=import-error
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

T = TypeVar('T')

DEFAULT_RETRY_ATTEMPTS = 5
DEFAULT_RETRY_AFTER_SEC = 60.0
MAX_RATE_LIMIT_WAIT_SEC = 300.0
DEFAULT_RETRY_MAX_WAIT_SEC = 60.0
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
_RATE_LIMIT_REASONS = frozenset({'rateLimitExceeded', 'userRateLimitExceeded'})
_SAFE_METHODS = frozenset({'GET', 'HEAD'})
_BASE_BACKOFF_SEC = 1.0
_JITTER_RATIO = 0.2


def _retry_attempts() -> int:
    """Return the configured total attempts, including the first request."""
    raw = os.environ.get('GOOGLE_DRIVE_RETRY_ATTEMPTS', '').strip()
    if not raw:
        return DEFAULT_RETRY_ATTEMPTS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DRIVE_RETRY_ATTEMPTS must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_DRIVE_RETRY_ATTEMPTS must be >= 1, got {value}')
    return value


def _retry_max_wait_sec() -> float:
    """Return the cumulative transient-response sleep budget."""
    raw = os.environ.get('GOOGLE_DRIVE_RETRY_MAX_WAIT_SEC', '').strip()
    if not raw:
        return DEFAULT_RETRY_MAX_WAIT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DRIVE_RETRY_MAX_WAIT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_DRIVE_RETRY_MAX_WAIT_SEC must be > 0, got {value}')
    return value


def is_rate_limit_response(exc: BaseException) -> bool:
    """Return whether a Google response represents quota or per-user throttling."""
    if not isinstance(exc, HttpError):
        return False
    status = int(getattr(exc.resp, 'status', 0) or 0)
    if status == 429:
        return True
    if status != 403:
        return False
    # Drive reuses 403 for both permanent permission failures and quota, so only
    # the documented quota reasons may be treated as retryable.
    details = getattr(exc, 'error_details', None) or []
    return any(isinstance(item, dict) and item.get('reason') in _RATE_LIMIT_REASONS for item in details)


def retry_after_seconds(exc: HttpError) -> float:
    """Read a numeric Retry-After header, falling back to Google's quota window."""
    response = getattr(exc, 'resp', None)
    raw = response.get('retry-after') if response is not None and hasattr(response, 'get') else None
    if raw is not None:
        try:
            value = float(str(raw).strip())
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return DEFAULT_RETRY_AFTER_SEC


def backoff_delay(attempt: int) -> float:
    """Return exponential backoff with jitter for a one-based attempt number."""
    base: float = _BASE_BACKOFF_SEC * (2 ** (attempt - 1))
    jitter: float = random.uniform(1.0 - _JITTER_RATIO, 1.0 + _JITTER_RATIO)  # nosec B311
    return base * jitter


def execute_with_retry(fn: Callable[[], T]) -> T:
    """Execute a safe Drive request with bounded 429 and 5xx backoff.

    Callers must only pass reads. Quota waits are bounded by a cumulative wait
    budget rather than an attempt count, because Google dictates their length.
    """
    attempts = _retry_attempts()
    transient_waited = 0.0
    quota_waited = 0.0
    quota_attempt = 0
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn()
        except HttpError as exc:
            status = int(getattr(exc.resp, 'status', 0) or 0)
            if is_rate_limit_response(exc):
                delay = retry_after_seconds(exc)
                if quota_waited + delay > MAX_RATE_LIMIT_WAIT_SEC:
                    raise
                quota_attempt += 1
                log_retry(http_status=status, attempt=quota_attempt, wait_sec=delay)
                time.sleep(delay)
                quota_waited += delay
                # Quota waits do not consume the transient attempt budget.
                attempt -= 1
                continue
            if status not in TRANSIENT_STATUSES or attempt >= attempts:
                raise
            delay = backoff_delay(attempt)
            if transient_waited + delay > _retry_max_wait_sec():
                raise
            log_retry(http_status=status, attempt=attempt, attempts=attempts, wait_sec=delay)
            time.sleep(delay)
            transient_waited += delay


def wrap_http_request(request: HttpRequest) -> HttpRequest:
    """Retry safe metadata reads while leaving every mutation single-attempt."""
    if str(getattr(request, 'method', '')).upper() not in _SAFE_METHODS:
        return request
    original_execute = request.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Execute the original request under bounded retry handling."""
        return execute_with_retry(lambda: original_execute(*args, **kwargs))

    request.execute = execute
    return request
