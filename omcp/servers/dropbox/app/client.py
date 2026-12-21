# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Dropbox file API client with path rules and read retries."""

import json
import random
import time
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .auth import AuthConfigurationError
from .config import RuntimeConfig
from .failures import (
    API_FAILURE,
    AUTH_CONFIGURATION,
    AUTH_CONFIGURATION_SCOPE,
    DOWNLOAD_TOO_LARGE,
    INVALID_INPUT_CURSOR,
    INVALID_INPUT_DESTINATION_EXISTS,
    INVALID_INPUT_FOLDER_DELETE,
    INVALID_INPUT_PATH,
    NOT_FOUND,
    TRANSFER_TIMEOUT,
    DropboxFailure,
    dropbox_http_message,
)

ClientTransport = Callable[[str, str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]


class _ReadableBody(Protocol):
    """Minimal response body with capped incremental reads."""

    def read(self, size: int = ...) -> bytes:
        """Read up to size bytes from the body."""

    def close(self) -> None:
        """Release the underlying connection."""


DownloadOpener = Callable[[Request, float], tuple[int, dict[str, str], _ReadableBody | None]]

_RPC_BASE = 'https://api.dropboxapi.com/2/'
_CONTENT_BASE = 'https://content.dropboxapi.com/2/'
_CONTENT_TRANSFER_DEADLINE_SEC = 900.0
_MIN_PATH_LEN = 2
_MAX_PATH_LEN = 4096
_MAX_CURSOR_LEN = 4096


class DropboxAuthProtocol:
    """Minimal auth surface used by the Dropbox client."""

    def access_token(self) -> str:
        """Return a bearer token for Dropbox API calls."""
        raise NotImplementedError

    def force_refresh(self) -> None:
        """Refresh the bearer token after one HTTP 401."""
        raise NotImplementedError


def validate_dropbox_path(path: str, *, allow_root: bool) -> str:
    """Return the API path. Root is '' when allow_root. Otherwise raise DropboxFailure."""
    if allow_root and path in ('', '/'):
        return ''
    if not isinstance(path, str):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if len(path) < _MIN_PATH_LEN or len(path) > _MAX_PATH_LEN:
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if not path.startswith('/'):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if path.endswith('/'):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if '\\' in path:
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    segments = path.split('/')
    if any(not segment or segment in {'.', '..'} for segment in segments[1:]):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    return path


def _validate_cursor(cursor: str) -> str:
    """Return a continue cursor or raise when it contains control characters."""
    if not isinstance(cursor, str) or not cursor:
        raise DropboxFailure('invalid_input', INVALID_INPUT_CURSOR)
    if len(cursor) > _MAX_CURSOR_LEN:
        raise DropboxFailure('invalid_input', INVALID_INPUT_CURSOR)
    if any(ord(character) < 32 or ord(character) == 127 for character in cursor):
        raise DropboxFailure('invalid_input', INVALID_INPUT_CURSOR)
    return cursor


def backoff_delay(failure_index: int, remaining_sec: float) -> float:
    """Sleep before another read try, never past the remaining cumulative budget."""
    if remaining_sec <= 0:
        return 0.0
    base = min(remaining_sec, 2 ** (failure_index - 1))
    jitter = random.uniform(0.8, 1.2)  # nosec B311 - Dropbox read retry backoff.
    return float(base * jitter)


class DropboxClient:
    """Call Dropbox for one account. Assumes auth and transport are injected."""

    def __init__(
        self,
        auth: DropboxAuthProtocol,
        transport: ClientTransport | None,
        runtime: RuntimeConfig,
        *,
        open_download: DownloadOpener | None = None,
    ) -> None:
        """Store auth, optional transport override, and retry or timeout limits."""
        self._auth = auth
        self._transport = transport or _urllib_transport
        self._runtime = runtime
        self._open_download = open_download or _urllib_open_download

    def list_folder(self, path: str, cursor: str = '') -> dict[str, Any]:
        """List one folder page or continue from a cursor."""
        if cursor:
            _validate_cursor(cursor)
            continue_payload: dict[str, Any] = {'cursor': cursor}
            body = self._rpc_json('files/list_folder/continue', continue_payload, allow_read_retry=True)
            return _project_list(body)
        api_path = validate_dropbox_path(path, allow_root=True)
        payload: dict[str, Any] = {
            'path': api_path,
            'limit': 100,
            'recursive': False,
            'include_mounted_folders': True,
        }
        body = self._rpc_json('files/list_folder', payload, allow_read_retry=True)
        return _project_list(body)

    def get_metadata(self, path: str) -> dict[str, Any]:
        """Return metadata for one Dropbox path."""
        api_path = validate_dropbox_path(path, allow_root=False)
        body = self._rpc_json('files/get_metadata', {'path': api_path}, allow_read_retry=True)
        return _project_item(body)

    def create_folder(self, path: str) -> dict[str, Any]:
        """Create one folder without autorename."""
        api_path = validate_dropbox_path(path, allow_root=False)
        body = self._rpc_json(
            'files/create_folder_v2',
            {'path': api_path, 'autorename': False},
            allow_read_retry=False,
            conflict_sensitive=True,
        )
        metadata = body.get('metadata') if isinstance(body, dict) else None
        if not isinstance(metadata, dict):
            raise DropboxFailure('api_failure', API_FAILURE)
        return _project_item(metadata)

    def move_file(self, from_path: str, to_path: str) -> dict[str, Any]:
        """Move one file or folder without autorename."""
        source = validate_dropbox_path(from_path, allow_root=False)
        destination = validate_dropbox_path(to_path, allow_root=False)
        body = self._rpc_json(
            'files/move_v2',
            {'from_path': source, 'to_path': destination, 'autorename': False},
            allow_read_retry=False,
            conflict_sensitive=True,
        )
        metadata = body.get('metadata') if isinstance(body, dict) else None
        if not isinstance(metadata, dict):
            raise DropboxFailure('api_failure', API_FAILURE)
        return _project_item(metadata)

    def delete_file(self, path: str) -> dict[str, Any]:
        """Delete one file after confirming its metadata tag is ``file``."""
        api_path = validate_dropbox_path(path, allow_root=False)
        metadata = self.get_metadata(api_path)
        if metadata.get('tag') != 'file':
            raise DropboxFailure('invalid_input', INVALID_INPUT_FOLDER_DELETE)
        body = self._rpc_json('files/delete_v2', {'path': api_path}, allow_read_retry=False)
        inner = body.get('metadata') if isinstance(body, dict) else None
        if not isinstance(inner, dict):
            raise DropboxFailure('api_failure', API_FAILURE)
        return _project_item(inner)

    def upload_file(self, dropbox_path: str, local_path: Path) -> dict[str, Any]:
        """POST files/upload once in add mode from local_path. The caller deletes the file."""
        api_path = validate_dropbox_path(dropbox_path, allow_root=False)
        try:
            file_bytes = local_path.read_bytes()
        except OSError as exc:
            raise DropboxFailure('api_failure', API_FAILURE) from exc
        arg = json.dumps({'path': api_path, 'mode': 'add', 'autorename': False}, separators=(',', ':'))
        headers = {
            'Authorization': f'Bearer {self._auth.access_token()}',
            'Content-Type': 'application/octet-stream',
            'Dropbox-API-Arg': arg,
        }
        status, _response_headers, body = self._request(
            'POST',
            f'{_CONTENT_BASE}files/upload',
            headers,
            file_bytes,
            _CONTENT_TRANSFER_DEADLINE_SEC,
            allow_read_retry=False,
            conflict_sensitive=True,
        )
        parsed = _parse_success_body(status, body, conflict_sensitive=True)
        return _project_item(parsed)

    def iter_download(self, path: str, max_bytes: int) -> tuple[dict[str, Any], Iterator[bytes]]:
        """One files/download. Yield chunks. Refuse a header size above max_bytes."""
        api_path = validate_dropbox_path(path, allow_root=False)
        arg = json.dumps({'path': api_path}, separators=(',', ':'))
        url = f'{_CONTENT_BASE}files/download'
        refreshed_on_401 = False
        while True:
            headers = {
                'Authorization': f'Bearer {self._auth.access_token()}',
                'Dropbox-API-Arg': arg,
            }
            request = Request(url, data=b'', headers=headers, method='POST')
            try:
                status, response_headers, body_stream = self._open_download(
                    request,
                    _CONTENT_TRANSFER_DEADLINE_SEC,
                )
            except (TimeoutError, URLError) as exc:
                if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
                    raise DropboxFailure('api_failure', API_FAILURE) from exc
                raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc
            if status == 401:
                if body_stream is not None:
                    body_stream.close()
                if refreshed_on_401:
                    raise AuthConfigurationError(AUTH_CONFIGURATION)
                refreshed_on_401 = True
                self._auth.force_refresh()
                continue
            if status != 200:
                error_body = body_stream.read() if body_stream is not None else b''
                if body_stream is not None:
                    body_stream.close()
                _raise_for_status(status, error_body, conflict_sensitive=False)
                raise DropboxFailure('api_failure', API_FAILURE)
            if body_stream is None:
                raise DropboxFailure('api_failure', API_FAILURE)
            result_raw = response_headers.get(
                'dropbox-api-result',
                response_headers.get('Dropbox-API-Result', ''),
            )
            try:
                result = json.loads(result_raw) if result_raw else {}
            except json.JSONDecodeError:
                body_stream.close()
                raise DropboxFailure('api_failure', API_FAILURE) from None
            if not isinstance(result, dict):
                body_stream.close()
                raise DropboxFailure('api_failure', API_FAILURE)
            size = result.get('size')
            if isinstance(size, (int, float)) and int(size) > max_bytes:
                body_stream.close()
                raise DropboxFailure('download_too_large', DOWNLOAD_TOO_LARGE)
            metadata = _project_item(result)
            return metadata, self._iter_capped_download(body_stream, max_bytes)

    def _rpc_json(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        allow_read_retry: bool,
        conflict_sensitive: bool = False,
    ) -> dict[str, Any]:
        """POST one JSON RPC and return a parsed object body."""
        body_bytes = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        headers = {
            'Authorization': f'Bearer {self._auth.access_token()}',
            'Content-Type': 'application/json',
        }
        status, _response_headers, body = self._request(
            'POST',
            f'{_RPC_BASE}{endpoint}',
            headers,
            body_bytes,
            self._runtime.timeout_sec,
            allow_read_retry=allow_read_retry,
            conflict_sensitive=conflict_sensitive,
        )
        if status != 200:
            _raise_for_status(status, body, conflict_sensitive=conflict_sensitive)
        return _parse_success_body(status, body, conflict_sensitive=conflict_sensitive)

    def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_sec: float,
        *,
        allow_read_retry: bool,
        conflict_sensitive: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        """Perform one HTTP call with optional read retries and a single 401 refresh."""
        refreshed_on_401 = False
        slept_sec = 0.0
        failure_index = 0
        transient_attempts = 0
        while True:
            try:
                status, response_headers, response_body = self._transport(method, url, headers, body, timeout_sec)
            except (TimeoutError, URLError) as exc:
                if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
                    raise DropboxFailure('api_failure', API_FAILURE) from exc
                raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT) from exc
            if status == 401:
                if refreshed_on_401:
                    raise AuthConfigurationError(AUTH_CONFIGURATION)
                refreshed_on_401 = True
                self._auth.force_refresh()
                headers = dict(headers)
                headers['Authorization'] = f'Bearer {self._auth.access_token()}'
                continue
            if allow_read_retry and (status == 429 or 500 <= status <= 599):
                transient_attempts += 1
                if transient_attempts >= self._runtime.retry_attempts:
                    raise DropboxFailure(f'dropbox_http_{status}', dropbox_http_message(status))
                failure_index += 1
                remaining = self._runtime.retry_max_wait_sec - slept_sec
                delay = backoff_delay(failure_index, remaining)
                if delay <= 0 or slept_sec + delay > self._runtime.retry_max_wait_sec:
                    raise DropboxFailure(f'dropbox_http_{status}', dropbox_http_message(status))
                time.sleep(delay)
                slept_sec += delay
                continue
            if status != 200:
                _raise_for_status(status, response_body, conflict_sensitive=conflict_sensitive)
            return status, response_headers, response_body

    def _iter_capped_download(self, body: _ReadableBody, max_bytes: int) -> Iterator[bytes]:
        """Stream a download body and raise before exceeding max_bytes."""

        def _chunks() -> Iterator[bytes]:
            total = 0
            deadline = time.monotonic() + _CONTENT_TRANSFER_DEADLINE_SEC
            try:
                while True:
                    if time.monotonic() > deadline:
                        raise DropboxFailure('transfer_timeout', TRANSFER_TIMEOUT)
                    chunk = body.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise DropboxFailure('download_too_large', DOWNLOAD_TOO_LARGE)
                    yield chunk
            finally:
                body.close()

        return _chunks()


def _urllib_open_download(request: Request, timeout_sec: float) -> tuple[int, dict[str, str], _ReadableBody | None]:
    """Open one content download and return status, headers, and a streamable body."""
    try:
        response = urlopen(request, timeout=timeout_sec)  # nosec B310  # pylint: disable=consider-using-with
        raw_headers = {key.lower(): value for key, value in response.headers.items()}
        return response.status, raw_headers, response
    except HTTPError as exc:
        raw_headers = {key.lower(): value for key, value in exc.headers.items()} if exc.headers else {}
        return exc.code, raw_headers, BytesIO(exc.read())
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError from exc
        raise


def _urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout_sec: float,
) -> tuple[int, dict[str, str], bytes]:
    """Perform one HTTP request through stdlib urllib and return headers."""
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout_sec) as response:  # nosec B310 - URL is caller-provided Dropbox API.
            raw_headers = {key.lower(): value for key, value in response.headers.items()}
            return response.status, raw_headers, response.read()
    except HTTPError as exc:
        raw_headers = {key.lower(): value for key, value in exc.headers.items()} if exc.headers else {}
        return exc.code, raw_headers, exc.read()
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError from exc
        raise


def _parse_success_body(status: int, body: bytes, *, conflict_sensitive: bool) -> dict[str, Any]:
    """Parse a 200 JSON object or raise when the shape is wrong."""
    del status, conflict_sensitive
    try:
        payload: Any = json.loads(body.decode('utf-8'))
    except UnicodeError:
        raise DropboxFailure('api_failure', API_FAILURE) from None
    except json.JSONDecodeError:
        raise DropboxFailure('api_failure', API_FAILURE) from None
    if not isinstance(payload, dict):
        raise DropboxFailure('api_failure', API_FAILURE)
    return payload


def _raise_for_status(status: int, body: bytes, *, conflict_sensitive: bool) -> None:
    """Map a non-200 Dropbox JSON body to a stable failure."""
    try:
        payload: Any = json.loads(body.decode('utf-8'))
    except UnicodeError:
        raise DropboxFailure('api_failure', API_FAILURE) from None
    except json.JSONDecodeError:
        raise DropboxFailure('api_failure', API_FAILURE) from None
    if not isinstance(payload, dict):
        raise DropboxFailure(f'dropbox_http_{status}', dropbox_http_message(status))
    error = payload.get('error')
    tags = _collect_tags(error)
    if 'insufficient_scope' in tags:
        raise AuthConfigurationError(AUTH_CONFIGURATION_SCOPE)
    if 'not_found' in tags or 'deleted' in tags:
        raise DropboxFailure('not_found', NOT_FOUND)
    if conflict_sensitive and 'conflict' in tags:
        raise DropboxFailure('invalid_input', INVALID_INPUT_DESTINATION_EXISTS)
    raise DropboxFailure(f'dropbox_http_{status}', dropbox_http_message(status))


def _collect_tags(value: Any) -> set[str]:
    """Walk Dropbox error JSON and collect every ``.tag`` value."""
    tags: set[str] = set()
    if isinstance(value, dict):
        tag = value.get('.tag')
        if isinstance(tag, str):
            tags.add(tag)
        for child in value.values():
            tags |= _collect_tags(child)
    elif isinstance(value, list):
        for item in value:
            tags |= _collect_tags(item)
    return tags


def _project_item(entry: dict[str, Any]) -> dict[str, Any]:
    """Project one Dropbox metadata object into the tool item shape."""
    tag = entry.get('.tag')
    if tag not in {'file', 'folder'}:
        raise DropboxFailure('api_failure', API_FAILURE)
    path_value = entry.get('path_display') or entry.get('path_lower')
    if not isinstance(path_value, str):
        raise DropboxFailure('api_failure', API_FAILURE)
    projected: dict[str, Any] = {
        'success': True,
        'path': path_value,
        'name': entry.get('name') if isinstance(entry.get('name'), str) else path_value.rsplit('/', 1)[-1],
        'tag': tag,
        'id': entry.get('id'),
    }
    if tag == 'file':
        for key in ('size', 'server_modified', 'content_hash'):
            if key in entry:
                projected[key] = entry[key]
    return projected


def _project_list(body: dict[str, Any]) -> dict[str, Any]:
    """Project a list_folder response page."""
    entries_raw = body.get('entries')
    if not isinstance(entries_raw, list):
        raise DropboxFailure('api_failure', API_FAILURE)
    return {
        'success': True,
        'entries': [_project_item(item) for item in entries_raw if isinstance(item, dict)],
        'has_more': bool(body.get('has_more')),
        'cursor': body.get('cursor') if isinstance(body.get('cursor'), str) else '',
    }
