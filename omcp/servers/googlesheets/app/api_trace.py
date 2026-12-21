# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Attribute Google API requests in logs.

Call lines name the MCP tool, which is not enough when one tool makes several
Google requests of very different cost. This module derives a short method
label per request and emits one line for requests slow enough to matter.
"""

import logging
import os
import re
from contextvars import ContextVar
from urllib.parse import urlsplit

from call_log import sanitize_log_fragment  # pylint: disable=import-error

from . import workbook_gate

logger = logging.getLogger(__name__)

DEFAULT_SLOW_API_LOG_SEC = 5.0

_SHEETS_PATH = re.compile(r'/v4/spreadsheets/(?P<id>[^/:?]+)(?P<rest>[^?]*)')
_API_VERSION = re.compile(r'^v\d+(?:\w+)?$')

# The label of the request currently executing, so retry lines can name it.
_current_api: ContextVar[str] = ContextVar('sheets_current_api', default='')
# Seconds the last traced HTTP call ran. The retry layer reads this so a wait
# in the workbook gate is not mistaken for Sheets' processing limit.
_attempt_sec: ContextVar[float | None] = ContextVar('sheets_http_attempt_sec', default=None)


def slow_api_log_sec() -> float:
    """Return the slow-request log threshold in seconds (default 5)."""
    raw = os.environ.get('GOOGLE_SHEETS_SLOW_API_LOG_SEC', '').strip()
    if not raw:
        return DEFAULT_SLOW_API_LOG_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_SLOW_API_LOG_SEC must be a non-negative number, got {raw!r}') from exc
    if value < 0:
        raise ValueError(f'GOOGLE_SHEETS_SLOW_API_LOG_SEC must be >= 0, got {value}')
    return value


def label_request(uri: str, http_method: str) -> str:
    """Return a short Google method label for one request URI.

    Sheets requests are labelled by resource and method (`values.batchGet`,
    `spreadsheets.get`). Other Google APIs use their API and resource path
    segments, omitting a version segment such as ``v3``.
    """
    match = _SHEETS_PATH.search(uri)
    if match:
        rest = match.group('rest')
        if not rest:
            return 'spreadsheets.batchUpdate' if http_method.upper() != 'GET' else 'spreadsheets.get'
        if rest.startswith(':'):
            return f'spreadsheets.{rest[1:]}'
        if rest.startswith('/values'):
            tail = rest[len('/values') :]
            if tail.startswith(':'):
                return f'values.{tail[1:]}'
            if ':' in tail:
                return f'values.{tail.rsplit(":", 1)[1]}'
            if http_method.upper() == 'GET':
                return 'values.get'
            return 'values.update'
        return f'spreadsheets{rest.replace("/", ".")}'

    parsed = urlsplit(uri)
    parts = [part for part in parsed.path.split('/') if part]
    if len(parts) >= 3 and _API_VERSION.fullmatch(parts[1]):
        return f'{parts[0]}.{parts[2]}'
    if len(parts) >= 2 and _API_VERSION.fullmatch(parts[0]):
        api_name = parsed.hostname.split('.', 1)[0] if parsed.hostname else 'google'
        return f'{api_name}.{parts[1]}'
    return '.'.join(parts[:2]) if len(parts) >= 2 else 'google.request'


def set_current(label: str) -> None:
    """Record the label of the request now executing for retry attribution."""
    _current_api.set(label)


def current() -> str:
    """Return the label of the request now executing, or an empty string."""
    return _current_api.get()


def note_attempt_sec(seconds: float) -> None:
    """Remember how long the traced HTTP call took, for the retry layer."""
    _attempt_sec.set(seconds)


def take_attempt_sec() -> float | None:
    """Return the traced HTTP duration and clear it.

    None means this attempt never reached the trace wrapper, so the caller
    times the call itself. Clearing avoids a previous request's duration
    being applied to the next one on the same context.
    """
    value = _attempt_sec.get()
    _attempt_sec.set(None)
    return value


def log_request(
    label: str,
    *,
    duration_ms: int,
    spreadsheet_id: str | None,
    threshold_sec: float,
    kind: str = '',
) -> None:
    """Log one line for a request slower than the threshold without raising.

    The diagnostic grammar follows ``mcp retry`` rather than the aligned call
    grammar, and spreadsheet ids are truncated. A computed read also reports its
    duration to the workbook gate, which treats a slow one as churn — that
    happens before the log threshold, since the churn signal has its own,
    independent threshold.
    """
    try:
        if spreadsheet_id and kind == workbook_gate.KIND_COMPUTED_READ:
            workbook_gate.note_slow_computed(spreadsheet_id, duration_ms / 1000)
        if threshold_sec <= 0 or duration_ms < threshold_sec * 1000:
            return
        fragments = [f'mcp api {duration_ms}ms {sanitize_log_fragment(label)}']
        if spreadsheet_id:
            fragments.append(f'ss={spreadsheet_id[:8]}')
        logger.info(' '.join(fragments), extra={'dontFailTest': True})
    except Exception:  # nosec B110  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
