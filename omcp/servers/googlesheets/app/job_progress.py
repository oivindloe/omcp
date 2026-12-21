# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Stage and write-RPC progress for the Sheets job running on this thread.

The worker thread records the stage and whether the mutating RPC has been sent
or has returned. Polls on another thread read the same facts off the job
record. A second HttpRequest after a write was sent is a new mutation;
api_retry re-enters the same request and must still be allowed through.
"""

import weakref
from contextvars import ContextVar
from typing import Any

from async_jobs import note_job_fields  # pylint: disable=import-error
from call_log import current_call_context  # pylint: disable=import-error

_dispatched: ContextVar[bool] = ContextVar('sheets_write_dispatched', default=False)
_accepted: ContextVar[bool] = ContextVar('sheets_write_accepted', default=False)
_stage: ContextVar[str] = ContextVar('sheets_job_stage', default='')
# Request objects die with the attempt. A strong set would pin every write the
# process ever sent; identity is only needed while api_retry still holds it.
_seen_writes: weakref.WeakSet[Any] = weakref.WeakSet()
# Objects that cannot take a weak reference (rare). ``id`` is only meaningful
# while that object is still alive; tests clear the set.
_seen_write_ids: set[int] = set()


def reset_thread() -> None:
    """Clear this thread's write progress. Does not touch other jobs."""
    _dispatched.set(False)
    _accepted.set(False)
    _stage.set('')


def reset_for_tests() -> None:
    """Drop thread progress and remembered write requests."""
    reset_thread()
    _seen_writes.clear()
    _seen_write_ids.clear()


def job_id() -> str:
    """Return the current job id, or an empty string outside a job."""
    ctx = current_call_context()
    if ctx is None:
        return ''
    return ctx.job_id


def stage() -> str:
    """Return the stage name last recorded on this thread."""
    return _stage.get()


def write_dispatched() -> bool:
    """Return True once this job has started a mutating Sheets RPC."""
    return _dispatched.get()


def write_accepted() -> bool:
    """Return True once that mutating RPC has returned."""
    return _accepted.get()


def note_stage(name: str) -> None:
    """Remember the stage the job is in, for a later poll."""
    _stage.set(name)
    _mirror(stage=name)


def note_http_attempt(attempt: int, status: int) -> None:
    """Record a Google attempt that already returned, so a poll can see it."""
    _mirror(http_attempt=attempt, last_http_status=status)


def mark_write_dispatched() -> None:
    """Record that the write RPC has been handed to the HTTP stack."""
    _dispatched.set(True)
    if not _stage.get():
        _stage.set('write_rpc')
    _mirror(stage=_stage.get(), write_dispatched=True)


def mark_write_accepted() -> None:
    """Record that the write RPC returned, so a later confirm can see it."""
    _dispatched.set(True)
    _accepted.set(True)
    _mirror(write_dispatched=True, write_accepted=True)


def note_write_request(request: object) -> bool:
    """Return True when ``request`` already entered the write path.

    The same object is api_retry's second attempt. A new mutation builds a
    new request. Objects that cannot be weakly referenced are remembered by
    ``id`` until the process drops them or tests reset the set.
    """
    try:
        seen = request in _seen_writes
        _seen_writes.add(request)
    except TypeError:
        key = id(request)
        seen = key in _seen_write_ids
        _seen_write_ids.add(key)
        return seen
    return seen


def _mirror(**fields: Any) -> None:
    """Copy progress onto the job record when this thread is inside a job."""
    jid = job_id()
    if not jid:
        return
    note_job_fields(jid, **fields)
