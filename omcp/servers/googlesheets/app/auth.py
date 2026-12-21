# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Service Account Authentication for Sheets API."""

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import googleapiclient.http as googleapiclient_http
import httplib2
from google.oauth2 import service_account
from google_auth_httplib2 import AuthorizedHttp
from google_auth_httplib2 import Request as GoogleAuthRequest
from googleapiclient.discovery import Resource, build
from googleapiclient.http import HttpRequest

from . import api_retry, api_trace, deadline, job_progress, workbook_gate

# Scopes required for full Sheets API access
SCOPES = [
    'https://www.googleapis.com/auth/spreadsheets',  # Full read/write access
    'https://www.googleapis.com/auth/drive',  # Full Drive access for sharing and permissions
    'https://www.googleapis.com/auth/script.projects',  # Apps Script project management
]

# googleapiclient default is 60s; large sheet reads often need longer.
_DEFAULT_API_TIMEOUT_SEC = 300.0
# A write attempt should live long enough to receive Sheets' 180s processing
# timeout, and no longer: silence after that is a lost response.
_DEFAULT_WRITE_ATTEMPT_TIMEOUT_SEC = 200.0

# Never hand httplib2 a non-positive timeout: a sliver of budget must still make
# a real attempt rather than configuring an immediate socket failure.
_MIN_ATTEMPT_TIMEOUT_SEC = 1.0

# Unqualified A1 addresses the first sheet, so the settle probe stays one cheap
# cell on any workbook without first asking for its sheet titles.
_SETTLE_PROBE_RANGE = 'A1'


def _api_timeout_sec() -> float:
    """Return Sheets/Drive HTTP socket timeout seconds from env (default 300)."""
    raw = os.environ.get('GOOGLE_SHEETS_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_API_TIMEOUT_SEC
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}') from exc
    if timeout <= 0:
        raise ValueError(f'GOOGLE_SHEETS_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}')
    return timeout


def get_auth_request() -> GoogleAuthRequest:
    """Build token preparation transport using the Sheets timeout setting."""
    return GoogleAuthRequest(httplib2.Http(timeout=_api_timeout_sec()))


def write_attempt_timeout_sec() -> float:
    """Return the socket cap for one Sheets write attempt (default 200 seconds)."""
    raw = os.environ.get('GOOGLE_SHEETS_WRITE_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_WRITE_ATTEMPT_TIMEOUT_SEC
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_WRITE_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}') from exc
    if timeout <= 0:
        raise ValueError(f'GOOGLE_SHEETS_WRITE_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}')
    return timeout


def _clamped_timeout_sec(*, write: bool = False) -> float:
    """Return the socket timeout for one attempt, bounded by the job's budget.

    The timeout is the smaller of the configured socket timeout and the job's
    remaining deadline, so a hung request cannot outlive its job. Writes use
    their own cap, a little above Sheets' processing limit. The one-second
    floor avoids passing a non-positive timeout if the budget expires between a
    stage check and the attempt; callers refuse the attempt outright once the
    budget is fully spent.
    """
    timeout = write_attempt_timeout_sec() if write else _api_timeout_sec()
    left = deadline.remaining()
    if left is not None:
        timeout = max(_MIN_ATTEMPT_TIMEOUT_SEC, min(timeout, left))
    return timeout


def _authorized_http(credentials: service_account.Credentials) -> AuthorizedHttp:
    """Build an AuthorizedHttp with a bounded socket/read timeout.

    The initial timeout is deadline-clamped here; `_deadline_clamped` re-clamps
    it before every retry attempt, since this object is constructed once per
    request but executed once per attempt.

    `decode_limit_ratio=0` turns off httplib2's gzip amplification guard (>= 0.32),
    which otherwise aborts any response past 10 MiB that decompresses more than
    100x. Sheets `includeGridData` pages repeat one identical `effectiveFormat`
    object per cell and legitimately compress well past that, so the guard rejects
    valid replies. Only the ratio check is disabled; httplib2's 10 GiB hard output
    cap still applies, and the peer is Google's API over TLS.
    """
    return AuthorizedHttp(credentials, http=httplib2.Http(timeout=_clamped_timeout_sec(), decode_limit_ratio=0))


def _request_builder(credentials: service_account.Credentials) -> Callable[..., HttpRequest]:
    """Return a discovery requestBuilder that uses a fresh httplib2.Http per call.

    httplib2.Http is not thread-safe; FastMCP may run concurrent tool calls, so
    each Google API request must own its own connection pool.
    """

    def build_request(_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        """Allocate a new AuthorizedHttp for this request only.

        googleapiclient passes the bootstrap ``http``; replace it so concurrent
        requests never share one httplib2 connection pool. The request is then
        wrapped with the read-after-write gate and retry handling for HTTP 429
        rate limits and transient 5xx responses.

        Wrappers run outermost-first as retry -> gate -> clamp -> trace, so every
        retry attempt re-waits the gate and re-clamps its socket timeout. The
        trace wrapper records the HTTP duration; the retry layer uses that
        figure so time spent waiting on the gate is not part of the attempt.
        """
        request = googleapiclient_http.HttpRequest(_authorized_http(credentials), *args, **kwargs)
        return api_retry.wrap_http_request(_gated(_deadline_clamped(_traced(request))))

    return build_request


def _gate_waits() -> tuple[float, float, float]:
    """Return the (write wait, busy drain, calculated-read slot) caps in seconds.

    Waiting for in-flight writes and the busy drain share the read-gate cap, so
    one open calculated read cannot hold a later write for the rest of the job.
    The calculated-read slot may use the remaining job budget: the second read
    has to wait until the first finishes rather than starting beside it.
    """
    write_wait = workbook_gate.read_gate_wait_sec()
    left = deadline.remaining()
    if left is None:
        return write_wait, write_wait, write_wait
    left = max(0.0, left)
    capped = min(write_wait, left)
    return capped, capped, left


def _write_landed() -> bool:
    """Return True once this job has sent or finished its mutating RPC."""
    return job_progress.write_dispatched() or job_progress.write_accepted()


def _confirm_unread(stage: str) -> deadline.ConfirmUnread:
    """Build confirm_unread, including an overrun only when time is actually gone."""
    left = deadline.remaining()
    if left is not None and left < 0:
        return deadline.ConfirmUnread(f'confirm_unread:stage={stage},overrun={-left:.0f}s')
    return deadline.ConfirmUnread(f'confirm_unread:stage={stage}')


def _cheap_stored_confirm(spreadsheet_id: str) -> bool:
    """Confirm with the FORMULA settle probe, not a read that waits on recalc.

    Returns True when the probe ran. A probe that fails for any reason,
    including an HTTP status, is confirm_unread: the write may already be on
    the grid. Returns False when no probe is registered.
    """
    try:
        return bool(workbook_gate.run_settle_probe(spreadsheet_id))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise _confirm_unread('read_gate') from exc


def _prepare_confirmation(kind: str, spreadsheet_id: str) -> bool:
    """Give a post-write confirm its own budget.

    Returns True when a computed read was confirmed by the stored-value probe
    and must not be issued. A spent deadline before any write stays
    ``DeadlineExceeded``. Light reads fall through and run under the grant.
    """
    if not _write_landed():
        return False
    left = deadline.remaining()
    if left is None or left > 0:
        return False
    job_progress.note_stage('read_gate')
    deadline.grant_read_gate_budget(deadline.read_gate_budget_sec())
    if kind != workbook_gate.KIND_COMPUTED_READ:
        return False
    if not _cheap_stored_confirm(spreadsheet_id):
        raise _confirm_unread('read_gate')
    return True


def _check_read_gate() -> None:
    """Refuse a confirmation that has no time left without calling it a failed write."""
    try:
        deadline.check('read_gate')
    except deadline.DeadlineExceeded as exc:
        if _write_landed():
            raise _confirm_unread('read_gate') from exc
        raise


def _gated(request: HttpRequest) -> HttpRequest:
    """Order this request against concurrent traffic to the same spreadsheet.

    Writes claim a slot and, while the workbook is busy, wait for computed reads
    issued before them. Computed reads wait for in-flight writes, a settle
    probe, and their drain turn. Light reads (FORMULA renders, metadata) only
    wait for in-flight writes, so verifying a write stays cheap. Requests
    without a Sheets spreadsheet id pass through unchanged.
    """
    spreadsheet_id, kind = workbook_gate.classify(request.uri, request.method)
    if spreadsheet_id is None:
        return request
    original_execute = request.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Admit this request through the gate, then run it under the deadline."""
        if workbook_gate.settle_probe_active():
            # The settle probe is the gate's own liveness check: gating it would
            # queue it behind the admission it is running to unblock.
            return original_execute(*args, **kwargs)
        write_wait, drain_wait, slot_wait = _gate_waits()
        if kind == workbook_gate.KIND_WRITE:
            # api_retry re-enters this same request. A new request is blocked
            # only while the previous write's response is still missing, so a
            # later batchUpdate in the same call (chart styling) can still run
            # after the first RPC has returned.
            seen = job_progress.note_write_request(request)
            response_missing = job_progress.write_dispatched() and not job_progress.write_accepted()
            if response_missing and not seen:
                raise _confirm_unread('write_rpc')
            with workbook_gate.writing(spreadsheet_id, drain_wait):
                return original_execute(*args, **kwargs)
        if _prepare_confirmation(kind, spreadsheet_id):
            # The FORMULA probe already confirmed the write. Do not issue the
            # recalc-bound read that this request would have been.
            return {'confirmed': True, 'valueRenderOption': 'FORMULA'}
        if kind == workbook_gate.KIND_COMPUTED_READ:
            with workbook_gate.computed_reading(spreadsheet_id, write_wait, drain_wait, slot_wait):
                _check_read_gate()
                return original_execute(*args, **kwargs)
        workbook_gate.wait_for_writes(spreadsheet_id, write_wait)
        _check_read_gate()
        return original_execute(*args, **kwargs)

    request.execute = execute  # type: ignore[method-assign]
    return request


def _apply_timeout(http: Any, timeout: float) -> None:
    """Point an AuthorizedHttp's socket timeout at ``timeout`` for the next attempt.

    httplib2 stamps ``Http.timeout`` onto a connection when it creates one and
    keeps connections alive between attempts, so setting the ``Http`` alone would
    not reach a reused connection. Cached connections (which apply it on
    reconnect) and any live socket (which applies it immediately) are updated
    too. Assumption: ``http`` is an AuthorizedHttp wrapping an httplib2.Http;
    anything without those attributes is left as it is rather than failing a
    request over instrumentation.
    """
    inner = getattr(http, 'http', http)
    if not hasattr(inner, 'timeout'):
        return
    inner.timeout = timeout
    for connection in getattr(inner, 'connections', {}).values():
        connection.timeout = timeout
        sock = getattr(connection, 'sock', None)
        if sock is not None:
            sock.settimeout(timeout)


def _deadline_clamped(request: HttpRequest) -> HttpRequest:
    """Re-bound this attempt's socket timeout to what is left of the job budget.

    ``api_retry`` retries by re-executing the same ``HttpRequest`` against the
    same ``httplib2.Http``, so a timeout fixed at construction would govern only
    the first attempt and each later attempt could burn the full socket timeout —
    letting a job overrun its deadline by roughly (attempts - 1) x timeout, the
    unbounded wait the deadline exists to prevent. Running per attempt keeps the
    sum of attempts inside the budget.

    This sits inside the gate wrapper so the clamp sees the budget left *after*
    any wait for concurrent writes, and outside the trace wrapper so it does not
    disturb the measured Google request duration.
    """
    label = api_trace.label_request(request.uri, request.method) or 'api_request'
    spreadsheet_id, kind = workbook_gate.classify(request.uri, request.method)
    # Drive and Apps Script calls share this HTTP stack. Only a Sheets mutation
    # counts as the write the confirmation read is about.
    sheet_write = spreadsheet_id is not None and kind == workbook_gate.KIND_WRITE
    original_execute = request.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Refuse a budget-less attempt, then clamp the timeout and execute."""
        # Mark dispatched only after the budget check, so a refusal before the
        # socket is not reported as a write that left the process.
        deadline.check(label)
        job_progress.note_stage(label)
        if sheet_write:
            job_progress.mark_write_dispatched()
        _apply_timeout(request.http, _clamped_timeout_sec(write=sheet_write))
        try:
            result = original_execute(*args, **kwargs)
        except OSError as exc:
            if sheet_write or job_progress.write_dispatched():
                raise _confirm_unread(label) from exc
            raise
        if sheet_write:
            job_progress.mark_write_accepted()
        return result

    request.execute = execute  # type: ignore[method-assign]
    return request


def _traced(request: HttpRequest) -> HttpRequest:
    """Label and time the actual Google HTTP request for the container log.

    The gate wraps this function, so time waiting for a concurrent write is
    deliberately excluded from Google API latency.
    """
    label = api_trace.label_request(request.uri, request.method)
    spreadsheet_id, kind = workbook_gate.classify(request.uri, request.method)
    original_execute = request.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Execute while recording the API label and elapsed request time."""
        api_trace.set_current(label)
        started = time.monotonic()
        try:
            return original_execute(*args, **kwargs)
        finally:
            elapsed = time.monotonic() - started
            # The retry layer reads this so a gate wait outside this wrapper
            # is not counted as Sheets processing time.
            api_trace.note_attempt_sec(elapsed)
            api_trace.log_request(
                label,
                duration_ms=int(elapsed * 1000),
                spreadsheet_id=spreadsheet_id,
                threshold_sec=api_trace.slow_api_log_sec(),
                kind=kind,
            )

    request.execute = execute  # type: ignore[method-assign]
    return request


def _build_service(api: str, version: str) -> Resource:
    """Build a Sheets/Drive discovery client with per-request HTTP + timeout."""
    credentials = get_credentials()
    return build(
        api,
        version,
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )


def get_credentials_path() -> Path:
    """Get the path to the service account credentials file."""
    # Check environment variable first
    env_path = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE')
    if env_path:
        path = Path(env_path)
        if path.exists():
            return path

    # Check common locations
    common_paths = [
        Path('./credentials/service-account.json'),
        Path('./credentials/service-cred.json'),  # Support existing file
        Path('./service-account.json'),
        Path('./service-cred.json'),
        Path.home() / '.config' / 'spreadsheet-mcp' / 'service-account.json',
    ]

    for path in common_paths:
        if path.exists():
            return path

    raise FileNotFoundError(
        'Service account credentials not found. '
        'Set GOOGLE_SERVICE_ACCOUNT_FILE environment variable or place '
        'service-account.json in ./credentials/ directory.'
    )


def get_credentials() -> service_account.Credentials:
    """Load and return Google service account credentials."""
    credentials_path = get_credentials_path()
    credentials = service_account.Credentials.from_service_account_file(str(credentials_path), scopes=SCOPES)
    return credentials


def _settle_probe(service: Resource) -> Callable[[str], None]:
    """Return a probe that asks one Sheets cell whether the workbook answers.

    A bare ``A1`` range resolves to the workbook's first sheet, so the probe
    needs no metadata call to pick a target. ``FORMULA`` is essential: it
    returns what is stored instead of what a recalculation would produce, which
    is what makes this a liveness check rather than another computed read.
    """

    def probe(spreadsheet_id: str) -> None:
        """Run the one-cell FORMULA read, letting failures reach the gate."""
        service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=_SETTLE_PROBE_RANGE,
            valueRenderOption='FORMULA',
        ).execute()

    return probe


def get_sheets_service() -> Resource:
    """Build the Sheets client and point the workbook gate's settle probe at it."""
    service = _build_service('sheets', 'v4')
    workbook_gate.set_settle_probe(_settle_probe(service))
    return service


def get_drive_service() -> Resource:
    """Build and return the Google Drive API service with a bounded HTTP timeout."""
    return _build_service('drive', 'v3')


def get_script_service() -> Resource:
    """Build and return the Google Apps Script API service with a bounded HTTP timeout."""
    return _build_service('script', 'v1')
