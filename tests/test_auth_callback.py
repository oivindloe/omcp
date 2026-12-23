# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the omcp OAuth callback listener on port 9199."""

import socket
import threading
import time
from urllib.error import HTTPError
from urllib.request import urlopen

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.callback import wait_for_callback  # noqa: E402
from omcp.auth.errors import AuthError  # noqa: E402
from omcp.auth.paths import CALLBACK_PORT  # noqa: E402


@tag('omcp')
class TestAuthCallback(OTestCase):
    """OAuth callback path, state, port, timeout, and busy-port handling."""

    def test_callback_returns_code_for_matching_path_and_state(self) -> None:
        """A matching callback URL returns the authorization ``code`` query value."""
        result: dict[str, str] = {}

        def receive_callback() -> None:
            result['code'] = wait_for_callback('my-instance', 'expected-state', port=CALLBACK_PORT)

        listener = threading.Thread(target=receive_callback, daemon=True)
        listener.start()
        time.sleep(0.15)
        url = (
            f'http://127.0.0.1:{CALLBACK_PORT}/auth/callback/my-instance' '?code=fixture-auth-code&state=expected-state'
        )
        with urlopen(url, timeout=2) as response:
            self.assertEqual(response.status, 200)
        listener.join(timeout=3)
        self.assertFalse(listener.is_alive())
        self.assertEqual(result['code'], 'fixture-auth-code')

    def test_callback_rejects_mismatched_state(self) -> None:
        """A callback with the wrong ``state`` raises ``AuthError``."""
        errors: list[BaseException] = []

        def receive_callback() -> None:
            try:
                wait_for_callback('my-instance', 'expected-state', port=CALLBACK_PORT, timeout_seconds=1.0)
            except BaseException as exc:  # noqa: BLE001 - test collects any wait failure
                errors.append(exc)

        listener = threading.Thread(target=receive_callback, daemon=True)
        listener.start()
        time.sleep(0.15)
        url = f'http://127.0.0.1:{CALLBACK_PORT}/auth/callback/my-instance' '?code=fixture-auth-code&state=wrong-state'
        with self.assertRaises(HTTPError):
            with urlopen(url, timeout=2):
                pass
        listener.join(timeout=3)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AuthError)

    def test_callback_rejects_wrong_path(self) -> None:
        """A callback on another instance path raises ``AuthError``."""
        errors: list[BaseException] = []

        def receive_callback() -> None:
            try:
                wait_for_callback('my-instance', 'expected-state', port=CALLBACK_PORT, timeout_seconds=1.0)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        listener = threading.Thread(target=receive_callback, daemon=True)
        listener.start()
        time.sleep(0.15)
        url = f'http://127.0.0.1:{CALLBACK_PORT}/auth/callback/other' '?code=fixture-auth-code&state=expected-state'
        with self.assertRaises(HTTPError):
            with urlopen(url, timeout=2):
                pass
        listener.join(timeout=3)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AuthError)

    def test_callback_busy_port_raises(self) -> None:
        """When the callback port is already bound, ``wait_for_callback`` raises ``AuthError``."""
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', CALLBACK_PORT))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        with self.assertRaises(AuthError):
            wait_for_callback('my-instance', 'state-value', port=CALLBACK_PORT, timeout_seconds=0.5)

    def test_callback_timeout_raises(self) -> None:
        """With no callback request, a short timeout raises ``AuthError``."""
        with self.assertRaises(AuthError):
            wait_for_callback('my-instance', 'state-value', port=CALLBACK_PORT, timeout_seconds=0.2)
