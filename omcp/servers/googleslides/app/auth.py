# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Service Account Authentication for Slides API."""

import os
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

from . import rate_limit

# Presentations + Drive (create/copy/share). No Apps Script in v1.
SCOPES = [
    'https://www.googleapis.com/auth/presentations',
    'https://www.googleapis.com/auth/drive',
]

# googleapiclient default is 60s; large presentation reads often need longer.
_DEFAULT_API_TIMEOUT_SEC = 300.0


def _api_timeout_sec() -> float:
    """Return Slides/Drive HTTP socket timeout seconds from env (default 300)."""
    raw = os.environ.get('GOOGLE_SLIDES_TIMEOUT_SEC', '').strip()
    if not raw:
        return _DEFAULT_API_TIMEOUT_SEC
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SLIDES_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}') from exc
    if timeout <= 0:
        raise ValueError(f'GOOGLE_SLIDES_TIMEOUT_SEC must be a positive number of seconds, got {raw!r}')
    return timeout


def _authorized_http(credentials: service_account.Credentials) -> AuthorizedHttp:
    """Build an AuthorizedHttp with a bounded socket/read timeout."""
    return AuthorizedHttp(credentials, http=httplib2.Http(timeout=_api_timeout_sec()))


def _request_builder(credentials: service_account.Credentials) -> Callable[..., HttpRequest]:
    """Return a discovery requestBuilder that uses a fresh httplib2.Http per call.

    httplib2.Http is not thread-safe; FastMCP may run concurrent tool calls, so
    each Google API request must own its own connection pool.
    """

    def build_request(_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        """Allocate a new AuthorizedHttp for this request only.

        googleapiclient passes the bootstrap ``http``; replace it so concurrent
        requests never share one httplib2 connection pool. Wrap execute so
        HTTP 429 rate limits are retried inside the MCP.
        """
        request = googleapiclient_http.HttpRequest(_authorized_http(credentials), *args, **kwargs)
        return rate_limit.wrap_http_request(request)

    return build_request


def _build_service(api: str, version: str) -> Resource:
    """Build a Slides/Drive discovery client with per-request HTTP + timeout."""
    credentials = get_credentials()
    return build(
        api,
        version,
        http=_authorized_http(credentials),
        requestBuilder=_request_builder(credentials),
        cache_discovery=False,
    )


def get_auth_request() -> GoogleAuthRequest:
    """Build token preparation transport using the Slides timeout configuration."""
    return GoogleAuthRequest(httplib2.Http(timeout=_api_timeout_sec()))


def get_credentials_path() -> Path:
    """Resolve the service account credentials file path."""
    env_path = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE')
    if env_path:
        path = Path(env_path)
        if path.exists():
            return path

    common_paths = [
        Path('./credentials/service-account.json'),
        Path('./credentials/service-cred.json'),
        Path('./service-account.json'),
        Path('./service-cred.json'),
        Path.home() / '.config' / 'googleslides-mcp' / 'service-account.json',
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
    # google-auth stubs leave from_service_account_file untyped.
    credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(credentials_path), scopes=SCOPES
    )
    return credentials  # type: ignore[no-any-return]


def get_slides_service() -> Resource:
    """Build and return the Google Slides API service with a bounded HTTP timeout."""
    return _build_service('slides', 'v1')


def get_drive_service() -> Resource:
    """Build and return the Google Drive API service with a bounded HTTP timeout."""
    return _build_service('drive', 'v3')
