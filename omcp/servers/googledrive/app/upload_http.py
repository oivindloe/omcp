# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""HTTP receive path that streams one prepared upload into Drive."""

import asyncio
import logging
from pathlib import Path
from typing import Any

from googleapiclient.errors import HttpError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .drive_client import get_drive_client
from .upload_ticket import (
    RECEIVE_DEADLINE_SEC,
    begin_receive,
    claim_temp_path,
    finish_receive,
)

logger = logging.getLogger(__name__)

_TOO_LARGE = 'Drive upload exceeds the configured size limit'
_API_FAILURE = 'Google Drive operation failed'


class _BodyTooLarge(Exception):
    """The streamed body exceeded the ticket byte cap."""


def _log_outcome(status: int, size: int | None, code: str) -> None:
    """Record status and byte count without the token, path, command, or body."""
    if size is None:
        logger.info('upload finished: status=%s code=%s', status, code)
        return
    logger.info('upload finished: status=%s bytes=%s code=%s', status, size, code)


def _failure(status: int, code: str, message: str, size: int | None) -> JSONResponse:
    """Build one failure envelope and record its status."""
    _log_outcome(status, size, code)
    return JSONResponse({'success': False, 'code': code, 'message': message}, status_code=status)


def _failure_from_value(exc: ValueError) -> JSONResponse | None:
    """Map a ticket or input ValueError onto its HTTP envelope."""
    code, separator, detail = str(exc).partition(':')
    if separator != ':':
        return None
    message = detail.strip()
    if code == 'upload_unauthorized':
        return _failure(401, code, message, None)
    if code == 'upload_busy':
        return _failure(409, code, message, None)
    if code == 'invalid_input':
        return _failure(400, code, message, None)
    return None


def _declared_length(request: Request) -> int | None:
    """Return Content-Length when present.

    A missing header is allowed. A non-integer value is invalid input.
    """
    raw = request.headers.get('content-length')
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        raise ValueError('invalid_input:Content-Length must be an integer')
    return int(text)


def _timeout_or_api(exc: TimeoutError, size: int) -> JSONResponse:
    """Map a Drive or receive deadline to 408 and any other timeout to api_failure."""
    if str(exc).startswith('upload_timeout:'):
        return _failure(408, 'upload_timeout', 'Drive upload timed out', size)
    return _failure(500, 'api_failure', _API_FAILURE, size)


def _google_failure(exc: HttpError, size: int) -> JSONResponse:
    """Map a Drive HTTP failure to 502 without the upstream body."""
    status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
    if status:
        return _failure(502, f'google_http_{status}', f'Google API request failed (HTTP {status})', size)
    return _failure(502, 'google_http', 'Google API request failed', size)


def _delete_temp(path: Path) -> None:
    """Remove a receive temp file without recording its location."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.info('upload temp cleanup skipped')


async def _write_body(request: Request, path: Path, max_bytes: int) -> int:
    """Stream the request body onto ``path`` until it ends, the cap, or the deadline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    try:
        async with asyncio.timeout(RECEIVE_DEADLINE_SEC):
            with path.open('wb') as handle:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise _BodyTooLarge()
                    handle.write(chunk)
    except TimeoutError as exc:
        raise TimeoutError('upload_timeout:Drive upload timed out') from exc
    return size


def _store_file(path: Path, name: str, mime_type: str, folder_id: str, size: int) -> dict[str, Any]:
    """Run the single Drive upload on a worker thread."""
    return get_drive_client().upload_file(path, name, mime_type, folder_id, size)


async def _store_response(path: Path, ticket: dict[str, Any], size: int) -> JSONResponse:
    """Upload the temp file once and return the success envelope."""
    result = await asyncio.to_thread(
        _store_file,
        path,
        str(ticket['name']),
        str(ticket['mime_type']),
        str(ticket['folder_id']),
        size,
    )
    _log_outcome(200, size, 'ok')
    return JSONResponse({'success': True, **result}, status_code=200)


def _length_rejection(request: Request, max_bytes: int) -> JSONResponse | None:
    """Reject an oversize or non-integer Content-Length before any temp file exists."""
    declared = _declared_length(request)
    if declared is not None and declared > max_bytes:
        return _failure(413, 'upload_too_large', _TOO_LARGE, 0)
    return None


async def handle_upload(request: Request) -> Response:
    """Receive one prepared body and store it with a single Drive upload.

    The temp file is removed and the in-flight slot released on every exit after
    the token is accepted. Busy and unknown tokens are not consumed.
    """
    try:
        ticket = begin_receive(request.headers.get('authorization'))
    except ValueError as exc:
        mapped = _failure_from_value(exc)
        if mapped is not None:
            return mapped
        return _failure(500, 'api_failure', _API_FAILURE, None)

    temp_path: Path | None = None
    size = 0
    response: Response | None = None
    try:
        try:
            response = _length_rejection(request, int(ticket['max_bytes']))
        except ValueError as exc:
            response = _failure_from_value(exc)
            if response is None:
                response = _failure(500, 'api_failure', _API_FAILURE, None)
        if response is None:
            temp_path = claim_temp_path(str(ticket['token']))
            try:
                size = await _write_body(request, temp_path, int(ticket['max_bytes']))
            except _BodyTooLarge:
                response = _failure(413, 'upload_too_large', _TOO_LARGE, size)
            except TimeoutError as exc:
                response = _timeout_or_api(exc, size)
            else:
                try:
                    response = await _store_response(temp_path, ticket, size)
                except HttpError as exc:
                    response = _google_failure(exc, size)
                except TimeoutError as exc:
                    response = _timeout_or_api(exc, size)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        response = _failure(500, 'api_failure', _API_FAILURE, size)
    finally:
        if temp_path is not None:
            _delete_temp(temp_path)
        finish_receive(str(ticket['token']))
    if response is None:
        return _failure(500, 'api_failure', _API_FAILURE, size)
    return response
