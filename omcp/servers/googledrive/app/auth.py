# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Credential loading and Drive/Sheets discovery clients for the Drive MCP.

The server creates and moves files anywhere the identity can reach, so it asks
for full Drive plus Sheets read access; real reach stays bounded by sharing and
Shared Drive membership. Every discovery request gets its own transport because
``httplib2.Http`` is not thread-safe and FastMCP may run tools concurrently.
"""

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import googleapiclient.http as googleapiclient_http
import httplib2
from google.auth.credentials import Credentials
from google.oauth2 import credentials as oauth_credentials
from google.oauth2 import service_account
from google_auth_httplib2 import AuthorizedHttp
from google_auth_httplib2 import Request as GoogleAuthRequest
from googleapiclient.discovery import Resource, build
from googleapiclient.http import HttpRequest

from . import api_retry

# Create, copy, and move touch arbitrary existing files, while CSV-query reads
# named tabs through the Sheets API.
DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive'
SHEETS_READ_SCOPE = 'https://www.googleapis.com/auth/spreadsheets.readonly'
SCOPES = [DRIVE_SCOPE, SHEETS_READ_SCOPE]
_SHEETS_READ_GRANTS = frozenset(
    {
        SHEETS_READ_SCOPE,
        'https://www.googleapis.com/auth/spreadsheets',
    }
)

# googleapiclient defaults to 60s; Shared Drive metadata calls occasionally
# exceed that under load, and the bound must stay explicit.
_DEFAULT_API_TIMEOUT_SEC = 300.0


class AuthConfigurationError(Exception):
    """Raised when Drive auth is misconfigured before or after opening credentials.

    Covers an unset or unrecognized ``GOOGLE_DRIVE_IDENTITY``, a JSON ``type`` that
    disagrees with that identity, and authorized-user grants that lack required scopes.
    """


IDENTITY_NOT_CONFIGURED = 'Google Drive identity is not configured'
USER_FILE_TYPE = 'Google Drive user credentials must be an authorized_user file'
SERVICE_ACCOUNT_FILE_TYPE = 'Google Drive service account credentials must be a service_account file'
FULL_DRIVE_REQUIRED = 'Personal OAuth credentials require full Google Drive access'
SHEETS_READ_REQUIRED = 'Personal OAuth credentials require Google Sheets read access'
AUTH_PUBLIC_FALLBACK = 'Google credentials require full Google Drive access'

_AUTH_PUBLIC_ALLOWLIST = frozenset(
    {
        IDENTITY_NOT_CONFIGURED,
        USER_FILE_TYPE,
        SERVICE_ACCOUNT_FILE_TYPE,
        FULL_DRIVE_REQUIRED,
        SHEETS_READ_REQUIRED,
    }
)


def public_auth_message(exc: AuthConfigurationError) -> str:
    """Return the allowlisted sentence agents and operator logs may see."""
    text = str(exc)
    if text in _AUTH_PUBLIC_ALLOWLIST:
        return text
    return AUTH_PUBLIC_FALLBACK


def _configured_identity() -> str:
    """Return GOOGLE_DRIVE_IDENTITY when it is user or service_account.

    Called before the credential file is opened. Any other value, including
    unset or blank, is an auth configuration failure.
    """
    raw = os.environ.get('GOOGLE_DRIVE_IDENTITY', '').strip()
    if raw in ('user', 'service_account'):
        return raw
    raise AuthConfigurationError(IDENTITY_NOT_CONFIGURED)


def _api_timeout_sec() -> float:
    """Return the Drive socket timeout in seconds from the environment."""
    raw = os.environ.get('GOOGLE_DRIVE_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_API_TIMEOUT_SEC
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DRIVE_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}') from exc
    if timeout <= 0:
        raise ValueError(f'GOOGLE_DRIVE_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}')
    return timeout


def get_auth_request() -> GoogleAuthRequest:
    """Build token preparation transport using the Drive timeout configuration."""
    transport = httplib2.Http(timeout=_api_timeout_sec(), decode_limit_ratio=0)
    if hasattr(transport, 'follow_redirects'):
        transport.follow_redirects = False
    return GoogleAuthRequest(transport)


def get_credentials_path() -> Path:
    """Resolve and validate the canonical credential JSON path.

    Compose sets ``GOOGLE_SERVICE_ACCOUNT_FILE`` to the resolved catalog
    credentials JSON mounted read-only at ``/credentials/service-account.json``.
    The path must come from the environment; no implicit search may pick another
    identity.
    """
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


def _credential_info(path: Path) -> dict[str, Any]:
    """Read one credential JSON object without retaining its contents."""
    try:
        with path.open(encoding='utf-8') as credential_file:
            value = json.load(credential_file)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError('Google credential file is not valid JSON') from exc
    if not isinstance(value, dict):
        raise ValueError('Google credential file must contain a JSON object')
    return value


def _reported_scopes(raw: Any) -> Sequence[str] | None:
    """Normalize an authorized-user file's own scope field when it has one."""
    if isinstance(raw, str):
        values = raw.split()
        return values or None
    if isinstance(raw, (list, tuple)):
        values = [str(value) for value in raw if str(value)]
        return values or None
    return None


def _validate_authorized_user_scopes(
    credentials: oauth_credentials.Credentials,
    reported_scopes: Sequence[str] | None,
) -> None:
    """Require full Drive and Sheets read access when grants are reportable.

    ``granted_scopes`` is authoritative when google-auth has it because it
    reflects the token grant; otherwise the credential file's scopes are the
    best available evidence. Older files and token responses may report
    neither, so those continue to the API rather than being falsely rejected.
    Sheets' full spreadsheet scope is the documented broader equivalent of its
    readonly scope.
    """
    granted = _reported_scopes(credentials.granted_scopes) or reported_scopes
    if granted is None:
        return
    effective = set(granted)
    if DRIVE_SCOPE not in effective:
        raise AuthConfigurationError(FULL_DRIVE_REQUIRED)
    if effective.isdisjoint(_SHEETS_READ_GRANTS):
        raise AuthConfigurationError(SHEETS_READ_REQUIRED)


def get_credentials() -> Credentials:
    """Load credentials for the configured identity (user or service_account).

    Identity is checked before the credential path is resolved. Authorized-user
    files keep their own granted scopes; token refresh stays inside google-auth.
    """
    identity = _configured_identity()
    path = get_credentials_path()
    info = _credential_info(path)
    credential_type = info.get('type')
    try:
        if identity == 'user':
            if credential_type != 'authorized_user':
                raise AuthConfigurationError(USER_FILE_TYPE)
            reported_scopes = _reported_scopes(info.get('scopes'))
            credentials = cast(
                oauth_credentials.Credentials,
                oauth_credentials.Credentials.from_authorized_user_info(  # type: ignore[no-untyped-call]
                    info,
                    scopes=reported_scopes,
                ),
            )
            _validate_authorized_user_scopes(credentials, reported_scopes)
            return credentials
        if credential_type != 'service_account':
            raise AuthConfigurationError(SERVICE_ACCOUNT_FILE_TYPE)
        return cast(
            Credentials,
            service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
                info,
                scopes=SCOPES,
            ),
        )
    except AuthConfigurationError:
        raise
    except Exception as exc:
        # Third-party loader failures can quote credential fields verbatim.
        raise ValueError('Google credentials could not be initialized') from exc


def _authorized_http(credentials: Credentials) -> AuthorizedHttp:
    """Build one bounded authorized transport for a single request context."""
    return AuthorizedHttp(credentials, http=httplib2.Http(timeout=_api_timeout_sec(), decode_limit_ratio=0))


def _request_builder(credentials: Credentials) -> Callable[..., HttpRequest]:
    """Return a discovery requestBuilder that allocates a fresh transport per call."""

    def build_request(_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        """Allocate one authorized transport for this request and retry-wrap it.

        googleapiclient passes the bootstrap ``http``; replacing it keeps
        concurrent requests off one shared connection pool. Only safe reads are
        retried — ``api_retry`` leaves mutations single-attempt.
        """
        request = googleapiclient_http.HttpRequest(_authorized_http(credentials), *args, **kwargs)
        return api_retry.wrap_http_request(request)

    return build_request


def get_drive_service() -> Resource:
    """Build the Google Drive v3 discovery service with per-request transports."""
    credentials = get_credentials()
    return build(
        'drive',
        'v3',
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )


def get_sheets_service() -> Resource:
    """Build the Google Sheets v4 service with per-request transports."""
    credentials = get_credentials()
    return build(
        'sheets',
        'v4',
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )
