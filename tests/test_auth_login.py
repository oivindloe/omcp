# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for PKCE helpers and hosted MCP OAuth discovery."""

import base64
import hashlib
from unittest.mock import Mock, patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.auth.discovery import discover_hosted_endpoints  # noqa: E402
from omcp.auth.errors import AuthError  # noqa: E402
from omcp.auth.pkce import generate_pkce  # noqa: E402


@tag('omcp')
class TestAuthLoginHelpers(OTestCase):
    """PKCE generation and hosted endpoint discovery."""

    def test_pkce_challenge_is_s256(self) -> None:
        """Challenge is unpadded base64url SHA-256 of the verifier; method is ``S256``."""
        verifier, challenge, method = generate_pkce()
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest())
            .rstrip(b'=')
            .decode(
                'ascii',
            )
        )
        self.assertEqual(challenge, expected)
        self.assertEqual(method, 'S256')

    @patch('omcp.auth.discovery.httpx.get')
    def test_discover_hosted_endpoints_reads_metadata(self, get: Mock) -> None:
        """Protected-resource and authorization-server metadata yield OAuth endpoints."""
        protected_resource = Mock()
        protected_resource.json.return_value = {
            'authorization_servers': ['https://login.example.test'],
        }
        authorization_server = Mock()
        authorization_server.json.return_value = {
            'authorization_endpoint': 'https://login.example.test/authorize',
            'token_endpoint': 'https://login.example.test/token',
            'registration_endpoint': 'https://login.example.test/register',
        }
        get.side_effect = [protected_resource, authorization_server]

        endpoints = discover_hosted_endpoints(
            'https://mcp.example.test/mcp',
            type_name='oauth',
            instance='example',
        )

        self.assertEqual(endpoints.authorization_endpoint, 'https://login.example.test/authorize')
        self.assertEqual(endpoints.token_endpoint, 'https://login.example.test/token')
        self.assertEqual(endpoints.registration_endpoint, 'https://login.example.test/register')

    @patch('omcp.auth.discovery.httpx.get')
    def test_attio_discovery_failure_uses_static_fallback(self, get: Mock) -> None:
        """When discovery GETs fail for ``attio``, static Attio endpoints are used."""
        get.side_effect = OSError('network down')

        endpoints = discover_hosted_endpoints(
            'https://mcp.attio.com/mcp',
            type_name='attio',
            instance='attio',
        )

        self.assertEqual(endpoints.authorization_endpoint, 'https://app.attio.com/authorize')
        self.assertEqual(endpoints.token_endpoint, 'https://app.attio.com/oauth/token')

    @patch('omcp.auth.discovery.httpx.get')
    def test_non_attio_discovery_failure_raises(self, get: Mock) -> None:
        """Discovery failure for non-``attio`` hosted types raises ``AuthError``."""
        get.side_effect = OSError('network down')

        with self.assertRaises(AuthError):
            discover_hosted_endpoints(
                'https://mcp.example.test/mcp',
                type_name='oauth',
                instance='my-oauth',
            )
