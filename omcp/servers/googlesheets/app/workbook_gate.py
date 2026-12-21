# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Order Sheets traffic for one spreadsheet around its recalculation.

A write to a central tab restarts the recalculation that pending reads of
computed values are waiting on, so overlapping the two makes both slower. Reads
of computed values therefore wait for writes to that spreadsheet to drain.
Reads that do not depend on recalculation (``FORMULA`` value renders, metadata
GETs) are classified separately so verifying a write stays cheap.

Classification needs more than the HTTP method: the same ``/values`` GET is a
recalculation-bound read or a cheap formula read depending on
``valueRenderOption``, so the query string is parsed too.

Every job takes a FIFO ticket when its worker starts (``attach_job``), before
any Google request. The ticket is bound to a spreadsheet queue on the job's
first admission, which is what preserves "write invoked first runs first" for a
sequential agent even though the soft timeout leaves both workers in flight.

Each spreadsheet condition protects only its own bookkeeping. The global lock
protects state creation and the ticket sequence, and no lock is held while a
Google request is on the network.
"""

import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from call_log import colorize_state  # pylint: disable=import-error

logger = logging.getLogger(__name__)

DEFAULT_READ_GATE_WAIT_SEC = 60.0

# Churn tuning. Defaults are documented in the server README.
DEFAULT_BUSY_5XX_STREAK = 2
DEFAULT_BUSY_5XX_WINDOW_SEC = 120.0
DEFAULT_BUSY_SLOW_SEC = 30.0
DEFAULT_SETTLE_FAST_SEC = 5.0
DEFAULT_BUSY_CALM_SEC = 15.0

# Request kinds. `computed_read` waits on recalculation; `light_read` does not.
KIND_WRITE = 'write'
KIND_COMPUTED_READ = 'computed_read'
KIND_LIGHT_READ = 'light_read'

# Why a workbook entered busy mode, as logged on the enter line.
REASON_5XX_STREAK = '503_streak'
REASON_SLOW_BATCH_GET = 'slow_batchGet'
REASON_SETTLE_SLOW = 'settle_slow'

_SPREADSHEET_URI = re.compile(r'/v4/spreadsheets/(?P<id>[^/:?]+)(?P<rest>[^?]*)')
_UNSAFE_LOG_CHARS = re.compile(r'[^A-Za-z0-9._-]')


@dataclass
class _Workbook:
    """Everything the gate tracks for one spreadsheet.

    ``condition`` is both the lock for these fields and how waiters are woken;
    ticket sets carry issue order so a drain can compare a waiting write with
    the reads that were issued before it.
    """

    condition: threading.Condition = field(default_factory=threading.Condition)
    in_flight_writes: int = 0
    waiting_writes: set[int] = field(default_factory=set)
    waiting_reads: set[int] = field(default_factory=set)
    in_flight_reads: set[int] = field(default_factory=set)
    busy: bool = False
    busy_since: float = 0.0
    busy_reason: str = ''
    recent_5xx: deque[float] = field(default_factory=deque)
    last_signal_at: float = 0.0
    last_settle_ok_at: float = 0.0
    settle_needed: bool = False
    settling: bool = False
    last_settle_at: float = 0.0


_lock = threading.Lock()
_workbooks: dict[str, _Workbook] = {}

# The settle probe is a Sheets call of its own. Auth registers the real one;
# tests install a double. The ContextVar marks the thread running it so the
# probe's request bypasses the gate instead of waiting on the admission it is
# meant to unblock.
_settle_probe: Callable[[str], None] | None = None
_settle_running: ContextVar[bool] = ContextVar('sheets_settle_probe', default=False)

# Issue order across jobs. One global sequence serves every spreadsheet: tickets
# are only ever compared within a spreadsheet, and a shared counter keeps the
# comparison faithful to the order workers actually started.
_ticket_seq = 0
_job_ticket: ContextVar[int | None] = ContextVar('sheets_job_ticket', default=None)


def _env_number(name: str, default: float, *, minimum: float) -> float:
    """Return a numeric tuning value from the environment, or its default.

    Misconfiguration raises rather than silently disabling a churn signal,
    matching how the other Sheets budgets read their environment.
    """
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a number >= {minimum:g}, got {raw!r}') from exc
    if value < minimum:
        raise ValueError(f'{name} must be a number >= {minimum:g}, got {value}')
    return value


def read_gate_wait_sec() -> float:
    """Return the cap on how long a read waits for writes, where zero disables waiting."""
    raw = os.environ.get('GOOGLE_SHEETS_READ_GATE_WAIT_SEC', '').strip()
    if not raw:
        return DEFAULT_READ_GATE_WAIT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_READ_GATE_WAIT_SEC must be a non-negative number, got {raw!r}') from exc
    if value < 0:
        raise ValueError(f'GOOGLE_SHEETS_READ_GATE_WAIT_SEC must be >= 0, got {value}')
    return value


def busy_5xx_streak() -> int:
    """Return how many transient 5xx inside the window enter busy mode."""
    return int(_env_number('GOOGLE_SHEETS_BUSY_5XX_STREAK', DEFAULT_BUSY_5XX_STREAK, minimum=1))


def busy_5xx_window_sec() -> float:
    """Return the rolling window over which transient 5xx are counted."""
    return _env_number('GOOGLE_SHEETS_BUSY_5XX_WINDOW_SEC', DEFAULT_BUSY_5XX_WINDOW_SEC, minimum=0.0)


def busy_slow_sec() -> float:
    """Return the computed-read duration that counts as churn on its own."""
    return _env_number('GOOGLE_SHEETS_BUSY_SLOW_SEC', DEFAULT_BUSY_SLOW_SEC, minimum=0.0)


def settle_fast_sec() -> float:
    """Return the ceiling under which a settle probe counts as healthy."""
    return _env_number('GOOGLE_SHEETS_SETTLE_FAST_SEC', DEFAULT_SETTLE_FAST_SEC, minimum=0.0)


def busy_calm_sec() -> float:
    """Return how long churn must stay quiet before busy mode can end."""
    return _env_number('GOOGLE_SHEETS_BUSY_CALM_SEC', DEFAULT_BUSY_CALM_SEC, minimum=0.0)


def _renders_formula(uri: str) -> bool:
    """Return True when the request asks Sheets for stored formulas.

    ``values.batchGet`` repeats ``valueRenderOption`` in the query string and
    ``values.get`` carries it once; either way a FORMULA render returns what is
    stored rather than what a recalculation would produce.
    """
    params = parse_qs(urlsplit(uri).query)
    return any(str(value).strip().upper() == 'FORMULA' for value in params.get('valueRenderOption', []))


def classify(uri: str, http_method: str) -> tuple[str | None, str]:
    """Return the spreadsheet id and gate kind for one Google request.

    Only Sheets ``/v4/spreadsheets/{id}`` requests carry a gate key; Drive and
    Apps Script calls are never gated. Mutating HTTP methods are writes. Among
    GETs, only the ``/values`` collection can block on recalculation, and then
    only when it is not asking for FORMULA — Sheets defaults that read to
    ``UNFORMATTED_VALUE``, so an absent option counts as computed. Every other
    GET (metadata, grid data, developer metadata) is light.
    """
    match = _SPREADSHEET_URI.search(uri)
    spreadsheet_id = match.group('id') if match else None
    if http_method.upper() != 'GET':
        return spreadsheet_id, KIND_WRITE
    rest = match.group('rest') if match else ''
    if not rest.startswith('/values'):
        return spreadsheet_id, KIND_LIGHT_READ
    return spreadsheet_id, KIND_LIGHT_READ if _renders_formula(uri) else KIND_COMPUTED_READ


def attach_job() -> int:
    """Take this job's FIFO ticket and record it for the current worker.

    Called once when a tool job's worker thread starts, before any Google
    request, so the ticket reflects invoke order rather than whichever worker
    reaches the network first. Each worker thread has its own context, so the
    ticket never leaks between jobs.
    """
    global _ticket_seq  # pylint: disable=global-statement
    with _lock:
        _ticket_seq += 1
        ticket = _ticket_seq
    _job_ticket.set(ticket)
    return ticket


def begin_job(spreadsheet_id: str = '') -> int:
    """Take a ticket and optionally materialize the spreadsheet queue (tests).

    Production jobs use ``attach_job`` from the Sheets worker and bind the
    spreadsheet on first admission via ``ensure_ticket``. This helper remains for
    unit tests that want an explicit spreadsheet bind at mint time.
    """
    ticket = attach_job()
    if spreadsheet_id:
        _condition(spreadsheet_id)
    return ticket


def current_ticket() -> int | None:
    """Return this worker's FIFO ticket, or None when no job attached one."""
    return _job_ticket.get()


def ensure_ticket() -> int:
    """Return this worker's ticket, minting one if the job never attached.

    A request outside a tool job (health checks, direct client use) still needs
    a position in the queue; taking one late is correct because nothing earlier
    was waiting on its behalf.
    """
    ticket = _job_ticket.get()
    return ticket if ticket is not None else attach_job()


def _workbook(spreadsheet_id: str) -> _Workbook:
    """Return one spreadsheet's gate state, creating it on first use."""
    with _lock:
        state = _workbooks.get(spreadsheet_id)
        if state is None:
            state = _Workbook()
            _workbooks[spreadsheet_id] = state
        return state


def _condition(spreadsheet_id: str) -> threading.Condition:
    """Return the condition whose lock protects one spreadsheet's gate state."""
    return _workbook(spreadsheet_id).condition


def _short(spreadsheet_id: str) -> str:
    """Return a log-safe truncated spreadsheet id, matching ``mcp api`` lines."""
    return _UNSAFE_LOG_CHARS.sub('', spreadsheet_id)[:8]


def set_settle_probe(probe: Callable[[str], None] | None) -> None:
    """Install the callable that checks whether Google is answering again.

    Auth registers a one-cell FORMULA read; tests install a double. Registering
    is idempotent because the probe is stateless.
    """
    global _settle_probe  # pylint: disable=global-statement
    _settle_probe = probe


def settle_probe_active() -> bool:
    """Return True while this thread is executing the settle probe itself."""
    return _settle_running.get()


def run_settle_probe(spreadsheet_id: str) -> bool:
    """Run the stored-value probe once, bypassing the gate.

    Returns False when no probe is registered. The probe is a FORMULA read of
    one cell: it must not wait on this gate or on recalculation. Failures
    propagate so the caller can report confirm_unread instead of issuing the
    computed read the probe stands in for.
    """
    probe = _settle_probe
    if probe is None:
        return False
    token = _settle_running.set(True)
    try:
        probe(spreadsheet_id)
    finally:
        _settle_running.reset(token)
    return True


def _write_may_run(state: _Workbook, ticket: int) -> bool:
    """Return True when no earlier computed read is owed a drain turn.

    Only busy mode holds writes back. The comparison is by ticket, so a write
    passes reads that were issued after it and waits for the ones issued before.
    """
    if not state.busy:
        return True
    return not any(earlier < ticket for earlier in (*state.waiting_reads, *state.in_flight_reads))


def _read_may_run(state: _Workbook, ticket: int) -> bool:
    """Return True when no earlier-or-in-flight write blocks this computed read.

    Busy mode holds a later read until every earlier write has finished — not
    merely until that write is admitted. Checking ``in_flight_writes`` closes the
    window where a write drops out of ``waiting_writes`` and the read would
    otherwise run concurrently with it.
    """
    if not state.busy:
        return True
    if state.in_flight_writes:
        return False
    return not any(earlier < ticket for earlier in state.waiting_writes)


def _wait_cap(max_wait_sec: float | None) -> float:
    """Return the admission wait cap, defaulting to the read gate cap."""
    return read_gate_wait_sec() if max_wait_sec is None else max(0.0, max_wait_sec)


def admit_write(spreadsheet_id: str, drain_wait_sec: float | None = None) -> bool:
    """Claim a write slot, waiting only while an earlier computed read drains.

    Returns False when the wait cap expired before the drain finished; the
    caller still holds the write slot and may proceed, because the job deadline
    — not this gate — decides when a request has waited too long.
    """
    ticket = ensure_ticket()
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    # Read the caps before taking the lock: misconfigured tuning then raises
    # without leaving a half-registered ticket behind.
    drain_cap = _wait_cap(drain_wait_sec)
    with condition:
        state.waiting_writes.add(ticket)
        admitted = _write_may_run(state, ticket)
        if not admitted:
            # Waiting reads must see this write before they queue behind it.
            condition.notify_all()
            admitted = condition.wait_for(lambda: _write_may_run(state, ticket), timeout=drain_cap)
        state.waiting_writes.discard(ticket)
        state.in_flight_writes += 1
        condition.notify_all()
    return admitted


def release_write(spreadsheet_id: str) -> None:
    """Drop this request's write claim and require a settle before computed reads."""
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    with condition:
        state.in_flight_writes = max(0, state.in_flight_writes - 1)
        state.settle_needed = True
        condition.notify_all()
    # Write-only churn still needs a path to exit busy when calm returns.
    maybe_exit_busy(spreadsheet_id)


@contextmanager
def writing(spreadsheet_id: str, drain_wait_sec: float | None = None) -> Iterator[None]:
    """Hold a write claim for the duration of one Google request.

    The claim is released even when the write raises, so a failed write cannot
    keep later reads waiting. No lock is held while the request is on the
    network.
    """
    admit_write(spreadsheet_id, drain_wait_sec)
    try:
        yield
    finally:
        release_write(spreadsheet_id)


def admit_computed_read(
    spreadsheet_id: str,
    write_wait_sec: float | None = None,
    drain_wait_sec: float | None = None,
    slot_wait_sec: float | None = None,
) -> bool:
    """Wait for the calculated-read slot, then for writes, then settle.

    One calculated read is in flight per workbook. The slot wait is the only
    stage that refuses to proceed when it expires: a second calculated read
    must not start while the first is still open. After the slot is claimed,
    in-flight writes drain (bounded by the read gate cap), a settle probe
    confirms Google is answering after those writes, and — only while busy —
    the read waits behind any write issued before it. A False from those later
    stages still proceeds, bounded by the job deadline.

    Raises ValueError ``calculated_read_busy`` when the slot wait expires
    before the earlier calculated read finishes.
    """
    ticket = ensure_ticket()
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    write_cap = _wait_cap(write_wait_sec)
    drain_cap = _wait_cap(drain_wait_sec)
    slot_cap = _wait_cap(slot_wait_sec)
    claimed = False
    with condition:
        state.waiting_reads.add(ticket)
        condition.notify_all()
        acquired = not state.in_flight_reads or condition.wait_for(lambda: not state.in_flight_reads, timeout=slot_cap)
        state.waiting_reads.discard(ticket)
        if not acquired:
            condition.notify_all()
            raise ValueError('calculated_read_busy')
        # Claim before dropping the lock so the next calculated read stays queued.
        state.in_flight_reads.add(ticket)
        claimed = True
        condition.notify_all()
    try:
        with condition:
            drained = not state.in_flight_writes or condition.wait_for(
                lambda: not state.in_flight_writes, timeout=write_cap
            )
        _settle(spreadsheet_id, max_wait_sec=drain_cap)
        with condition:
            admitted = _read_may_run(state, ticket) or condition.wait_for(
                lambda: _read_may_run(state, ticket), timeout=drain_cap
            )
    except BaseException:
        if claimed:
            release_computed_read(spreadsheet_id)
        raise
    return drained and admitted


def release_computed_read(spreadsheet_id: str) -> None:
    """Drop this request's computed-read claim, letting a queued write proceed."""
    ticket = current_ticket()
    if ticket is None:
        return
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    with condition:
        state.in_flight_reads.discard(ticket)
        condition.notify_all()


@contextmanager
def computed_reading(
    spreadsheet_id: str,
    write_wait_sec: float | None = None,
    drain_wait_sec: float | None = None,
    slot_wait_sec: float | None = None,
) -> Iterator[None]:
    """Hold a computed-read claim for one Google request, releasing on failure.

    Admission is inside the ``try`` because releasing a read claim only discards
    this ticket: unlike the shared write counter, releasing one that was never
    taken cannot disturb another request.
    """
    try:
        admit_computed_read(spreadsheet_id, write_wait_sec, drain_wait_sec, slot_wait_sec)
        yield
    finally:
        release_computed_read(spreadsheet_id)


def _needs_settle(state: _Workbook, now: float) -> bool:
    """Return True when a probe should run before the next computed read.

    A completed write always earns one probe. While busy, probes also repeat at
    the settle-fast interval, because a fast answer is what proves the churn is
    over and lets the workbook reopen.
    """
    if state.settle_needed:
        return True
    return state.busy and now - state.last_settle_at >= settle_fast_sec()


def _settle(spreadsheet_id: str, *, max_wait_sec: float) -> None:
    """Run at most one settle probe for this epoch and feed the result to churn.

    Concurrent readers do not each probe: the first one runs it and the rest
    wait for that result. Only **transient** probe failures (5xx / timeout) count
    as churn; other failures leave the epoch cleared without proving calm or
    entering busy, matching an unregistered probe.

    Assumption: with no probe registered (unit tests, or before the Sheets
    client is built) the epoch is treated as settled, so a workbook can still
    leave busy mode instead of latching.
    """
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    with condition:
        if not _needs_settle(state, time.monotonic()):
            return
        if state.settling:
            condition.wait_for(lambda: not state.settling, timeout=max_wait_sec)
            return
        state.settling = True
    probe = _settle_probe
    record: bool | None = True  # True/False -> note outcome; None -> unavailable
    started = time.monotonic()
    try:
        try:
            if probe is not None:
                token = _settle_running.set(True)
                try:
                    probe(spreadsheet_id)
                finally:
                    _settle_running.reset(token)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            # Inline transient check — avoid importing api_retry (pulls Django-facing deps).
            status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
            if status in {500, 502, 503, 504} or isinstance(exc, (TimeoutError, OSError)):
                record = False
            else:
                # Non-transient (403/404/deadline_exceeded/…) — do not latch busy.
                record = None
    finally:
        # Clearing in `finally` matters: a probe that escapes with something
        # other than Exception must not leave every later read waiting on a
        # settle epoch that will never end.
        with condition:
            state.settling = False
            state.settle_needed = False
            state.last_settle_at = time.monotonic()
            condition.notify_all()
    if record is not None:
        note_settle_result(spreadsheet_id, duration_sec=time.monotonic() - started, ok=record)


def wait_for_writes(spreadsheet_id: str, max_wait_sec: float) -> bool:
    """Wait on the spreadsheet predicate until writes drain or the cap expires.

    False is not itself a failure: after the configured cap, the caller may
    proceed unless the enclosing job deadline is exhausted. Continuous writes
    can therefore delay a read only up to this bound.
    """
    state = _workbook(spreadsheet_id)
    if max_wait_sec <= 0:
        return not state.in_flight_writes
    condition = _condition(spreadsheet_id)
    with condition:
        return condition.wait_for(lambda: not state.in_flight_writes, timeout=max_wait_sec)


def is_busy(spreadsheet_id: str) -> bool:
    """Return True while this workbook is in churn-driven busy mode."""
    if not spreadsheet_id:
        return False
    state = _workbook(spreadsheet_id)
    with _condition(spreadsheet_id):
        return state.busy


def _signal_churn(spreadsheet_id: str, reason: str, *, now: float, fired: bool) -> None:
    """Record a churn signal, entering busy the first time one fires.

    Every signal restarts the calm window, including one that is not enough to
    enter busy on its own — a lone 5xx is still evidence the workbook is not
    calm. The enter line is logged outside the lock and exactly once per
    open -> busy transition.
    """
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    with condition:
        state.last_signal_at = now
        entering = fired and not state.busy
        if entering:
            state.busy = True
            state.busy_since = now
            state.busy_reason = reason
            # A settle that succeeded before the churn says nothing about now.
            state.last_settle_ok_at = 0.0
            condition.notify_all()
    if entering:
        logger.info(
            'mcp workbook %s ss=%s reason=%s',
            colorize_state('busy enter'),
            _short(spreadsheet_id),
            reason,
            extra={'dontFailTest': True},
        )


def note_transient_5xx(spreadsheet_id: str | None) -> None:
    """Count one retryable Google 5xx against this workbook's streak.

    Called from the retry layer for every transient failure, including the one
    that exhausts the retry budget. Requests without a spreadsheet id (Drive,
    Apps Script) carry no workbook to mark.
    """
    if not spreadsheet_id:
        return
    now = time.monotonic()
    window = busy_5xx_window_sec()
    streak = busy_5xx_streak()
    state = _workbook(spreadsheet_id)
    with _condition(spreadsheet_id):
        state.recent_5xx.append(now)
        while state.recent_5xx and now - state.recent_5xx[0] > window:
            state.recent_5xx.popleft()
        fired = len(state.recent_5xx) >= streak
    _signal_churn(spreadsheet_id, REASON_5XX_STREAK, now=now, fired=fired)


def note_slow_computed(spreadsheet_id: str | None, duration_sec: float) -> None:
    """Record how long a computed read took; a slow one is churn by itself."""
    if not spreadsheet_id or duration_sec < busy_slow_sec():
        return
    _signal_churn(spreadsheet_id, REASON_SLOW_BATCH_GET, now=time.monotonic(), fired=True)


def note_settle_result(spreadsheet_id: str, *, duration_sec: float, ok: bool) -> None:
    """Record a settle probe outcome and let it toggle busy mode either way.

    A probe that fails or answers slowly is the most direct churn evidence
    there is; one that answers fast is the precondition for leaving busy mode,
    so this also attempts the exit rather than waiting for the next request.
    """
    if not spreadsheet_id:
        return
    now = time.monotonic()
    if not ok or duration_sec >= settle_fast_sec():
        _signal_churn(spreadsheet_id, REASON_SETTLE_SLOW, now=now, fired=True)
        return
    state = _workbook(spreadsheet_id)
    with _condition(spreadsheet_id):
        state.last_settle_ok_at = now
    maybe_exit_busy(spreadsheet_id)


def maybe_exit_busy(spreadsheet_id: str) -> bool:
    """Leave busy mode when the workbook has proved calm, logging held time.

    All three conditions from the design must hold: a settle probe answered
    fast *after* the transition, no write is in flight, and the calm window has
    elapsed since the last churn signal. Returns whether this call performed the
    transition, so callers can tell an exit from an already-open workbook.
    """
    if not spreadsheet_id:
        return False
    calm = busy_calm_sec()
    now = time.monotonic()
    state = _workbook(spreadsheet_id)
    condition = _condition(spreadsheet_id)
    with condition:
        settled = state.last_settle_ok_at >= state.busy_since and state.last_settle_ok_at > 0.0
        if not state.busy or state.in_flight_writes or not settled or now - state.last_signal_at < calm:
            return False
        held_ms = int((now - state.busy_since) * 1000)
        state.busy = False
        state.busy_reason = ''
        state.busy_since = 0.0
        state.recent_5xx.clear()
        condition.notify_all()
    logger.info(
        'mcp workbook %s ss=%s held_ms=%d',
        colorize_state('busy exit'),
        _short(spreadsheet_id),
        held_ms,
        extra={'dontFailTest': True},
    )
    return True


def reset() -> None:
    """Drop all gate state for tests, assuming no active request is using it."""
    global _ticket_seq  # pylint: disable=global-statement
    with _lock:
        _workbooks.clear()
        _ticket_seq = 0
    _job_ticket.set(None)
