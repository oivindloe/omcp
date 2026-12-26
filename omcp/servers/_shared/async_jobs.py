# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Bounded in-process MCP job registry with soft-timeout agent polling.

The process admits at most 16 running jobs and 128 total registered jobs.
Only jobs exposed for polling retain results: each result is limited to 80 MiB
and all retained results together to 256 MiB. Finished jobs expire after the
default 15-minute TTL and a 30-second daemon reaper removes them proactively.
Callers may lower or raise each bound per ``run_job`` invocation.
"""

import atexit
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

from call_log import (  # pylint: disable=import-error
    CallContext,
    call_context,
    log_tool_call,
)

logger = logging.getLogger(__name__)


class JobUnconfirmed(Exception):
    """Raised when a write was sent but its confirmation read did not finish.

    The job stays queryable under the same id with status ``confirm_unread``.
    That is not ``failed`` and not ``running``: a caller must not treat it as a
    hard failure and must not assume the worker is still applying the write.
    """

    def __init__(self, payload: Any) -> None:
        super().__init__('confirm_unread')
        self.payload = payload


class JobFailure(Exception):
    """Raised by a job body to finish as failed while preserving its payload.

    ``tool_guard`` already turns unexpected failures into a JSON payload. Raising
    this lets the job record that outcome as ``failed`` — so polls can log
    ``fail`` instead of ``ok`` — without changing the bytes an agent receives.
    The payload must match the body return type (Sheets uses serialized JSON);
    it is preserved only when not ``None``.
    """

    def __init__(self, payload: Any) -> None:
        super().__init__('job body failed')
        self.payload = payload


T = TypeVar('T')

_DEFAULT_SOFT_TIMEOUT_SEC = 45.0
_DEFAULT_TTL_SEC = 15 * 60.0
_DEFAULT_MAX_RUNNING_JOBS = 16
_DEFAULT_MAX_REGISTERED_JOBS = 128
_DEFAULT_MAX_RETAINED_RESULT_BYTES = 256 * 1024 * 1024
_DEFAULT_MAX_RESULT_BYTES = 80 * 1024 * 1024
_DEFAULT_REAPER_INTERVAL_SEC = 30.0


@dataclass
class _Job:
    """One in-flight or finished tool job."""

    job_id: str
    tool_name: str
    ttl_sec: float
    max_retained_result_bytes: int
    max_result_bytes: int
    status: str = 'running'  # running | done | failed | confirm_unread
    code: str = 'job_failed'
    result: Any = None
    message: str = ''
    hint: str = ''
    stage: str = ''
    write_dispatched: bool = False
    write_accepted: bool = False
    http_attempt: int = 0
    last_http_status: int = 0
    finished_at: float | None = None
    exposed: bool = False
    retained_bytes: int = 0
    done: threading.Event = field(default_factory=threading.Event)


_lock = threading.Lock()
_jobs: dict[str, _Job] = {}
_retained_result_bytes = 0
_reaper_stop = threading.Event()
_reaper_thread: threading.Thread | None = None
_reaper_interval_sec = _DEFAULT_REAPER_INTERVAL_SEC


def note_job_fields(
    job_id: str,
    *,
    stage: str | None = None,
    write_dispatched: bool | None = None,
    write_accepted: bool | None = None,
    http_attempt: int | None = None,
    last_http_status: int | None = None,
) -> None:
    """Copy Sheets progress onto a running job so a poll on another thread sees it."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job.status != 'running':
            return
        if stage is not None:
            job.stage = stage
        if write_dispatched is not None:
            job.write_dispatched = write_dispatched
        if write_accepted is not None:
            job.write_accepted = write_accepted
        if http_attempt is not None:
            job.http_attempt = http_attempt
        if last_http_status is not None:
            job.last_http_status = last_http_status


def pending_envelope(job_id: str, *, tool_name: str = '', hint: str = '') -> dict[str, Any]:
    """Build the stable job_pending payload agents poll against.

    ``hint`` is server-specific recovery advice (Sheets uses it for busy
    workbooks). It is omitted when empty so the payload shape stays stable for
    servers that do not set one.
    """
    envelope = {
        'success': False,
        'code': 'job_pending',
        'message': ('Operation is taking longer than expected; poll get_async_result with this job_id.'),
        'job_id': job_id,
        'tool': tool_name,
        'status': 'running',
    }
    if hint:
        envelope['hint'] = hint
    return envelope


def _remove_job_locked(job_id: str) -> None:
    """Remove one job and release its retained-byte charge."""
    global _retained_result_bytes  # noqa: PLW0603  # pylint: disable=global-statement

    job = _jobs.pop(job_id, None)
    if job is None:
        return
    _retained_result_bytes -= job.retained_bytes


def _purge_expired(now: float, ttl_sec: float | None = None) -> None:
    """Drop finished jobs older than their TTL while the caller holds `_lock`."""
    dead = [
        jid
        for jid, job in _jobs.items()
        if job.finished_at is not None and (now - job.finished_at) > (job.ttl_sec if ttl_sec is None else ttl_sec)
    ]
    for jid in dead:
        _remove_job_locked(jid)


def _result_size_bytes(result: Any) -> int:
    """Estimate retained bytes without logging or retaining another serialized copy."""
    if isinstance(result, bytes):
        return len(result)
    if isinstance(result, (bytearray, memoryview)):
        return result.nbytes if isinstance(result, memoryview) else len(result)
    if isinstance(result, str):
        # Base64 is ASCII, so this charges every encoded byte exactly.
        return len(result.encode('utf-8'))
    try:
        encoded = json.dumps(result, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    except TypeError:
        encoded = repr(result).encode('utf-8', errors='replace')
    except ValueError:
        encoded = repr(result).encode('utf-8', errors='replace')
    except RecursionError:
        encoded = repr(result).encode('utf-8', errors='replace')
    return len(encoded)


def _retain_finished_result_locked(job: _Job) -> None:
    """Charge an exposed result or replace it with a stable capacity failure."""
    global _retained_result_bytes  # noqa: PLW0603  # pylint: disable=global-statement

    if job.result is None or job.retained_bytes:
        return
    result_bytes = _result_size_bytes(job.result)
    if result_bytes > job.max_result_bytes or _retained_result_bytes + result_bytes > job.max_retained_result_bytes:
        job.status = 'failed'
        job.code = 'job_result_too_large'
        job.message = 'Async job result exceeded retention capacity.'
        job.result = None
        return
    job.retained_bytes = result_bytes
    _retained_result_bytes += result_bytes


def _reap_expired(now: float | None = None) -> None:
    """Proactively remove jobs using each job's configured finished-result TTL."""
    with _lock:
        _purge_expired(time.monotonic() if now is None else now)


def _ensure_reaper_locked() -> None:
    """Start the process's sole lightweight expiry reaper when first needed."""
    global _reaper_thread  # noqa: PLW0603  # pylint: disable=global-statement

    if _reaper_thread is not None and _reaper_thread.is_alive():
        return
    stop = _reaper_stop
    interval = _reaper_interval_sec

    def reap_loop() -> None:
        """Sleep between proactive expiry passes until process shutdown."""
        while not stop.wait(interval):
            _reap_expired()

    _reaper_thread = threading.Thread(target=reap_loop, name='mcp-job-reaper', daemon=True)
    _reaper_thread.start()


def _shutdown_reaper() -> None:
    """Stop the reaper promptly for interpreter shutdown and deterministic tests."""
    global _reaper_thread  # noqa: PLW0603  # pylint: disable=global-statement

    with _lock:
        thread = _reaper_thread
        _reaper_thread = None
        _reaper_stop.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)


def _reset_for_tests(*, reaper_interval_sec: float = _DEFAULT_REAPER_INTERVAL_SEC) -> None:
    """Reset process-global registry state; intended only for deterministic tests."""
    global _reaper_stop  # noqa: PLW0603  # pylint: disable=global-statement
    global _reaper_interval_sec  # noqa: PLW0603  # pylint: disable=global-statement
    global _retained_result_bytes  # noqa: PLW0603  # pylint: disable=global-statement

    _shutdown_reaper()
    with _lock:
        _jobs.clear()
        _retained_result_bytes = 0
        _reaper_interval_sec = reaper_interval_sec
        _reaper_stop = threading.Event()


def _registry_stats_for_tests() -> dict[str, int]:
    """Return deterministic registry counters without triggering lazy expiry."""
    with _lock:
        return {
            'registered_jobs': len(_jobs),
            'running_jobs': sum(job.status == 'running' for job in _jobs.values()),
            'retained_result_bytes': _retained_result_bytes,
        }


atexit.register(_shutdown_reaper)


def _confirm_snapshot(job: _Job) -> dict[str, Any]:
    """Rebuild a confirm_unread payload, keeping the original job id queryable."""
    parsed: dict[str, Any] | None = None
    if isinstance(job.result, str):
        try:
            loaded = json.loads(job.result)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            parsed = loaded
    elif isinstance(job.result, dict):
        parsed = dict(job.result)
    payload = parsed if parsed is not None else {'success': False, 'message': job.message}
    payload.setdefault('success', False)
    payload.setdefault('code', 'confirm_unread')
    payload.setdefault('status', 'confirm_unread')
    payload.setdefault('job_id', job.job_id)
    payload.setdefault('tool', job.tool_name)
    if job.write_accepted:
        payload.setdefault('write_accepted', True)
    return payload


def _snapshot(job: _Job) -> dict[str, Any]:
    """Serialize a job for get_job / wait_job replies."""
    if job.status == 'running':
        envelope = pending_envelope(job.job_id, tool_name=job.tool_name, hint=job.hint)
        # Omit these unless a Sheets job recorded them so Drive/Docs envelopes
        # stay the stable pending shape.
        if job.stage or job.write_dispatched or job.write_accepted:
            envelope['stage'] = job.stage
            envelope['write_accepted'] = job.write_accepted
        if job.http_attempt:
            envelope['http_attempt'] = job.http_attempt
        if job.last_http_status:
            envelope['last_http_status'] = job.last_http_status
        return envelope
    if job.status == 'confirm_unread':
        return _confirm_snapshot(job)
    if job.status == 'done':
        return {
            'success': True,
            'code': 'job_done',
            'status': 'done',
            'job_id': job.job_id,
            'tool': job.tool_name,
            'result': job.result,
        }
    snapshot: dict[str, Any] = {
        'success': False,
        'code': job.code,
        'status': 'failed',
        'job_id': job.job_id,
        'tool': job.tool_name,
        'message': job.message,
    }
    # Only JobFailure carries a payload; unexpected raises stay message-only.
    if job.result is not None:
        snapshot['result'] = job.result
    return snapshot


def run_job(
    fn: Callable[[], T],
    *,
    soft_timeout_sec: float | None = None,
    tool_name: str = '',
    ttl_sec: float = _DEFAULT_TTL_SEC,
    hint: str = '',
    defer_result: Callable[[T], bool] | None = None,
    max_running_jobs: int = _DEFAULT_MAX_RUNNING_JOBS,
    max_registered_jobs: int = _DEFAULT_MAX_REGISTERED_JOBS,
    max_retained_result_bytes: int = _DEFAULT_MAX_RETAINED_RESULT_BYTES,
    max_result_bytes: int = _DEFAULT_MAX_RESULT_BYTES,
) -> T | dict[str, Any]:
    """Run ``fn`` in a daemon thread; return result or a pending envelope.

    Assumption: ``fn`` does not raise into the waiter — callers that need
    catch-all behavior (Sheets) wrap with ``tool_guard.run_tool`` inside ``fn``.
    Uncaught exceptions in the worker mark the job ``failed``.
    On soft timeout a ``wait`` call line is logged and the shared ``CallContext``
    is marked deferred so the eventual completion line carries the same ``job=``
    tag. ``hint`` rides along on every pending reply for this job, including
    later polls. Only timeout/defer-result jobs retain completed payloads;
    synchronous completions are removed before direct return. Admission and
    retained-result bounds are process-wide, using these deterministic defaults:
    16 running jobs, 128 registered jobs, 80 MiB per result, 256 MiB aggregate.
    When a fast completed result matches ``defer_result``, expose its existing
    job id for polling. The predicate is assumed not to raise.
    """
    timeout = _DEFAULT_SOFT_TIMEOUT_SEC if soft_timeout_sec is None else soft_timeout_sec
    started = time.monotonic()

    with _lock:
        _purge_expired(started)
        if (
            max_running_jobs <= 0
            or max_registered_jobs <= 0
            or sum(job.status == 'running' for job in _jobs.values()) >= max_running_jobs
            or len(_jobs) >= max_registered_jobs
        ):
            capacity = {
                'success': False,
                'code': 'job_capacity',
                'message': 'Async job capacity is full; retry later.',
                'status': 'failed',
            }
            if tool_name:
                capacity['tool'] = tool_name
            return capacity
        job_id = str(uuid.uuid4())
        job = _Job(
            job_id=job_id,
            tool_name=tool_name,
            hint=hint,
            ttl_sec=ttl_sec,
            max_retained_result_bytes=max(0, max_retained_result_bytes),
            max_result_bytes=max(0, max_result_bytes),
        )
        _jobs[job_id] = job
        _ensure_reaper_locked()

    ctx = CallContext(tool=tool_name, job_id=job_id)

    def worker() -> None:
        """Execute the job body under its call context and record done/failed."""
        with call_context(ctx):
            try:
                value = fn()
                with _lock:
                    if _jobs.get(job_id) is not job:
                        return
                    job.result = value
                    job.status = 'done'
                    job.finished_at = time.monotonic()
                    if job.exposed:
                        _retain_finished_result_locked(job)
            except JobUnconfirmed as exc:
                with _lock:
                    if _jobs.get(job_id) is not job:
                        return
                    job.result = exc.payload
                    job.status = 'confirm_unread'
                    job.code = 'confirm_unread'
                    job.message = 'confirm_unread'
                    job.finished_at = time.monotonic()
                    # Keep the id queryable even when the waiter is still blocked
                    # and has not yet marked the job exposed itself.
                    job.exposed = True
                    _retain_finished_result_locked(job)
            except JobFailure as exc:
                with _lock:
                    if _jobs.get(job_id) is not job:
                        return
                    job.result = exc.payload
                    job.status = 'failed'
                    job.message = 'tool failed'
                    job.finished_at = time.monotonic()
                    if job.exposed:
                        _retain_finished_result_locked(job)
            except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                msg = str(exc).strip() or type(exc).__name__
                logger.error('async job failed: %s', msg, extra={'dontFailTest': True})
                with _lock:
                    if _jobs.get(job_id) is not job:
                        return
                    job.status = 'failed'
                    job.message = msg
                    job.finished_at = time.monotonic()
            finally:
                job.done.set()

    thread = threading.Thread(target=worker, name=f'mcp-job-{job_id[:8]}', daemon=True)
    thread.start()

    if job.done.wait(timeout=timeout):
        with _lock:
            status = job.status
            result = job.result
            message = job.message
            if status == 'done':
                typed_result = cast(T, result)
                if defer_result is not None and defer_result(typed_result):
                    job.exposed = True
                    _retain_finished_result_locked(job)
                else:
                    _remove_job_locked(job_id)
                    return typed_result
            elif status == 'confirm_unread':
                job.exposed = True
                _retain_finished_result_locked(job)
                return cast(T, json.dumps(_snapshot(job)))
            else:
                _remove_job_locked(job_id)
                if result is not None:
                    return cast(T, result)
                return {
                    'success': False,
                    'code': 'job_failed',
                    'message': message,
                    'job_id': job_id,
                    'tool': tool_name,
                    'status': 'failed',
                }
        if status == 'done':
            if defer_result is not None:
                ctx.deferred = True
                log_tool_call(
                    tool=tool_name,
                    status='wait',
                    duration_ms=int((time.monotonic() - started) * 1000),
                    summary=f'job={job_id[:8]}',
                )
                return pending_envelope(job_id, tool_name=tool_name, hint=hint)
            return typed_result
    with _lock:
        # A worker can finish after Event.wait reports timeout but before this
        # lock is acquired. Expose and charge that result under the same lock.
        job.exposed = True
        if job.status != 'running':
            _retain_finished_result_locked(job)
        if job.status == 'confirm_unread':
            reply: T | dict[str, Any] = cast(T, json.dumps(_snapshot(job)))
        elif job.status == 'running':
            # Snapshot, not a fresh envelope, so a stage recorded before the
            # soft timeout is visible on this reply.
            reply = _snapshot(job)
        else:
            reply = pending_envelope(job_id, tool_name=tool_name, hint=hint)
    # Mark deferred before logging so this and later lines share the job tag.
    # Benign race: a worker finishing in the same instant may log without it.
    ctx.deferred = True
    log_tool_call(
        tool=tool_name,
        status='wait',
        duration_ms=int((time.monotonic() - started) * 1000),
        summary=f'job={job_id[:8]}',
    )
    return reply


def get_job(job_id: str, *, ttl_sec: float = _DEFAULT_TTL_SEC) -> dict[str, Any]:
    """Non-blocking snapshot for a job; unknown/expired ids return ``unknown_job``."""
    with _lock:
        _purge_expired(time.monotonic(), ttl_sec)
        job = _jobs.get(job_id)
        if job is None:
            return {
                'success': False,
                'code': 'unknown_job',
                'message': f'No job found for job_id={job_id}',
            }
        return _snapshot(job)


def wait_job(
    job_id: str,
    *,
    soft_timeout_sec: float | None = None,
    ttl_sec: float = _DEFAULT_TTL_SEC,
) -> dict[str, Any]:
    """Block up to soft timeout for job completion; re-return pending if still running.

    Used by ``get_async_result`` so the soft timeout is the agent check-in interval.
    Already-finished jobs return immediately (no sleep).
    """
    timeout = _DEFAULT_SOFT_TIMEOUT_SEC if soft_timeout_sec is None else soft_timeout_sec
    with _lock:
        _purge_expired(time.monotonic(), ttl_sec)
        job = _jobs.get(job_id)
        if job is None:
            return {
                'success': False,
                'code': 'unknown_job',
                'message': f'No job found for job_id={job_id}',
            }
        if job.status != 'running':
            return _snapshot(job)
        done_event = job.done
    done_event.wait(timeout=timeout)
    return get_job(job_id, ttl_sec=ttl_sec)
