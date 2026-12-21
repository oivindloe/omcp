# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Load the personal Gmail authorized-user credential.

Later callers use ``USER_ID`` (``me``). This module does not impersonate a
service-account subject and does not request a send, compose, or full-mail scope.
"""

import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import googleapiclient.http as googleapiclient_http
import httplib2
from google.auth.credentials import Credentials
from google.oauth2 import credentials as oauth_credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_httplib2 import Request as GoogleAuthRequest
from googleapiclient.discovery import Resource, build
from googleapiclient.http import HttpRequest

# Only mailbox modify. Do not add gmail.send, gmail.compose, or https://mail.google.com/.
SCOPES = ['https://www.googleapis.com/auth/gmail.modify']
# Gmail calls act as the credential owner. There is no subject to impersonate.
USER_ID = 'me'
_MODIFY_SCOPE = SCOPES[0]
_FULL_MAIL_SCOPE = 'https://mail.google.com/'
_ACCEPTED_GRANTS = frozenset({_MODIFY_SCOPE, _FULL_MAIL_SCOPE})
_OAUTH_ENDPOINT = 'https://oauth2.googleapis.com/token'
_DEFAULT_API_TIMEOUT_SEC = 120.0


class AuthConfigurationError(Exception):
    """Raised when the personal credential cannot authorize this Gmail server."""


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
    """Separate cached credentials by canonical file identity and requested scopes."""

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


def api_timeout_sec() -> float:
    """Return the Gmail socket timeout in seconds from ``GOOGLE_GMAIL_TIMEOUT_SEC``."""
    raw = os.environ.get('GOOGLE_GMAIL_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_API_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_GMAIL_TIMEOUT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_GMAIL_TIMEOUT_SEC must be > 0, got {value}')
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
    """Resolve ``GOOGLE_SERVICE_ACCOUNT_FILE`` to one readable credential file."""
    raw = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', '').strip()
    if not raw:
        raise AuthConfigurationError('Google credential file is unreadable or malformed')
    try:
        path = Path(raw).expanduser().resolve(strict=True)
    except OSError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    except RuntimeError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    if not path.is_file():
        raise AuthConfigurationError('Google credential file is unreadable or malformed')
    return path


def _credential_path_and_signature() -> tuple[Path, _CredentialFileSignature]:
    """Return the canonical path and current safe cache identity."""
    path = get_credentials_path()
    try:
        signature = _file_signature(path.stat())
    except OSError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    return path, signature


def _credential_info(path: Path, expected_signature: _CredentialFileSignature) -> dict[str, Any]:
    """Read credential JSON once, retaining no raw fields in cache state."""
    try:
        with path.open(encoding='utf-8') as credential_file:
            if _file_signature(os.fstat(credential_file.fileno())) != expected_signature:
                raise _CredentialFileChanged
            value = json.load(credential_file)
    except OSError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    except UnicodeError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    except ValueError:
        raise AuthConfigurationError('Google credential file is unreadable or malformed') from None
    if not isinstance(value, dict):
        raise AuthConfigurationError('Google credential file is unreadable or malformed')
    return value


def _reported_scopes(info: dict[str, Any]) -> list[str] | None:
    """Return the file's scopes list, or None when that field is absent.

    None keeps the original refresh grant. A list is the grant the file already
    records; it is not a request for a new scope.
    """
    if 'scopes' not in info or info['scopes'] is None:
        return None
    raw = info['scopes']
    if not isinstance(raw, list):
        raise AuthConfigurationError('Google credential file is unreadable or malformed')
    return [str(value) for value in raw]


def _require_mailbox_grant(scopes: list[str]) -> None:
    """Reject a reported grant that cannot modify the mailbox.

    ``https://mail.google.com/`` satisfies the check because it is already on
    the token. Callers still must not add that scope to ``SCOPES``.
    """
    if _ACCEPTED_GRANTS.isdisjoint(scopes):
        raise AuthConfigurationError(
            'Personal OAuth credentials require re-consent with https://www.googleapis.com/auth/gmail.modify'
        )


def _refresh_authorized_user(credentials: Credentials) -> None:
    """Refresh an invalid OAuth token through google-auth using a bounded timeout."""
    if credentials.valid:
        return
    request = GoogleAuthRequest(httplib2.Http(timeout=api_timeout_sec()))
    credentials.refresh(request)  # type: ignore[no-untyped-call]


def _load_credentials(path: Path, signature: _CredentialFileSignature) -> Credentials:
    """Construct one authorized-user credential from an identity-checked JSON read."""
    info = _credential_info(path, signature)
    if info.get('type') != 'authorized_user':
        raise AuthConfigurationError(
            'Personal Gmail credentials must be an authorized_user file. This server does not impersonate a subject.'
        )
    reported_scopes = _reported_scopes(info)
    if reported_scopes is not None:
        _require_mailbox_grant(reported_scopes)
    for key in ('refresh_token', 'client_id', 'client_secret'):
        if not info.get(key):
            raise AuthConfigurationError('Google credential file is unreadable or malformed')
    # Pass file-reported scopes only. scopes=None lets refresh keep the original
    # grant; a narrowed list such as SCOPES can make refresh return invalid_scope.
    credentials = oauth_credentials.Credentials(  # type: ignore[no-untyped-call]
        None,
        refresh_token=info.get('refresh_token'),
        token_uri=_OAUTH_ENDPOINT,
        client_id=info.get('client_id'),
        client_secret=info.get('client_secret'),
        scopes=reported_scopes,
    )
    _refresh_authorized_user(credentials)
    return credentials


def _raise_cached_failure(failure: tuple[type[Exception], str]) -> None:
    """Recreate a sanitized cached failure without retaining its original cause."""
    failure_type, message = failure
    raise failure_type(message) from None


def _get_cached_credentials() -> tuple[Credentials, _CredentialCacheEntry]:
    """Load or reuse credentials while isolating the per-entry lock.

    Lock ordering is the global cache lock, then the per-entry lock, and the
    global lock is always released before the entry lock is acquired. Entry-locked
    code never reacquires the global lock. Raw JSON is not stored on the entry.
    """
    effective_scopes = tuple(SCOPES)
    for _attempt in range(3):
        path, signature = _credential_path_and_signature()
        key = _CredentialCacheKey(str(path), signature, effective_scopes)
        with _CREDENTIAL_CACHE_LOCK:
            entry = _CREDENTIAL_CACHE.setdefault(key, _CredentialCacheEntry())
            # Prior signature entries stay for the process lifetime because an
            # already-built discovery service can still reference their credentials
            # and must keep the same refresh lock after rotation.

        file_changed = False
        with entry.load_lock:
            if entry.credentials is not None:
                return entry.credentials, entry
            if entry.failure is not None:
                _raise_cached_failure(entry.failure)
            try:
                entry.credentials = _load_credentials(path, signature)
            except _CredentialFileChanged:
                file_changed = True
            except AuthConfigurationError as exc:
                entry.failure = (type(exc), str(exc))
                _raise_cached_failure(entry.failure)
            else:
                return entry.credentials, entry
        if file_changed:
            continue
    raise AuthConfigurationError('Google credential file is unreadable or malformed')


def get_credentials() -> Credentials:
    """Load or reuse the personal authorized-user credential for ``USER_ID``."""
    credentials, _entry = _get_cached_credentials()
    return credentials


def _authorized_http(credentials: Credentials) -> AuthorizedHttp:
    """Create one bounded authorized transport for a discovery request."""
    return AuthorizedHttp(credentials, http=httplib2.Http(timeout=api_timeout_sec()))


def _request_builder(credentials: Credentials) -> Callable[..., HttpRequest]:
    """Build each discovery request with its own transport.

    ``httplib2.Http`` is not thread-safe, and FastMCP may run tools concurrently.
    """

    def build_request(_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        """Allocate one authorized transport for this Gmail request."""
        return googleapiclient_http.HttpRequest(_authorized_http(credentials), *args, **kwargs)

    return build_request


def build_gmail() -> Resource:
    """Return a Gmail v1 discovery resource for the personal mailbox."""
    credentials = get_credentials()
    return build(
        'gmail',
        'v1',
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )
