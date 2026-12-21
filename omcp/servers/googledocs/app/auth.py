# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Credential loading and discovery clients for Google Docs and Drive."""

import http.client
import json
import os
import ssl
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import googleapiclient.http as googleapiclient_http
import httplib2
from drive_media import RefreshLockedCredentials  # pylint: disable=import-error
from google.auth.credentials import Credentials
from google.oauth2 import credentials as oauth_credentials
from google.oauth2 import service_account
from google_auth_httplib2 import AuthorizedHttp
from google_auth_httplib2 import Request as GoogleAuthRequest
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from . import api_retry

# Docs read/write and Drive reads cover the product tool set without requesting
# a Drive mutation scope.
SCOPES = [
    'https://www.googleapis.com/auth/documents',
    'https://www.googleapis.com/auth/drive.readonly',
]
_DOCS_WRITE_SCOPES = frozenset(
    {
        'https://www.googleapis.com/auth/documents',
        'https://www.googleapis.com/auth/drive',
        'https://www.googleapis.com/auth/drive.file',
    }
)
_DRIVE_READ_SCOPES = frozenset(
    {
        'https://www.googleapis.com/auth/drive.readonly',
        'https://www.googleapis.com/auth/drive',
    }
)
_DEFAULT_API_TIMEOUT_SEC = 300.0


class AuthConfigurationError(Exception):
    """Raised when OAuth grants are known to be insufficient for this server."""


class _CredentialFileChanged(Exception):
    """Signal that credential rotation raced one file read."""


@dataclass(frozen=True)
class _CredentialFileSignature:
    """Identify credential file contents without retaining their JSON."""

    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


@dataclass(frozen=True)
class _CredentialCacheKey:
    """Separate cached credentials by canonical file identity and scopes."""

    canonical_path: str
    signature: _CredentialFileSignature
    scopes: tuple[str, ...]


@dataclass
class _CredentialCacheEntry:
    """Hold only mutable google-auth state or one sanitized load failure."""

    load_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    credentials: Credentials | None = field(default=None, repr=False)
    failure: tuple[type[Exception], str] | None = field(default=None, repr=False)


_CREDENTIAL_CACHE_LOCK = threading.Lock()
_CREDENTIAL_CACHE: dict[_CredentialCacheKey, _CredentialCacheEntry] = {}


def _api_timeout_sec() -> float:
    """Return the Google Docs/Drive socket timeout from the environment."""
    raw = os.environ.get('GOOGLE_DOCS_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_API_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DOCS_TIMEOUT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_DOCS_TIMEOUT_SEC must be > 0, got {value}')
    return value


def _file_signature(stat_result: os.stat_result) -> _CredentialFileSignature:
    """Build a rotation-sensitive identity from non-secret stat metadata."""
    return _CredentialFileSignature(
        device=stat_result.st_dev,
        inode=stat_result.st_ino,
        size=stat_result.st_size,
        modified_ns=stat_result.st_mtime_ns,
        changed_ns=stat_result.st_ctime_ns,
    )


def get_credentials_path() -> Path:
    """Resolve and validate the canonical credential JSON path."""
    raw = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', '').strip()
    if not raw:
        raise FileNotFoundError('GOOGLE_SERVICE_ACCOUNT_FILE is not set')
    try:
        path = Path(raw).expanduser().resolve(strict=True)
        if not path.is_file():
            raise FileNotFoundError
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError('Google credential file does not exist or is unreadable') from exc
    return path


def _credential_path_and_signature() -> tuple[Path, _CredentialFileSignature]:
    """Return the canonical path and current safe cache identity."""
    try:
        path = get_credentials_path()
        signature = _file_signature(path.stat())
    except OSError as exc:
        raise FileNotFoundError('Google credential file does not exist or is unreadable') from exc
    return path, signature


def _credential_info(path: Path, expected_signature: _CredentialFileSignature) -> dict[str, Any]:
    """Read credential JSON once, retaining no raw fields in cache state."""
    try:
        with path.open(encoding='utf-8') as credential_file:
            if _file_signature(os.fstat(credential_file.fileno())) != expected_signature:
                raise _CredentialFileChanged
            value = json.load(credential_file)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError('Google credential file is not valid JSON') from exc
    if not isinstance(value, dict):
        raise ValueError('Google credential file must contain a JSON object')
    return value


def _scope_list(raw: Any) -> list[str] | None:
    """Normalize a credential-file scope field when it reports one."""
    if isinstance(raw, str):
        values = raw.split()
        return values or None
    if isinstance(raw, (list, tuple, set)):
        values = [str(value) for value in raw if str(value)]
        return values or None
    return None


def _validate_authorized_user_scopes(
    credentials: oauth_credentials.Credentials,
    *,
    reported_scopes: list[str] | None,
    required_scopes: Sequence[str] | None = None,
) -> None:
    """Require all scopes only when google-auth or the source can report grants.

    ``credentials.scopes`` is intentionally ignored: it reflects requested
    scopes, not the stored grant. google-auth documents that requesting new
    scope strings cannot add grants to an existing refresh token. ``granted_scopes``
    becomes reliable when a token refresh response includes ``scope``. Older
    credential files and token responses may report neither; those must reach
    the API rather than being falsely rejected.
    """
    granted = _scope_list(credentials.granted_scopes) or reported_scopes
    if granted is None:
        return
    granted_set = set(granted)

    def has_scope(required: str) -> bool:
        """Accept documented broader grants for each effective requirement."""
        if required == 'https://www.googleapis.com/auth/documents':
            return bool(granted_set & _DOCS_WRITE_SCOPES)
        if required == 'https://www.googleapis.com/auth/drive.readonly':
            return bool(granted_set & _DRIVE_READ_SCOPES)
        return required in granted_set

    effective_required_scopes = SCOPES if required_scopes is None else required_scopes
    if not all(has_scope(scope) for scope in effective_required_scopes):
        raise AuthConfigurationError(
            'Personal OAuth credentials require re-consent with Google Docs and Drive read-only scopes'
        )


def _refresh_authorized_user(credentials: oauth_credentials.Credentials) -> None:
    """Refresh an invalid OAuth token through google-auth using bounded HTTP."""
    if credentials.valid:
        return
    request = GoogleAuthRequest(httplib2.Http(timeout=_api_timeout_sec()))
    # google-auth exposes refresh dynamically and does not publish typed call metadata.
    credentials.refresh(request)  # type: ignore[no-untyped-call]


def _effective_scopes(scopes: Sequence[str] | None) -> tuple[str, ...]:
    """Normalize effective scope requirements for loading and cache identity."""
    requested = SCOPES if scopes is None else scopes
    return tuple(dict.fromkeys(str(scope) for scope in requested if str(scope)))


def _load_credentials(
    path: Path,
    signature: _CredentialFileSignature,
    scopes: tuple[str, ...],
) -> Credentials:
    """Construct one credential object from an identity-checked JSON read."""
    info = _credential_info(path, signature)
    credential_type = info.get('type')
    try:
        if credential_type == 'service_account':
            # google-auth's credential factories are untyped despite stable return classes.
            return cast(
                Credentials,
                service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
                    info,
                    scopes=list(scopes),
                ),
            )
        if credential_type == 'authorized_user':
            reported_scopes = _scope_list(info.get('scopes'))
            # Pass file-reported scopes only. scopes=None lets refresh keep the
            # original grant; asserting new scopes can cause invalid_scope.
            credentials = cast(
                oauth_credentials.Credentials,
                oauth_credentials.Credentials.from_authorized_user_info(  # type: ignore[no-untyped-call]
                    info,
                    scopes=reported_scopes,
                ),
            )
            _refresh_authorized_user(credentials)
            _validate_authorized_user_scopes(
                credentials,
                reported_scopes=reported_scopes,
                required_scopes=scopes,
            )
            return credentials
    except AuthConfigurationError:
        raise
    except Exception as exc:
        # Third-party loader/refresh failures may include credential fields.
        raise ValueError('Google credentials could not be initialized') from exc
    raise ValueError('unsupported Google credential type')


def _raise_cached_failure(failure: tuple[type[Exception], str]) -> None:
    """Recreate a sanitized cached failure without retaining its original cause."""
    failure_type, message = failure
    raise failure_type(message) from None


def _get_cached_credentials(scopes: Sequence[str] | None = None) -> tuple[Credentials, _CredentialCacheEntry]:
    """Load or reuse credentials while isolating load and refresh locks.

    Lock ordering is global cache lock, then per-entry lock, but the global lock
    is always released before acquiring an entry lock. Entry-locked code never
    reacquires the global lock, preventing lock inversion. Network refreshes
    therefore hold only the relevant entry's refresh lock.
    """
    effective_scopes = _effective_scopes(scopes)
    for _attempt in range(3):
        path, signature = _credential_path_and_signature()
        key = _CredentialCacheKey(str(path), signature, effective_scopes)
        with _CREDENTIAL_CACHE_LOCK:
            entry = _CREDENTIAL_CACHE.setdefault(key, _CredentialCacheEntry())
            # Keep prior signature entries for the process lifetime because an
            # already-built discovery service can still reference their
            # credentials and must retain the same refresh lock after rotation.

        file_changed = False
        with entry.load_lock:
            if entry.credentials is not None:
                return entry.credentials, entry
            if entry.failure is not None:
                _raise_cached_failure(entry.failure)
            try:
                entry.credentials = _load_credentials(path, signature, effective_scopes)
            except _CredentialFileChanged:
                file_changed = True
            except (AuthConfigurationError, FileNotFoundError, ValueError) as exc:
                entry.failure = (type(exc), str(exc))
                _raise_cached_failure(entry.failure)
            else:
                return entry.credentials, entry
        if file_changed:
            continue
    raise ValueError('Google credential file changed while being read')


def get_credentials(*, scopes: Sequence[str] | None = None) -> Credentials:
    """Load or reuse service-account or authorized-user credentials.

    Authorized-user refresh tokens remain inside google-auth credentials.
    ``AuthorizedHttp`` invokes google-auth's normal ``before_request`` refresh
    path when a token expires; application code never handles token values.
    """
    credentials, _entry = _get_cached_credentials(scopes)
    return credentials


def _authorized_http(credentials: Credentials) -> AuthorizedHttp:
    """Create a bounded authorized transport for one discovery/request context."""
    locked_credentials = RefreshLockedCredentials(credentials)
    return AuthorizedHttp(
        locked_credentials,
        http=httplib2.Http(timeout=_api_timeout_sec(), decode_limit_ratio=0),
    )


def validate_thumbnail_url(url: str) -> None:
    """Require a signed HTTPS URL on a Google-controlled content host.

    The URL is treated as a secret bearer link: failures deliberately exclude
    it, and ports/userinfo are forbidden to keep the outbound target narrow.
    """
    if '\r' in url or '\n' in url:
        raise ValueError('thumbnail_unavailable:Drive returned an unusable thumbnail URL')
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError('thumbnail_unavailable:Drive returned an unusable thumbnail URL') from exc
    hostname = (parsed.hostname or '').rstrip('.').lower()
    google_content_host = hostname == 'googleusercontent.com' or hostname.endswith('.googleusercontent.com')
    if (
        parsed.scheme != 'https'
        or not google_content_host
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
    ):
        raise ValueError('thumbnail_unavailable:Drive returned an unusable thumbnail URL')


class _GoogleHttpErrorResponse(dict[str, str]):
    """Minimal response adapter for googleapiclient retry classification."""

    def __init__(self, status: int, reason: str, headers: dict[str, str] | None = None) -> None:
        """Expose status, reason, and retry headers without retaining the URL."""
        super().__init__()
        self.status = status
        self.reason = reason
        for key, value in (headers or {}).items():
            self[key.lower()] = value


SAFE_THUMBNAIL_MEDIA_TYPES = frozenset({'image/png', 'image/jpeg', 'image/webp', 'image/gif'})
_STREAM_CHUNK_BYTES = 64 * 1024


def _read_stream_with_limit(
    response: Any,
    max_size_bytes: int,
    *,
    overflow_error: BaseException | None = None,
) -> bytes:
    """Read a response through at most the caller cap plus one sentinel byte.

    Assumption: ``response.read(n)`` returns at most ``n`` bytes. When
    ``overflow_error`` is set, the extra sentinel raises that exception.
    Otherwise the sentinel is discarded and only the capped prefix is returned.
    Callers still own Content-Type and Content-Encoding checks.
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
    if overflow_error is not None:
        raise overflow_error
    return b''.join(chunks)[:max_size_bytes]


def _read_thumbnail_body(response: Any, max_size_bytes: int) -> bytes:
    """Stream at most the configured cap plus one sentinel byte."""
    return _read_stream_with_limit(
        response,
        max_size_bytes,
        overflow_error=ValueError('thumbnail_unavailable:Drive thumbnail exceeds the allowed size'),
    )


def fetch_signed_thumbnail(
    url: str,
    max_size_bytes: int,
    *,
    connection_factory: Callable[..., Any] = http.client.HTTPSConnection,
) -> tuple[bytes, str]:
    """Stream a signed Drive thumbnail over verified HTTPS without OAuth.

    Drive's ``thumbnailLink`` already carries short-lived authorization. The
    fetch therefore sends no bearer token, refuses redirects and compression,
    and bounds bytes while reading from the socket.
    """
    validate_thumbnail_url(url)
    parsed = urlsplit(url)
    path = parsed.path or '/'
    if parsed.query:
        path = f'{path}?{parsed.query}'

    def fetch_once() -> tuple[bytes, str]:
        """Perform one retryable safe GET with a fresh TLS connection."""
        connection = connection_factory(
            parsed.hostname,
            parsed.port or 443,
            timeout=_api_timeout_sec(),
            context=ssl.create_default_context(),
        )
        try:
            connection.request('GET', path, headers={'Accept-Encoding': 'identity'})
            response = connection.getresponse()
            status = int(response.status)
            if 300 <= status < 400:
                raise ValueError('thumbnail_unavailable:Drive thumbnail redirect was refused')
            if status < 200 or status >= 300:
                raise HttpError(_GoogleHttpErrorResponse(status, str(response.reason)), b'')
            encoding = str(response.getheader('Content-Encoding', '') or '').strip().lower()
            if encoding not in {'', 'identity'}:
                raise ValueError('thumbnail_unavailable:Compressed thumbnail responses are not accepted')
            raw_length = response.getheader('Content-Length')
            try:
                declared_length = int(raw_length) if raw_length is not None else None
            except (TypeError, ValueError) as exc:
                raise ValueError('thumbnail_unavailable:Drive thumbnail has an invalid size') from exc
            if declared_length is not None and (declared_length < 0 or declared_length > max_size_bytes):
                raise ValueError('thumbnail_unavailable:Drive thumbnail exceeds the allowed size')
            media_type = str(response.getheader('Content-Type', '') or '').split(';', 1)[0].strip().lower()
            if media_type == 'image/jpg':
                media_type = 'image/jpeg'
            if media_type not in SAFE_THUMBNAIL_MEDIA_TYPES:
                raise ValueError('thumbnail_unavailable:Drive thumbnail media type is not accepted')
            return _read_thumbnail_body(response, max_size_bytes), media_type
        finally:
            connection.close()

    return api_retry.execute_with_retry(fetch_once)


def get_auth_request() -> GoogleAuthRequest:
    """Build a fresh bounded transport for google-auth token preparation."""
    return GoogleAuthRequest(httplib2.Http(timeout=_api_timeout_sec()))


def _request_builder(credentials: Credentials) -> Callable[..., HttpRequest]:
    """Build requests with fresh, retry-wrapped authorized HTTP transports.

    ``httplib2.Http`` is not thread-safe. FastMCP can invoke tools concurrently,
    so the request builder must not retain one mutable authorized transport.
    """

    def build_request(_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        """Allocate and retry-wrap one discovery request."""
        request = googleapiclient_http.HttpRequest(_authorized_http(credentials), *args, **kwargs)
        return api_retry.wrap_http_request(request)

    return build_request


def _build_service(api: str, version: str) -> Resource:
    """Build a discovery service with bounded per-request transports."""
    credentials = get_credentials()
    return build(
        api,
        version,
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )


def get_docs_service() -> Resource:
    """Build the Google Docs v1 discovery service."""
    return _build_service('docs', 'v1')


def get_drive_service() -> Resource:
    """Build the Google Drive v3 discovery service used for exports."""
    return _build_service('drive', 'v3')
