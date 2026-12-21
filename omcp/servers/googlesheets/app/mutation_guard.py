# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""In-process idempotency for insert_rows and append_rows.

Sheets batchUpdate has no idempotency key. A caller-supplied key is remembered
here so a second call after the write was accepted, or after confirm_unread,
does not insert again. Keys are process-local and expire with the async job
TTL. An empty key opts out.
"""

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import deadline, job_progress

_TTL_SEC = 15 * 60.0

CONFIRM_HINT = (
    'The write was accepted but the confirmation read timed out. '
    'Poll get_async_result with this job_id. Do not re-invoke the tool. '
    'On insert_rows or append_rows, repeat the same idempotency_key; it will not insert again.'
)

_lock = threading.Lock()


@dataclass
class _Entry:
    """One reserved or finished idempotency key."""

    state: str
    payload: dict[str, Any] | None
    at: float
    job_id: str = ''


_entries: dict[str, _Entry] = {}


def reset_for_tests() -> None:
    """Drop every remembered key."""
    with _lock:
        _entries.clear()


def _purge(now: float) -> None:
    """Drop keys older than the job TTL. Caller holds ``_lock``."""
    dead = [key for key, entry in _entries.items() if now - entry.at > _TTL_SEC]
    for key in dead:
        _entries.pop(key, None)


def _store_key(spreadsheet_id: str, key: str) -> str:
    """Namespace a key by spreadsheet so two workbooks cannot collide."""
    return f'{spreadsheet_id}\n{key}'


def lookup_or_reserve(spreadsheet_id: str, key: str) -> dict[str, Any] | None:
    """Return a prior outcome, or None after reserving ``key``.

    Empty ``key`` is not reserved. A key whose write already finished returns
    that payload. A key still in flight returns confirm_unread so the second
    caller does not insert.
    """
    if not key:
        return None
    now = time.monotonic()
    namespaced = _store_key(spreadsheet_id, key)
    with _lock:
        _purge(now)
        existing = _entries.get(namespaced)
        if existing is None:
            _entries[namespaced] = _Entry(
                state='inflight',
                payload=None,
                at=now,
                job_id=job_progress.job_id(),
            )
            return None
        if existing.payload is not None:
            return dict(existing.payload)
        # Still inside the first call. Do not claim the write was accepted,
        # and do not start a second insert.
        return {
            'success': False,
            'code': 'confirm_unread',
            'status': 'confirm_unread',
            'write_accepted': False,
            'confirmed': False,
            'job_id': existing.job_id,
            'idempotency_key': key,
            'message': 'confirm_unread:idempotency_key in flight',
            'hint': CONFIRM_HINT,
        }


def finish(spreadsheet_id: str, key: str, payload: dict[str, Any]) -> None:
    """Store the outcome for ``key`` so a later call returns it."""
    if not key:
        return
    with _lock:
        _entries[_store_key(spreadsheet_id, key)] = _Entry(
            state='done',
            payload=dict(payload),
            at=time.monotonic(),
            job_id=str(payload.get('job_id') or ''),
        )


def confirm_payload(message: str, *, idempotency_key: str = '') -> dict[str, Any]:
    """Build the stable confirm_unread envelope for a write that was not re-read.

    ``write_accepted`` is True only when the mutating RPC itself returned.
    A lost response stays False so a poll can tell a landed reply from a
    socket timeout. The job id stays on the payload so the same call can be
    polled.
    """
    payload: dict[str, Any] = {
        'success': False,
        'code': 'confirm_unread',
        'status': 'confirm_unread',
        'write_accepted': job_progress.write_accepted(),
        'confirmed': False,
        'stage': job_progress.stage() or 'read_gate',
        'message': message,
        'job_id': job_progress.job_id(),
        'hint': CONFIRM_HINT,
    }
    if idempotency_key:
        payload['idempotency_key'] = idempotency_key
    return payload


def run_idempotent(
    spreadsheet_id: str,
    key: str,
    fn: Callable[[], dict[str, Any]],
    on_rejected: Callable[[ValueError], str],
) -> str:
    """Run ``fn`` once per idempotency key, and never again after it was sent.

    An empty key does not dedupe across calls. A key whose write already
    finished, or whose confirmation timed out, returns the stored payload
    instead of inserting again. ``on_rejected`` handles a validation failure
    from before the write was sent.
    """
    prior = lookup_or_reserve(spreadsheet_id, key)
    if prior is not None:
        return json.dumps(prior)
    try:
        result = fn()
    except deadline.ConfirmUnread as exc:
        stored = exc.payload if isinstance(exc.payload, dict) else None
        payload = stored if stored is not None else confirm_payload(str(exc), idempotency_key=key)
        if key:
            payload = {**payload, 'idempotency_key': key}
        finish(spreadsheet_id, key, payload)
        raise deadline.ConfirmUnread(str(exc), payload=payload) from exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Anything after the RPC left is an unread confirmation. A failure
        # before that must drop the key so a later call can still insert.
        if job_progress.write_dispatched() or job_progress.write_accepted():
            payload = confirm_payload(str(exc), idempotency_key=key)
            finish(spreadsheet_id, key, payload)
            raise deadline.ConfirmUnread(str(exc), payload=payload) from exc
        release(spreadsheet_id, key)
        if isinstance(exc, ValueError):
            return on_rejected(exc)
        raise
    if key:
        result = {**result, 'idempotency_key': key}
    finish(spreadsheet_id, key, result)
    return json.dumps(result, indent=2)


def release(spreadsheet_id: str, key: str) -> None:
    """Drop an in-flight key when the write was never sent."""
    if not key:
        return
    namespaced = _store_key(spreadsheet_id, key)
    with _lock:
        entry = _entries.get(namespaced)
        if entry is not None and entry.state == 'inflight':
            _entries.pop(namespaced, None)
