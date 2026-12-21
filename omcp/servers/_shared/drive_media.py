# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Bounded authenticated downloads from Google Drive's fixed media host."""

import base64
import http.client
import json
import os
import random
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlencode

from call_log import log_retry  # pylint: disable=import-error
from google.auth.credentials import Credentials
from googleapiclient.errors import HttpError

DRIVE_API_HOST = 'www.googleapis.com'
ERROR_BODY_MAX_BYTES = 4096
_STREAM_CHUNK_BYTES = 64 * 1024
_DEFAULT_TIMEOUT_SEC = 300.0
_DEFAULT_RETRY_ATTEMPTS = 5
_DEFAULT_RETRY_MAX_WAIT_SEC = 60.0
_DEFAULT_RATE_LIMIT_WAIT_SEC = 60.0
_MAX_RATE_LIMIT_WAIT_SEC = 300.0
_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
_RATE_LIMIT_REASONS = frozenset(
    {
        'RATE_LIMIT_EXCEEDED',
        'RESOURCE_EXHAUSTED',
        'USER_RATE_LIMIT_EXCEEDED',
        'rateLimitExceeded',
        'userRateLimitExceeded',
    }
)


@dataclass(frozen=True)
class DriveMediaRequest:
    """Describe one fixed-host Drive media or native export GET."""

    file_id: str
    kind: Literal['media', 'export']
    mime_type: str = ''

    @classmethod
    def export(cls, file_id: str, mime_type: str) -> DriveMediaRequest:
        """Build a native ``files.export`` request."""
        return cls(file_id=file_id, kind='export', mime_type=mime_type)

    @classmethod
    def media(cls, file_id: str) -> DriveMediaRequest:
        """Build a stored-file ``files.get?alt=media`` request."""
        return cls(file_id=file_id, kind='media')


@dataclass
class _RefreshState:
    """Serialize refreshes and identify the credential token generation."""

    lock: threading.RLock
    generation: int = 0


_REFRESH_STATES_LOCK = threading.Lock()
_REFRESH_STATES: dict[int, tuple[Credentials, _RefreshState]] = {}


def _refresh_state_for(credentials: Credentials) -> _RefreshState:
    """Return process-local refresh coordination for one credential object."""
    identity = id(credentials)
    with _REFRESH_STATES_LOCK:
        existing = _REFRESH_STATES.get(identity)
        if existing is not None and existing[0] is credentials:
            return existing[1]
        state = _RefreshState(lock=threading.RLock())
        # Retaining the credential prevents an id from being reused for another
        # object while a discovery client can still hold this mutable token.
        _REFRESH_STATES[identity] = (credentials, state)
        return state


def _before_request_synchronized(
    credentials: Credentials,
    refresh_state: _RefreshState,
    request: Any,
    method: str,
    url: str,
    headers: dict[str, str],
) -> int:
    """Prepare authorization under the credential's shared refresh lock."""
    with refresh_state.lock:
        token_before = getattr(credentials, 'token', None)
        credentials.before_request(request, method, url, headers)  # type: ignore[no-untyped-call]
        if getattr(credentials, 'token', None) != token_before:
            refresh_state.generation += 1
        return refresh_state.generation


class RefreshLockedCredentials:
    """Delegate google-auth refresh operations under shared coordination."""

    def __init__(self, credentials: Credentials) -> None:
        """Retain one credential and its process-local refresh state."""
        self._credentials = credentials
        self._refresh_state = _refresh_state_for(credentials)

    def before_request(
        self,
        request: Any,
        method: str,
        url: str,
        headers: dict[str, str],
    ) -> None:
        """Serialize token preparation for an authorized HTTP adapter."""
        _before_request_synchronized(self._credentials, self._refresh_state, request, method, url, headers)

    def refresh(self, request: Any) -> None:
        """Serialize an explicit credential refresh."""
        with self._refresh_state.lock:
            self._credentials.refresh(request)  # type: ignore[no-untyped-call]
            self._refresh_state.generation += 1

    def __getattr__(self, name: str) -> Any:
        """Expose non-refresh credential properties to google-auth."""
        return getattr(self._credentials, name)


class _GoogleHttpResponse(dict[str, str]):
    """Expose only retry-relevant response metadata to ``HttpError``."""

    def __init__(self, status: int, reason: str, headers: dict[str, str] | None = None) -> None:
        """Store a status, safe reason, and normalized retry headers."""
        super().__init__()
        self.status = status
        self.reason = reason
        for key, value in (headers or {}).items():
            self[key.lower()] = value


def _timeout_sec(environment_prefix: str) -> float:
    """Return the selected product's socket timeout.

    Assumption: callers supply a trusted uppercase Google product prefix such
    as ``GOOGLE_DOCS`` or ``GOOGLE_DRIVE``.
    """
    name = f'{environment_prefix}_TIMEOUT_SEC'
    raw = os.environ.get(name, '').strip()
    if not raw:
        return _DEFAULT_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'{name} must be > 0, got {value}')
    return value


def _positive_int_env(name: str, default: int) -> int:
    """Read one positive integer retry setting."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'{name} must be >= 1, got {value}')
    return value


def _positive_float_env(name: str, default: float) -> float:
    """Read one positive floating-point retry setting."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'{name} must be > 0, got {value}')
    return value


def _backoff_delay(attempt: int) -> float:
    """Return jittered exponential backoff for one-based attempts."""
    base = float(2 ** (attempt - 1))
    return base * random.uniform(0.8, 1.2)  # nosec B311


def _read_with_limit(response: Any, max_size_bytes: int, *, fail_on_overflow: bool) -> bytes:
    """Read at most a cap plus one sentinel byte from a streaming response.

    Assumption: the HTTP response contract returns no more than the requested
    ``read(n)`` bytes.
    """
    chunks: list[bytes] = []
    total = 0
    limit = max_size_bytes + 1
    while total < limit:
        chunk = response.read(min(_STREAM_CHUNK_BYTES, limit - total))
        if not chunk:
            return b''.join(chunks)
        chunks.append(chunk)
        total += len(chunk)
    if fail_on_overflow:
        raise ValueError('response exceeds limit')
    return b''.join(chunks)[:max_size_bytes]


def _compact_google_json(content: bytes) -> bytes:
    """Keep only retry-classification reasons from a capped Google response."""
    text = content.decode('utf-8', errors='replace').lstrip()
    try:
        payload, _consumed = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return b''
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return b''
    safe_error: dict[str, list[dict[str, str]]] = {}
    for field in ('errors', 'details'):
        items = error.get(field)
        if not isinstance(items, list):
            continue
        safe_items = [
            {'reason': reason}
            for item in items
            if isinstance(item, dict) and isinstance((reason := item.get('reason')), str)
        ]
        if safe_items:
            safe_error[field] = safe_items
    details = error.get('details')
    modern_quota = error.get('status') == 'RESOURCE_EXHAUSTED'
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, dict):
                continue
            type_name = item.get('@type')
            metadata = item.get('metadata')
            if (
                item.get('reason') in _RATE_LIMIT_REASONS
                or (isinstance(type_name, str) and type_name.endswith('QuotaFailure'))
                or (isinstance(metadata, dict) and any('quota' in str(key).lower() for key in metadata))
            ):
                modern_quota = True
    if modern_quota:
        safe_error.setdefault('details', []).append({'reason': 'RESOURCE_EXHAUSTED'})
    if not safe_error:
        return b''
    return json.dumps({'error': safe_error}, separators=(',', ':')).encode('utf-8')


def _http_failure(response: Any, status: int) -> HttpError:
    """Build a sanitized Google failure from a bounded response prefix."""
    content = _compact_google_json(_read_with_limit(response, ERROR_BODY_MAX_BYTES, fail_on_overflow=False))
    retry_after = response.getheader('Retry-After')
    headers = {'retry-after': str(retry_after)} if retry_after else {}
    return HttpError(_GoogleHttpResponse(status, str(response.reason), headers), content)


def _rate_limit_response(exc: HttpError) -> bool:
    """Return whether a Google response is quota or rate limiting."""
    status = int(getattr(exc.resp, 'status', 0) or 0)
    if status == 429:
        return True
    if status != 403:
        return False
    details = getattr(exc, 'error_details', None) or []
    if any(isinstance(item, dict) and item.get('reason') in _RATE_LIMIT_REASONS for item in details):
        return True
    # googleapiclient versions differ in whether legacy ``error.errors`` is
    # surfaced as ``error_details``; parse the already-capped safe body too.
    try:
        payload = json.loads(bytes(exc.content).decode('utf-8'))
    except AttributeError:
        return False
    except TypeError:
        return False
    except UnicodeDecodeError:
        return False
    except ValueError:
        return False
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return False
    return any(
        isinstance(items, list)
        and any(isinstance(item, dict) and item.get('reason') in _RATE_LIMIT_REASONS for item in items)
        for items in (error.get('errors'), error.get('details'))
    )


def _retry_after_seconds(exc: HttpError) -> float:
    """Read a positive Retry-After value or use the bounded quota default."""
    raw = exc.resp.get('retry-after') if hasattr(exc.resp, 'get') else None
    try:
        value = float(str(raw).strip()) if raw is not None else 0.0
    except ValueError:
        value = 0.0
    return value if value > 0 else _DEFAULT_RATE_LIMIT_WAIT_SEC


def _request_path(request: DriveMediaRequest) -> str:
    """Build one encoded Drive v3 path from an immutable request."""
    encoded_id = quote(request.file_id, safe='')
    if request.kind == 'export':
        query = urlencode({'mimeType': request.mime_type, 'alt': 'media'})
        return f'/drive/v3/files/{encoded_id}/export?{query}'
    query = urlencode({'alt': 'media', 'supportsAllDrives': 'true'})
    return f'/drive/v3/files/{encoded_id}?{query}'


def _overflow_message(kind: Literal['media', 'export']) -> str:
    """Return the stable caller-facing hard-cap failure for one request kind."""
    if kind == 'export':
        return 'export_too_large:Drive export exceeds the configured hard size limit'
    return 'download_too_large:Drive download exceeds the configured hard size limit'


def _validate_request(request: DriveMediaRequest) -> None:
    """Reject unsafe Drive ids before constructing an authorized request URL."""
    file_id = request.file_id
    if (
        not isinstance(file_id, str)
        or not file_id
        or len(file_id) > 1024
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in file_id)
    ):
        raise ValueError('invalid_input:file_id must be a non-empty whitespace-free Drive id')


def fetch_drive_media(
    request: DriveMediaRequest,
    *,
    max_size_bytes: int,
    credentials_factory: Callable[[], Credentials],
    connection_factory: Callable[..., Any] = http.client.HTTPSConnection,
    auth_request_factory: Callable[[], Any],
    environment_prefix: str = 'GOOGLE_DOCS',
) -> bytes:
    """Fetch bounded bytes from ``www.googleapis.com`` with safe read retries.

    Authorization is prepared locally and sent only to the fixed TLS host.
    Redirects and compression are refused. A 401 can refresh once, while only
    quota 403, 429, and transient 5xx responses enter bounded retry handling.
    The trusted product prefix selects timeout and retry environment settings.
    """
    if max_size_bytes < 1:
        raise ValueError('max_size_bytes must be >= 1')
    _validate_request(request)
    path = _request_path(request)
    url = f'https://{DRIVE_API_HOST}{path}'
    credentials = credentials_factory()
    refresh_state = _refresh_state_for(credentials)
    refreshed_after_unauthorized = False
    token_generation = 0

    def media_get() -> bytes:
        """Authorize and perform one fixed-host streaming GET."""
        nonlocal token_generation
        headers = {'Accept-Encoding': 'identity'}
        token_generation = _before_request_synchronized(
            credentials,
            refresh_state,
            auth_request_factory(),
            'GET',
            url,
            headers,
        )
        connection = connection_factory(
            DRIVE_API_HOST,
            443,
            timeout=_timeout_sec(environment_prefix),
            context=ssl.create_default_context(),
        )
        try:
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            status = int(response.status)
            if 300 <= status < 400:
                raise ValueError('api_failure:Google Drive media redirect was refused')
            if status < 200 or status >= 300:
                raise _http_failure(response, status)
            encoding = str(response.getheader('Content-Encoding', '') or '').strip().lower()
            if encoding not in {'', 'identity'}:
                raise ValueError('api_failure:Compressed Drive media responses are not accepted')
            raw_length = response.getheader('Content-Length')
            try:
                declared_length = int(raw_length) if raw_length is not None else None
            except (TypeError, ValueError) as exc:
                raise ValueError('api_failure:Google Drive media has an invalid size') from exc
            if declared_length is not None and declared_length < 0:
                raise ValueError('api_failure:Google Drive media has an invalid size')
            if declared_length is not None and declared_length > max_size_bytes:
                raise ValueError(_overflow_message(request.kind))
            try:
                return _read_with_limit(response, max_size_bytes, fail_on_overflow=True)
            except ValueError as exc:
                raise ValueError(_overflow_message(request.kind)) from exc
        finally:
            connection.close()

    def fetch_once() -> bytes:
        """Perform one GET, refreshing credentials at most once after a 401."""
        nonlocal refreshed_after_unauthorized
        try:
            return media_get()
        except HttpError as exc:
            if int(getattr(exc.resp, 'status', 0) or 0) != 401 or refreshed_after_unauthorized:
                raise
            refreshed_after_unauthorized = True
            with refresh_state.lock:
                # A concurrent request may already have rotated the shared token.
                if refresh_state.generation == token_generation:
                    credentials.refresh(auth_request_factory())  # type: ignore[no-untyped-call]
                    refresh_state.generation += 1
            return media_get()

    attempts = _positive_int_env(f'{environment_prefix}_RETRY_ATTEMPTS', _DEFAULT_RETRY_ATTEMPTS)
    transient_budget = _positive_float_env(
        f'{environment_prefix}_RETRY_MAX_WAIT_SEC',
        _DEFAULT_RETRY_MAX_WAIT_SEC,
    )
    transient_waited = 0.0
    quota_waited = 0.0
    quota_attempt = 0
    attempt = 0
    while True:
        attempt += 1
        try:
            return fetch_once()
        except HttpError as exc:
            status = int(getattr(exc.resp, 'status', 0) or 0)
            if _rate_limit_response(exc):
                delay = _retry_after_seconds(exc)
                if quota_waited + delay > _MAX_RATE_LIMIT_WAIT_SEC:
                    raise
                quota_attempt += 1
                log_retry(http_status=status, attempt=quota_attempt, wait_sec=delay)
                time.sleep(delay)
                quota_waited += delay
                attempt -= 1
                continue
            if status not in _TRANSIENT_STATUSES or attempt >= attempts:
                raise
            delay = _backoff_delay(attempt)
            if transient_waited + delay > transient_budget:
                raise
            log_retry(http_status=status, attempt=attempt, attempts=attempts, wait_sec=delay)
            time.sleep(delay)
            transient_waited += delay


def download_json(
    *,
    file_id: str,
    filename: str,
    mime_type: str,
    content: bytes,
    kind: Literal['media', 'export'],
    **product_fields: object,
) -> str:
    """Serialize authoritative common fields plus JSON-safe product extras.

    Product extras must be JSON-serializable. Any keys colliding with the
    required envelope are overwritten by the canonical transport values.
    """
    return json.dumps(
        {
            **product_fields,
            'success': True,
            'file_id': file_id,
            'filename': filename,
            'mime_type': mime_type,
            'size_bytes': len(content),
            'data_base64': base64.b64encode(content).decode('ascii'),
            'kind': kind,
        }
    )
