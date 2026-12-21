# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Per-job wall-clock budget for Sheets work.

Retry attempt caps bound sleep, not wall time: each attempt may burn the full
socket timeout. This module is the one budget every layer consults so slow
workbooks fail actionably instead of continuing after the caller has left.
"""

import os
import time
from contextvars import ContextVar

from . import job_progress

DEFAULT_JOB_DEADLINE_SEC = 600.0
DEFAULT_READ_GATE_BUDGET_SEC = 15.0

_deadline: ContextVar[float | None] = ContextVar('sheets_job_deadline', default=None)
# Independent of the job budget. Set only after a write has already been sent
# and the job deadline is spent, so the confirmation read is not refused at 0s.
_read_gate_until: ContextVar[float | None] = ContextVar('sheets_read_gate_until', default=None)


class DeadlineExceeded(ValueError):
    """Signal that a job budget is spent while preserving stable error mapping."""


class ConfirmUnread(ValueError):
    """The write was sent, but the confirmation read did not finish.

    This is not a ``DeadlineExceeded``. Callers that map every deadline to a
    failed job must keep this separate so a landed insert is not retried.
    """

    code = 'confirm_unread'

    def __init__(self, message: str, payload: dict | None = None) -> None:
        """Keep an optional structured payload for the job snapshot."""
        super().__init__(message)
        self.payload = payload


class CalculationNotReadable(ValueError):
    """A calculated read never received a snapshot within the job budget.

    Sheets ends one calculated request at its processing limit. Further tries
    of that same request only add load, so the job stops with this code and
    the caller retries the read later.
    """

    code = 'calculation_not_readable'

    def __init__(self, message: str = 'calculation_not_readable') -> None:
        """Store the agent-facing payload. The hint is recovery advice, not a new read."""
        super().__init__(message)
        self.payload = {
            'success': False,
            'code': self.code,
            'message': message,
            'hint': (
                'Calculated values were not ready. Retry this read later. '
                'value_render="FORMULA" reads stored formulas without waiting for recalculation.'
            ),
        }


def job_deadline_sec() -> float:
    """Return the positive per-job budget from the environment, defaulting to 600 seconds."""
    raw = os.environ.get('GOOGLE_SHEETS_JOB_DEADLINE_SEC', '').strip()
    if not raw:
        return DEFAULT_JOB_DEADLINE_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_JOB_DEADLINE_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_SHEETS_JOB_DEADLINE_SEC must be > 0, got {value}')
    return value


def read_gate_budget_sec() -> float:
    """Return the post-write confirmation budget, defaulting to 15 seconds."""
    raw = os.environ.get('GOOGLE_SHEETS_READ_GATE_BUDGET_SEC', '').strip()
    if not raw:
        return DEFAULT_READ_GATE_BUDGET_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_READ_GATE_BUDGET_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_SHEETS_READ_GATE_BUDGET_SEC must be > 0, got {value}')
    return value


def start(budget_sec: float) -> None:
    """Install a deadline ``budget_sec`` from now in the current job context."""
    _deadline.set(time.monotonic() + budget_sec)
    _read_gate_until.set(None)
    job_progress.reset_thread()


def clear() -> None:
    """Remove the installed deadline for tests and non-job call paths."""
    _deadline.set(None)
    _read_gate_until.set(None)
    job_progress.reset_thread()


def grant_read_gate_budget(budget_sec: float) -> None:
    """Give the confirmation read ``budget_sec`` when the job deadline is spent.

    A second call does not extend the grant. The job deadline still governs
    while it has time left; this only covers the overrun-at-entry case.
    """
    if _read_gate_until.get() is not None:
        return
    _read_gate_until.set(time.monotonic() + budget_sec)


def remaining() -> float | None:
    """Return seconds left, or None when no deadline is installed.

    Once the job deadline is spent, a confirmation grant (if one was issued)
    is the time left. Callers that have not granted one still see the overrun.
    """
    now = time.monotonic()
    at = _deadline.get()
    left = None if at is None else at - now
    grant_at = _read_gate_until.get()
    if grant_at is None:
        return left
    if left is None or left <= 0:
        return grant_at - now
    return left


def check(stage: str) -> None:
    """Raise a stable deadline failure naming the stage when the budget is spent."""
    left = remaining()
    if left is not None and left <= 0:
        raise DeadlineExceeded(f'deadline_exceeded:stage={stage},overrun={-left:.0f}s')
