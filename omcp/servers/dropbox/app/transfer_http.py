# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""HTTP routes that stream one prepared upload or download through Dropbox."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from io import BufferedReader
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .auth import AuthConfigurationError
from .client import _CONTENT_TRANSFER_DEADLINE_SEC, DropboxClient
from .failures import (
    API_FAILURE,
    DOWNLOAD_TOO_LARGE,
    INVALID_INPUT_PATH,
    TRANSFER_TIMEOUT,
    UPLOAD_TOO_LARGE,
    DropboxFailure,
)
from .transfer_ticket import (
    RECEIVE_BODY_DEADLINE_SEC,
    UPLOAD_TEMP_DIR,
    begin_receive_authorization,
    claim_upload_temp,
    finish_receive,
)

logger = logging.getLogger(__name__)


class _BodyTooLarge(Exception):
    """The streamed request body exceeded the ticket byte cap."""


def get_client() -> DropboxClient:
    """Build the process Dropbox client. Tests patch this import surface."""
    from .server import get_client as build_client  # pylint: disable=cyclic-import

    return build_client()


def _http_status(code: str) -> int:
    """Map one failure code to the route status from the design table."""
    if code.startswith('dropbox_http_'):
        return 502
    mapping = {
        'transfer_unauthorized': 401,
        'transfer_busy': 409,
        'invalid_input': 400,
        'not_found': 404,
        'upload_too_large': 413,
        'download_too_large': 413,
        'transfer_timeout': 408,
        'auth_configuration': 500,
        'api_failure': 500,
    }
    return mapping.get(code, 500)


def _log_upload(status: int, size: int | None, code: str) -> None:
    """Record upload outcome without the token, path, command, or body."""
    if size is None:
        logger.info('upload finished: status=%s code=%s', status, code)
        return
    logger.info('upload finished: status=%s bytes=%s code=%s', status, size, code)


def _log_download(status: int, size: int | None, code: str) -> None:
    """Record download outcome without the token, path, command, or body."""
    if size is None:
        logger.info('download finished: status=%s code=%s', status, code)
        return
    logger.info('download finished: status=%s bytes=%s code=%s', status, size, code)


def _failure_response(
    *,
    status: int,
    code: str,
    message: str,
    route: str,
    size: int | None,
) -> JSONResponse:
    """Return one JSON failure envelope and record the route line."""
    if route == 'upload':
        _log_upload(status, size, code)
    else:
        _log_download(status, size, code)
    return JSONResponse({'success': False, 'code': code, 'message': message}, status_code=status)


def _map_failure(exc: DropboxFailure, *, route: str, size: int | None) -> JSONResponse:
    """Translate a DropboxFailure to the HTTP envelope."""
    status = _http_status(exc.code)
    return _failure_response(status=status, code=exc.code, message=exc.message, route=route, size=size)


def _map_auth_failure(exc: AuthConfigurationError, *, route: str, size: int | None) -> JSONResponse:
    """Map auth configuration failures to HTTP 500."""
    return _failure_response(
        status=500,
        code='auth_configuration',
        message=str(exc),
        route=route,
        size=size,
    )


def _declared_length(request: Request) -> int | None:
    """Return Content-Length when it is a non-negative integer."""
    raw = request.headers.get('content-length')
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    return int(text)


def _delete_temp(path: Path) -> None:
    """Remove a temp file without logging its path."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


async def _write_body(request: Request, path: Path, max_bytes: int) -> int:
    """Stream the request body to ``path`` until EOF, cap, or the receive deadline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    try:
        async with asyncio.timeout(RECEIVE_BODY_DEADLINE_SEC):
            with path.open('wb') as handle:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise _BodyTooLarge()
                    handle.write(chunk)
    except TimeoutError as exc:
        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc
    return size


def _upload_to_dropbox(temp_path: Path, dropbox_path: str) -> dict[str, object]:
    """Call files/upload once in add mode."""
    return get_client().upload_file(dropbox_path, temp_path)


def _length_rejection(request: Request, max_bytes: int, *, route: str) -> JSONResponse | None:
    """Reject an oversize Content-Length before allocating a temp file."""
    try:
        declared = _declared_length(request)
    except DropboxFailure as exc:
        return _map_failure(exc, route=route, size=None)
    if declared is not None and declared > max_bytes:
        return _failure_response(
            status=413,
            code='upload_too_large',
            message=UPLOAD_TOO_LARGE,
            route=route,
            size=0,
        )
    return None


async def upload(request: Request) -> Response:
    """Stream one PUT body to a temp file, then files/upload in add mode."""
    token: str | None = None
    temp_path: Path | None = None
    size = 0
    response: Response | None = None
    try:
        try:
            ticket, token = begin_receive_authorization(request.headers.get('authorization'), kind='upload')
        except DropboxFailure as exc:
            return _map_failure(exc, route='upload', size=None)

        try:
            response = _length_rejection(request, ticket.max_bytes, route='upload')
            if response is None:
                temp_path = claim_upload_temp(token)
                try:
                    size = await _write_body(request, temp_path, ticket.max_bytes)
                except _BodyTooLarge:
                    response = _failure_response(
                        status=413,
                        code='upload_too_large',
                        message=UPLOAD_TOO_LARGE,
                        route='upload',
                        size=size,
                    )
                except DropboxFailure as exc:
                    response = _map_failure(exc, route='upload', size=size)
                else:
                    try:
                        result = await asyncio.to_thread(_upload_to_dropbox, temp_path, ticket.dropbox_path)
                    except DropboxFailure as exc:
                        response = _map_failure(exc, route='upload', size=size)
                    except AuthConfigurationError as exc:
                        response = _map_auth_failure(exc, route='upload', size=size)
                    else:
                        _log_upload(200, size, 'ok')
                        response = JSONResponse({'success': True, **result}, status_code=200)
        except DropboxFailure as exc:
            response = _map_failure(exc, route='upload', size=size)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        response = _failure_response(
            status=500,
            code='api_failure',
            message=API_FAILURE,
            route='upload',
            size=size,
        )
    finally:
        if temp_path is not None:
            _delete_temp(temp_path)
        if token is not None:
            finish_receive(token)
    if response is None:
        return _failure_response(
            status=500,
            code='api_failure',
            message=API_FAILURE,
            route='upload',
            size=size,
        )
    return response


async def _download_chunks(
    dropbox_path: str,
    max_bytes: int,
) -> tuple[dict[str, object], Iterator[bytes]]:
    """Start one Dropbox download iterator under the content transfer deadline."""
    try:
        async with asyncio.timeout(_CONTENT_TRANSFER_DEADLINE_SEC):
            return await asyncio.to_thread(get_client().iter_download, dropbox_path, max_bytes)
    except TimeoutError as exc:
        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc


def _spool_chunks(chunks: Iterator[bytes], max_bytes: int, path: Path) -> int:
    """Write download chunks to a temp file and enforce the download cap."""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with path.open('wb') as handle:
        for chunk in chunks:
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                raise DropboxFailure('download_too_large', DOWNLOAD_TOO_LARGE)
            handle.write(chunk)
    return size


async def _spool_chunks_deadline(chunks: Iterator[bytes], max_bytes: int, path: Path) -> int:
    """Spool chunks within the Dropbox content transfer deadline."""
    try:
        async with asyncio.timeout(_CONTENT_TRANSFER_DEADLINE_SEC):
            return await asyncio.to_thread(_spool_chunks, chunks, max_bytes, path)
    except TimeoutError as exc:
        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc


async def _stream_chunk_body(chunks: Iterator[bytes], max_bytes: int, token: str) -> AsyncIterator[bytes]:
    """Yield Dropbox chunks over ASGI while enforcing the cap under a deadline."""
    iterator = iter(chunks)
    total = 0

    def _next_chunk() -> bytes | None:
        nonlocal total
        try:
            chunk = next(iterator)
        except StopIteration:
            return None
        if not chunk:
            return _next_chunk()
        total += len(chunk)
        if total > max_bytes:
            raise DropboxFailure('download_too_large', DOWNLOAD_TOO_LARGE)
        return chunk

    try:
        async with asyncio.timeout(_CONTENT_TRANSFER_DEADLINE_SEC):
            while True:
                piece = await asyncio.to_thread(_next_chunk)
                if piece is None:
                    break
                yield piece
    except TimeoutError as exc:
        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc
    finally:
        finish_receive(token)


async def _stream_spool_file(path: Path, token: str) -> AsyncIterator[bytes]:
    """Stream a spooled download file and remove it when the iterator completes."""
    try:
        async with asyncio.timeout(_CONTENT_TRANSFER_DEADLINE_SEC):

            def _read_chunk(handle: BufferedReader) -> bytes:
                """Read one block from an open file handle."""
                return handle.read(65536)

            with path.open('rb') as handle:
                while True:
                    chunk = await asyncio.to_thread(_read_chunk, handle)
                    if not chunk:
                        break
                    yield chunk
    except TimeoutError as exc:
        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc
    finally:
        _delete_temp(path)
        finish_receive(token)


async def download(request: Request) -> Response:
    """Stream one Dropbox file to the client after the size cap is known."""
    token: str | None = None
    size: int | None = None
    spool_path: Path | None = None
    stream_holds_slot = False
    try:
        try:
            ticket, token = begin_receive_authorization(request.headers.get('authorization'), kind='download')
        except DropboxFailure as exc:
            return _map_failure(exc, route='download', size=None)

        try:
            metadata, chunks = await _download_chunks(ticket.dropbox_path, ticket.max_bytes)
        except DropboxFailure as exc:
            return _map_failure(exc, route='download', size=None)
        except AuthConfigurationError as exc:
            return _map_auth_failure(exc, route='download', size=None)

        try:
            known_size = metadata.get('size')
            if isinstance(known_size, int):
                if known_size > ticket.max_bytes:
                    return _map_failure(
                        DropboxFailure('download_too_large', DOWNLOAD_TOO_LARGE),
                        route='download',
                        size=known_size,
                    )
                _log_download(200, known_size, 'ok')
                stream_holds_slot = True
                return StreamingResponse(
                    _stream_chunk_body(chunks, ticket.max_bytes, token),
                    status_code=200,
                    media_type='application/octet-stream',
                )
            spool_path = UPLOAD_TEMP_DIR / f'dl-{token}'
            try:
                spooled = await _spool_chunks_deadline(chunks, ticket.max_bytes, spool_path)
            except DropboxFailure:
                _delete_temp(spool_path)
                raise
            _log_download(200, spooled, 'ok')
            handed_off = spool_path
            spool_path = None
            stream_holds_slot = True
            return StreamingResponse(
                _stream_spool_file(handed_off, token),
                status_code=200,
                media_type='application/octet-stream',
            )
        except DropboxFailure as exc:
            if spool_path is not None:
                _delete_temp(spool_path)
            return _map_failure(exc, route='download', size=size)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return _failure_response(
            status=500,
            code='api_failure',
            message=API_FAILURE,
            route='download',
            size=size,
        )
    finally:
        if token is not None and not stream_holds_slot:
            finish_receive(token)
