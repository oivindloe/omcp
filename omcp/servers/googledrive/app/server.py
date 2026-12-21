# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP tools for folder-safe Google Drive file lifecycle operations."""

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from async_jobs import JobFailure, run_job, wait_job  # pylint: disable=import-error
from call_log import CallStatus, log_tool_call  # pylint: disable=import-error
from drive_media import download_json  # pylint: disable=import-error
from fastmcp import FastMCP
from googleapiclient.errors import HttpError
from http_run import run_http  # pylint: disable=import-error
from starlette.requests import Request
from starlette.responses import Response
from tool_guard import (  # pylint: disable=import-error
    TRANSIENT_EXCEPTIONS,
    ToolFailure,
    run_tool,
)

from .auth import AuthConfigurationError, public_auth_message
from .csvquery_cache import CsvQueryCacheError
from .csvquery_client import get_csvquery_client
from .csvquery_sql import (
    DEFAULT_RESULT_LIMIT,
    CsvQueryBuildError,
    CsvQueryError,
    CsvQueryResultTooLargeError,
    CsvQueryTimeoutError,
    CsvQueryTypeError,
    CsvQueryValidationError,
    agent_type_message,
    type_mismatch_hint,
)
from .drive_client import download_max_bytes, get_drive_client, validate_file_id
from .upload_http import handle_upload
from .upload_ticket import (
    MAX_PENDING_TICKETS,
    describe_upload,
    discard_untracked_temps,
    mint_ticket,
    pending_count,
    public_port,
    upload_max_bytes,
)

logger = logging.getLogger(__name__)

SYNC_DOWNLOAD_MAX_BYTES = 1024 * 1024
CSVQUERY_RESULT_MAX_BYTES = 1024 * 1024
# The per-job ceiling is the configured raw cap after base64 expansion plus a
# bounded 1 MiB JSON/metadata allowance. The shared 256 MiB aggregate registry
# cap remains authoritative and can still produce job_result_too_large.
ASYNC_RESULT_ENVELOPE_MAX_BYTES = 1024 * 1024


def _async_result_max_bytes() -> int:
    """Return the retained-result ceiling for one configured download envelope."""
    raw_cap = download_max_bytes()
    return 4 * ((raw_cap + 2) // 3) + ASYNC_RESULT_ENVELOPE_MAX_BYTES


def _failure_json(code: str, message: str) -> str:
    """Serialize one stable failure envelope without upstream details."""
    return json.dumps({'success': False, 'code': code, 'message': message})


def _type_mismatch_json(exc: CsvQueryTypeError) -> str:
    """Return a type-mismatch envelope with snapshot columns and a repair hint.

    Columns are present only when the query runner recorded them. The hint is
    present only for the currency and date patterns agents keep retrying.
    """
    payload: dict[str, Any] = {
        'success': False,
        'code': 'query_type_mismatch',
        'message': agent_type_message(exc),
    }
    if exc.columns:
        payload['columns'] = [{'name': column.name, 'type': column.type} for column in exc.columns]
    hint = type_mismatch_hint(str(exc))
    if hint:
        payload['hint'] = hint
    return json.dumps(payload)


def _safe_failure(exc: BaseException) -> str:
    """Map input, authentication, and Google failures to bounded messages."""
    if isinstance(exc, AuthConfigurationError):
        return _failure_json('auth_configuration', public_auth_message(exc))
    if isinstance(exc, CsvQueryTypeError):
        return _type_mismatch_json(exc)
    if isinstance(exc, CsvQueryValidationError):
        return _failure_json('invalid_input', 'SQL or query limits are invalid')
    if isinstance(exc, CsvQueryTimeoutError):
        return _failure_json('query_timeout', 'CSV query exceeded its time limit')
    if isinstance(exc, CsvQueryResultTooLargeError):
        return _failure_json('result_too_large', 'CSV query result exceeds the inline size limit')
    if isinstance(exc, CsvQueryBuildError):
        return _failure_json('snapshot_build_failed', 'CSV snapshot could not be built')
    if isinstance(exc, CsvQueryCacheError):
        return _failure_json('snapshot_cache_failed', 'CSV snapshot cache could not be updated')
    if isinstance(exc, CsvQueryError):
        return _failure_json('query_failed', 'CSV query could not be completed')
    if isinstance(exc, ValueError):
        message = str(exc)
        if message.startswith('upload_not_configured:'):
            return _failure_json('upload_not_configured', 'Drive upload is not configured')
        if message.startswith('upload_busy:'):
            return _failure_json('upload_busy', 'Too many uploads are waiting')
        if message.startswith('upload_unauthorized:'):
            return _failure_json('upload_unauthorized', 'Upload token is not valid')
        if message.startswith('invalid_input:'):
            return _failure_json('invalid_input', message.split(':', 1)[1].strip())
        if message.startswith('download_too_large:'):
            detail = message.split(':', 1)[1].strip()
            if detail.startswith('Sheet '):
                return _failure_json('download_too_large', detail)
            return _failure_json('download_too_large', 'Drive download exceeds the configured hard size limit')
        if message.startswith('export_too_large:'):
            return _failure_json('export_too_large', 'Drive export exceeds the configured hard size limit')
    if isinstance(exc, HttpError):
        status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
        code = f'google_http_{status}' if status else 'google_http'
        message = f'Google API request failed (HTTP {status})' if status else 'Google API request failed'
        return _failure_json(code, message)
    return _failure_json('api_failure', 'Google Drive operation failed')


def _log_failure(tool: str, exc: BaseException) -> None:
    """Record why a sanitized envelope was returned, for operators only.

    The envelope deliberately hides paths, SQL, and Google bodies, and the
    shared guard only ever sees that sanitized payload, so without this the
    cause of a failure is lost everywhere. Caller mistakes are routine and log
    as a caution; everything else is a fault worth finding in the logs. An
    ``HttpError`` is reduced to its status because its string carries the whole
    Google response body.
    """
    if isinstance(exc, HttpError):
        status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
        logger.error('%s failed: HTTP %s', tool, status or 'unknown', extra={'dontFailTest': True})
        return
    if isinstance(exc, AuthConfigurationError):
        logger.error(
            '%s failed: %s: %s',
            tool,
            type(exc).__name__,
            public_auth_message(exc),
            extra={'dontFailTest': True},
        )
        return
    rejected_input = isinstance(exc, (CsvQueryValidationError, CsvQueryTypeError)) or (
        isinstance(exc, ValueError)
        and str(exc).startswith(
            (
                'invalid_input:',
                'download_too_large:',
                'export_too_large:',
                'upload_not_configured:',
                'upload_busy:',
            )
        )
    )
    level = logging.WARNING if rejected_input else logging.ERROR
    logger.log(level, '%s failed: %s: %s', tool, type(exc).__name__, exc, extra={'dontFailTest': True})


def _call(fn: Callable[[], dict[str, Any]], *, tool: str, max_result_bytes: int | None = None) -> str:
    """Run one non-retried mutation and preserve shared failed-call logging."""

    def guarded() -> str:
        """Serialize success or raise an operator-visible sanitized failure."""
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log_failure(tool, exc)
            raise ToolFailure(_safe_failure(exc)) from exc
        payload = json.dumps({'success': True, **result})
        if max_result_bytes is not None and len(payload.encode('utf-8')) > max_result_bytes:
            raise ToolFailure(_safe_failure(CsvQueryResultTooLargeError('encoded result is too large')))
        return payload

    try:
        return cast(str, run_tool(guarded, tool=tool, retries=0))
    except ToolFailure as exc:
        return cast(str, exc.payload)


def _download_call(
    fn: Callable[[], str],
    *,
    force_async: bool = False,
    defer_result: Callable[[str], bool] | None = None,
) -> str:
    """Run a retry-safe download through the shared asynchronous registry."""
    release = threading.Event()

    def wrapped() -> str:
        """Preserve retryable transport failures until guard retries finish."""
        try:
            return fn()
        except TRANSIENT_EXCEPTIONS:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log_failure('download_file', exc)
            raise ToolFailure(_safe_failure(exc)) from exc

    def guarded() -> str:
        """Convert sanitized guard failures into retained async job failures."""
        if force_async:
            release.wait()
        try:
            result = run_tool(wrapped, tool='download_file', retries=2)
        except ToolFailure as exc:
            raise JobFailure(exc.payload) from exc
        if isinstance(result, dict) and 'error' in result:
            raise JobFailure(_failure_json('api_failure', 'Google Drive operation failed'))
        return cast(str, result)

    try:
        outcome = run_job(
            guarded,
            soft_timeout_sec=0.0 if force_async else None,
            tool_name='download_file',
            defer_result=defer_result,
            max_result_bytes=_async_result_max_bytes(),
        )
    finally:
        release.set()
    return json.dumps(outcome) if isinstance(outcome, dict) else cast(str, outcome)


def _csvquery_call(
    fn: Callable[[], dict[str, Any]],
    *,
    force_async: bool = False,
    tool: str = 'csvquery',
) -> str:
    """Run a query inline when fast, otherwise retain it for polling."""
    release = threading.Event()

    def guarded() -> str:
        """Preserve the query's stable payload through the async registry."""
        if force_async:
            release.wait()
        result = _call(fn, tool=tool, max_result_bytes=CSVQUERY_RESULT_MAX_BYTES)
        document = json.loads(result)
        if not document.get('success'):
            raise JobFailure(result)
        return result

    try:
        outcome = run_job(
            guarded,
            soft_timeout_sec=0.0 if force_async else None,
            tool_name=tool,
            max_result_bytes=CSVQUERY_RESULT_MAX_BYTES,
        )
    finally:
        release.set()
    return json.dumps(outcome) if isinstance(outcome, dict) else cast(str, outcome)


mcp = FastMCP(
    'Google Drive',
    instructions=(
        'Create, copy, move, rename, trash, lock, unlock, download, and read file lock state for '
        'native Google files. create_file, copy_file, move_file, rename_file, and trash_file '
        'require an explicit destination_folder_id; lock_file, unlock_file, and '
        'get_file_lock do not. rename_file changes only the name of any item that already '
        'lives in that folder, including folders and uploaded files. All mutations and '
        'lock/unlock writes are single-attempt. trash_file refuses folders and files that do not '
        'currently live in that destination. download_file returns stored binary '
        'media directly or exports native Google files in an allowlisted format. '
        'Large or explicitly async downloads return job_pending; poll get_async_result. '
        'csvquery runs one read-only query against table csv for an uploaded CSV/TSV '
        'or one explicitly selected native spreadsheet tab. csvquery_schema returns '
        'column types for the same snapshot; csvquery_guide has cast and date recipes. '
        'A DATE month key is strftime(column, \'%Y-%m\'), not SUBSTRING. Uniform '
        'currency text is DECIMAL; other currency text needs TRY_CAST before SUM. '
        'Type failures return query_type_mismatch. Long or explicitly async queries '
        'return job_pending; poll get_async_result instead of reissuing csvquery. '
        'To upload a sandbox file, call prepare_upload with the sandbox path and destination_folder_id, '
        'then run the returned command unchanged. Do not read, base64, or paste the file. '
        'create_file still creates an empty native Google file.'
    ),
)

_GUIDE_PATH = Path(__file__).with_name('csvquery_guide.md')


def load_csvquery_guide() -> str:
    """Return the static csvquery guide shipped beside this module."""
    return _GUIDE_PATH.read_text(encoding='utf-8')


@mcp.tool()
def create_file(name: str, file_type: str, destination_folder_id: str) -> str:
    """Create one native Google file in a required Drive folder."""
    return _call(
        lambda: get_drive_client().create_file(name, file_type, destination_folder_id),
        tool='create_file',
    )


@mcp.tool()
def copy_file(file_id: str, destination_folder_id: str, name: str = '') -> str:
    """Copy one native Google document into a required Drive folder."""
    return _call(
        lambda: get_drive_client().copy_file(file_id, destination_folder_id, name),
        tool='copy_file',
    )


@mcp.tool()
def move_file(file_id: str, destination_folder_id: str) -> str:
    """Replace a Drive file's parents with one required destination folder."""
    return _call(
        lambda: get_drive_client().move_file(file_id, destination_folder_id),
        tool='move_file',
    )


@mcp.tool()
def rename_file(file_id: str, name: str, destination_folder_id: str) -> str:
    """Rename a Drive item that currently lives in destination_folder_id.

    Folders and uploaded files are allowed. The write is single-attempt and
    does not change parents.
    """
    return _call(
        lambda: get_drive_client().rename_file(file_id, name, destination_folder_id),
        tool='rename_file',
    )


@mcp.tool()
def trash_file(file_id: str, destination_folder_id: str) -> str:
    """Move a non-folder file currently in destination_folder_id to Drive trash.

    Shared Drive Contributors can trash but not delete. The destination check
    keeps a cleanup call from reaching a file that lives somewhere else.
    """
    return _call(
        lambda: get_drive_client().trash_file(file_id, destination_folder_id),
        tool='trash_file',
    )


@mcp.tool()
def lock_file(file_id: str, reason: str = '', owner_restricted: bool = False) -> str:
    """Lock a Drive file so content, comments, and title cannot change."""
    return _call(
        lambda: get_drive_client().lock_file(file_id, reason, owner_restricted),
        tool='lock_file',
    )


@mcp.tool()
def unlock_file(file_id: str) -> str:
    """Remove a Drive content restriction so editors can change the file again."""
    return _call(
        lambda: get_drive_client().unlock_file(file_id),
        tool='unlock_file',
    )


@mcp.tool()
def get_file_lock(file_id: str) -> str:
    """Return whether a Drive file is content-restricted."""
    return _call(
        lambda: get_drive_client().get_file_lock(file_id),
        tool='get_file_lock',
    )


@mcp.tool()
def list_folder(folder_id: str, page_token: str | None = None) -> str:
    """List one page of files and subfolders inside a Drive folder."""
    return _call(
        lambda: get_drive_client().list_folder(folder_id, page_token or ''),
        tool='list_folder',
    )


@mcp.tool()
def search_files(
    name: str | None = None,
    full_text: str | None = None,
    page_token: str | None = None,
) -> str:
    """Search Drive by file name and/or full-text content on one result page."""
    return _call(
        lambda: get_drive_client().search_files(name or '', full_text or '', page_token or ''),
        tool='search_files',
    )


@mcp.tool()
def get_metadata(file_id: str) -> str:
    """Return id, name, mime type, parents, and web view link for one Drive item."""
    return _call(
        lambda: get_drive_client().get_metadata(file_id),
        tool='get_metadata',
    )


@mcp.tool()
def csvquery(
    file_id: str,
    sql: str,
    sheet: str | int | None = None,
    limit: int = DEFAULT_RESULT_LIMIT,
    async_mode: bool = False,
) -> str:
    """Run one read-only DuckDB statement against table csv.

    Types are inferred per snapshot and are not all strings. A DATE month key
    is strftime(column, '%Y-%m'), not SUBSTRING. Uniform currency text is
    stored as DECIMAL; other currency text must be normalized and TRY_CAST
    before SUM or a numeric comparison. A type failure returns
    query_type_mismatch with column types and a hint; csvquery_schema and
    csvquery_guide have the same recipes. Poll get_async_result after
    job_pending.
    """
    return _csvquery_call(
        lambda: get_csvquery_client().query(file_id, sql, sheet, limit),
        force_async=async_mode,
    )


@mcp.tool()
def csvquery_schema(
    file_id: str,
    sheet: str | int | None = None,
    async_mode: bool = False,
) -> str:
    """Return snapshot column names and DuckDB types for one CSV, TSV, or spreadsheet tab.

    Uses the same cache and sheet rules as csvquery. Poll get_async_result
    after job_pending.
    """
    return _csvquery_call(
        lambda: get_csvquery_client().schema(file_id, sheet),
        force_async=async_mode,
        tool='csvquery_schema',
    )


@mcp.tool()
def csvquery_guide() -> str:
    """Return cast and date recipes for csvquery. Call this after a type mismatch."""
    try:
        guide = load_csvquery_guide()
    except OSError:
        # The exception text is a filesystem path. Callers get a stable envelope.
        return _failure_json('api_failure', 'CSV query guide is unavailable')
    return json.dumps({'success': True, 'guide': guide})


@mcp.tool()
def download_file(file_id: str, mime_type: str = '', async_mode: bool = False) -> str:
    """Download stored media or an allowlisted native export as base64 JSON."""

    def body() -> str:
        """Fetch bounded bytes and serialize the common Drive download shape."""
        result = get_drive_client().download_file(file_id, mime_type)
        content = result.get('content')
        kind = result.get('kind')
        if not isinstance(content, bytes) or kind not in {'media', 'export'}:
            raise RuntimeError('malformed Google Drive download response')
        return cast(
            str,
            download_json(
                file_id=str(result.get('file_id') or ''),
                filename=str(result.get('filename') or ''),
                mime_type=str(result.get('mime_type') or ''),
                content=content,
                kind=cast(Any, kind),
            ),
        )

    if async_mode:
        return _download_call(body, force_async=True)
    return _download_call(
        body,
        defer_result=lambda result: len(result.encode('utf-8')) > SYNC_DOWNLOAD_MAX_BYTES,
    )


@mcp.tool()
def get_async_result(job_id: str) -> str:
    """Wait for a prior Drive download/query and return its result or poll envelope."""
    started = time.monotonic()

    def body() -> tuple[str, CallStatus]:
        """Map one registry snapshot to original bytes and call-log status."""
        info = wait_job(job_id)
        if info.get('status') == 'done':
            result = info['result']
            return (result if isinstance(result, str) else json.dumps(result)), 'ok'
        if info.get('code') == 'job_pending':
            return json.dumps(info), 'wait'
        if info.get('code') == 'job_failed' and 'result' in info:
            result = info['result']
            return (result if isinstance(result, str) else json.dumps(result)), 'fail'
        return json.dumps(info), 'fail'

    outcome = run_tool(body)
    if isinstance(outcome, dict) and 'error' in outcome:
        payload, status = _failure_json('api_failure', 'Async result polling failed'), 'fail'
    else:
        payload, status = outcome
    log_tool_call(
        tool='get_async_result',
        status=status,
        duration_ms=int((time.monotonic() - started) * 1000),
        summary=f'job={job_id[:8]}',
    )
    return payload


@mcp.tool()
def prepare_upload(path: str, destination_folder_id: str, name: str = '', mime_type: str = '') -> str:
    """Return a one-time curl command that uploads a sandbox file outside the agent.

    The sandbox path is not opened. The caller runs the returned command unchanged.
    """

    def body() -> dict[str, Any]:
        """Validate configuration and the destination folder, then mint one ticket."""
        public_port()
        upload_max_bytes()
        describe_upload(path, name, mime_type)
        # A full queue must not spend a Drive folder read.
        if pending_count() >= MAX_PENDING_TICKETS:
            raise ValueError('upload_busy:Too many uploads are waiting')
        folder_id = validate_file_id(destination_folder_id, label='destination_folder_id')
        get_drive_client()._require_destination_folder(folder_id)  # pylint: disable=protected-access
        ticket = mint_ticket(path, folder_id, name, mime_type)
        return {
            'upload_url': ticket['upload_url'],
            'token': ticket['token'],
            'expires_in_sec': ticket['expires_in_sec'],
            'max_bytes': ticket['max_bytes'],
            'command': ticket['command'],
        }

    return _call(body, tool='prepare_upload')


@mcp.custom_route('/upload', methods=['PUT'])
async def put_upload(request: Request) -> Response:
    """Receive one prepared upload without reading a sandbox path."""
    return await handle_upload(request)


def run_server() -> None:
    """Serve Drive tools through the shared stateless HTTP runner.

    Startup removes upload bodies left in the temp directory by a killed process.
    The in-memory ticket map does not survive that restart.
    """
    discard_untracked_temps()
    run_http(mcp, host='0.0.0.0', port=9191)  # nosec B104


if __name__ == '__main__':
    run_server()
