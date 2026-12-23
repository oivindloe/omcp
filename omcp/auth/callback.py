# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Local OAuth callback listener on loopback port 9199."""

import http.server
import threading
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from omcp.auth.errors import AuthError
from omcp.auth.paths import CALLBACK_PORT

_SUCCESS_PAGE = b'<html><body><h1>Authorization complete</h1></body></html>'
_FAILURE_PAGE = b'<html><body><h1>Authorization failed</h1></body></html>'


def wait_for_callback(
    instance: str,
    state: str,
    *,
    port: int = CALLBACK_PORT,
    timeout_seconds: float = 300,
    on_listening: Callable[[], None] | None = None,
    cancel_event: threading.Event | None = None,
    shutdown_hook: dict[str, Callable[[], None]] | None = None,
) -> str:
    """Bind the callback port, wait for one matching redirect, and return the code."""
    expected_path = f'/auth/callback/{instance}'
    completed = threading.Event()
    result: dict[str, str] = {}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        """Handle one browser redirect for this login attempt."""

        def do_GET(self) -> None:
            """Validate path, state, and authorization code query parameters."""
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            code = _first_query_value(query, 'code')
            received_state = _first_query_value(query, 'state')
            if parsed.path != expected_path or not code or received_state != state:
                result['failure'] = f'OAuth callback did not match login for {instance}'
                self._respond(400, _FAILURE_PAGE)
            else:
                result['code'] = code
                self._respond(200, _SUCCESS_PAGE)
            completed.set()

        def log_message(
            self, format: str, *args: object
        ) -> None:  # noqa: A003 pylint: disable=redefined-builtin,arguments-differ,unused-argument
            """Suppress request logging for the short-lived local server."""

        def _respond(self, status: int, body: bytes) -> None:
            """Write a minimal HTML response with the given HTTP status."""
            self.send_response(status)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class _ReuseHTTPServer(http.server.HTTPServer):
        """Loopback callback server that allows immediate rebinding in tests."""

        allow_reuse_address = True

    try:
        server = _ReuseHTTPServer(('127.0.0.1', port), CallbackHandler)
    except OSError as exc:
        raise AuthError(f'could not listen for OAuth callback on 127.0.0.1:{port}') from exc

    if shutdown_hook is not None:
        shutdown_hook['shutdown'] = server.shutdown

    with server:
        if on_listening is not None:
            on_listening()
        deadline = time.monotonic() + timeout_seconds
        server.timeout = 0.25
        while not completed.is_set():
            if cancel_event is not None and cancel_event.is_set():
                try:
                    server.socket.close()
                except OSError:
                    pass
                raise AuthError(f'OAuth callback cancelled for {instance}')
            server.handle_request()
            if time.monotonic() >= deadline:
                raise AuthError(f'timed out waiting for OAuth callback for {instance}')
            if 'failure' in result:
                raise AuthError(result['failure'])

    if failure := result.get('failure'):
        raise AuthError(failure)
    code = result.get('code')
    if not code:
        raise AuthError(f'OAuth callback for {instance} did not return a code')
    return code


def _first_query_value(query: dict[str, list[str]], name: str) -> str | None:
    """Return the first non-empty value for one query parameter."""
    values = query.get(name, ())
    if not values:
        return None
    stripped = values[0].strip()
    return stripped if stripped else None
