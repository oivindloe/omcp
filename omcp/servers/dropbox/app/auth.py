# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Refresh-token auth for the personal Dropbox MCP."""

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .failures import AUTH_CONFIGURATION, AUTH_CONFIGURATION_SCOPE

Transport = Callable[[str, str, dict[str, str], bytes, float], tuple[int, bytes]]

_TOKEN_URL = 'https://api.dropboxapi.com/oauth2/token'  # nosec B105 - public OAuth endpoint URL.
_REFRESH_GRANT = 'refresh_token'
_CACHE_REFRESH_LEAD_SEC = 60
_logger = logging.getLogger(__name__)


class AuthConfigurationError(Exception):
    """Fixed auth_configuration failure. message is one of the two auth strings."""


@dataclass
class _TokenCache:
    """In-memory access token and the monotonic instant it must be refreshed after."""

    access_token: str
    refresh_after_monotonic: float


_REFRESH_LOCK = threading.Lock()
_TOKEN_CACHE: _TokenCache | None = None


def reset_auth_state() -> None:
    """Drop the process token cache. Tests call this in setUp and tearDown."""
    global _TOKEN_CACHE  # pylint: disable=global-statement
    with _REFRESH_LOCK:
        _TOKEN_CACHE = None


def load_credentials(path: Path) -> tuple[str, str, str]:
    """Return app_key, app_secret, and refresh_token from a KEY=value file.

    Blank lines and ``#`` comments are ignored. A line without ``=`` is a bad file.
    """
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        raise AuthConfigurationError(AUTH_CONFIGURATION) from None
    except UnicodeError:
        raise AuthConfigurationError(AUTH_CONFIGURATION) from None
    values: dict[str, str] = {}
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith('#'):
            continue
        key, separator, raw = item.partition('=')
        if not separator or not key.strip():
            raise AuthConfigurationError(AUTH_CONFIGURATION)
        values[key.strip()] = raw.strip().strip('"').strip("'")
    app_key = values.get('app_key', '')
    app_secret = values.get('app_secret', '')
    refresh_token = values.get('refresh_token', '')
    if not app_key or not app_secret or not refresh_token:
        raise AuthConfigurationError(AUTH_CONFIGURATION)
    return app_key, app_secret, refresh_token


class DropboxAuth:
    """Maintain one process cache of a Dropbox access token for a credential file."""

    def __init__(self, credentials_file: Path, transport: Transport) -> None:
        """Remember the credential path and the HTTP transport used for token refresh."""
        self._credentials_file = credentials_file
        self._transport = transport

    def access_token(self) -> str:
        """Return the cached token, refreshing under one lock within 60 seconds of expiry."""
        cached = _TOKEN_CACHE
        now = time.monotonic()
        if cached is not None and now < cached.refresh_after_monotonic:
            return cached.access_token
        with _REFRESH_LOCK:
            cached = _TOKEN_CACHE
            now = time.monotonic()
            if cached is not None and now < cached.refresh_after_monotonic:
                return cached.access_token
            return self._refresh_locked()

    def force_refresh(self) -> None:
        """Replace the cached token. The caller uses this once after HTTP 401."""
        with _REFRESH_LOCK:
            self._refresh_locked()

    def _refresh_locked(self) -> str:
        """Post a refresh-token grant and install the new cache entry."""
        app_key, app_secret, refresh_token = load_credentials(self._credentials_file)
        body = urlencode(
            {
                'grant_type': _REFRESH_GRANT,
                'refresh_token': refresh_token,
                'client_id': app_key,
                'client_secret': app_secret,
            }
        ).encode('utf-8')
        status, response_body = self._transport(
            'POST',
            _TOKEN_URL,
            {'Content-Type': 'application/x-www-form-urlencoded'},
            body,
            120.0,
        )
        token = _parse_token_response(status, response_body)
        refresh_after = time.monotonic() + max(0.0, token.expires_in - _CACHE_REFRESH_LEAD_SEC)
        global _TOKEN_CACHE  # pylint: disable=global-statement
        _TOKEN_CACHE = _TokenCache(access_token=token.access_token, refresh_after_monotonic=refresh_after)
        _logger.info('Dropbox access token refreshed')
        return token.access_token


@dataclass(frozen=True)
class _TokenPayload:
    """Parsed token endpoint success body."""

    access_token: str
    expires_in: float


def _parse_token_response(status: int, response_body: bytes) -> _TokenPayload:
    """Map one token HTTP response to an access token or raise AuthConfigurationError."""
    try:
        payload: Any = json.loads(response_body.decode('utf-8'))
    except UnicodeError:
        raise AuthConfigurationError(AUTH_CONFIGURATION) from None
    except ValueError:
        raise AuthConfigurationError(AUTH_CONFIGURATION) from None
    except json.JSONDecodeError:
        raise AuthConfigurationError(AUTH_CONFIGURATION) from None
    if not isinstance(payload, dict):
        raise AuthConfigurationError(AUTH_CONFIGURATION)
    if status != 200:
        error = payload.get('error')
        if error == 'insufficient_scope':
            raise AuthConfigurationError(AUTH_CONFIGURATION_SCOPE)
        raise AuthConfigurationError(AUTH_CONFIGURATION)
    access_token = payload.get('access_token')
    expires_in = payload.get('expires_in')
    if not isinstance(access_token, str) or not access_token.strip():
        raise AuthConfigurationError(AUTH_CONFIGURATION)
    if not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise AuthConfigurationError(AUTH_CONFIGURATION)
    return _TokenPayload(access_token=access_token, expires_in=float(expires_in))
