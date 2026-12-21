# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Packaged runtime server trees ship inside the omcp source package."""

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.runtime.package import auth_proxy_root, servers_root
from tests import django_setup

django_setup.configure_django()

PROBE_SERVER = servers_root() / 'probe' / 'app' / 'server.py'


@tag('omcp')
class TestRuntimePackage(OTestCase):
    """First-party server sources are reachable from the installed package root."""

    def test_source_package_contains_probe_dockerfile(self) -> None:
        """Probe Docker build context lives under ``servers_root()``."""
        dockerfile = servers_root() / 'probe' / 'Dockerfile'
        self.assertTrue(dockerfile.is_file())
        self.assertTrue(PROBE_SERVER.is_file())

    def test_probe_server_reads_mcp_http_port(self) -> None:
        """Probe listens on ``MCP_HTTP_PORT`` instead of a fixed container port."""
        text = PROBE_SERVER.read_text(encoding='utf-8')
        self.assertIn('MCP_HTTP_PORT', text)
        self.assertNotIn('port=9198', text)

    def test_source_package_contains_first_party_dockerfiles(self) -> None:
        """Each first-party server and the auth proxy ship a Dockerfile."""
        for name in (
            'probe',
            'helm',
            'clickup',
            'obsidian',
            'gmail',
            'googledocs',
            'googledrive',
            'googlesheets',
            'googleslides',
            'dropbox',
        ):
            self.assertTrue(
                (servers_root() / name / 'Dockerfile').is_file(),
                msg=f'missing Dockerfile for {name}',
            )
        self.assertTrue((auth_proxy_root() / 'Dockerfile').is_file())

    def test_clickup_and_obsidian_servers_read_mcp_http_port(self) -> None:
        """ClickUp and Obsidian require ``MCP_HTTP_PORT`` instead of hardcoded listen ports."""
        clickup_text = (servers_root() / 'clickup' / 'app' / 'server.py').read_text(encoding='utf-8')
        obsidian_text = (servers_root() / 'obsidian' / 'app' / 'server.py').read_text(encoding='utf-8')
        for text in (clickup_text, obsidian_text):
            self.assertIn('MCP_HTTP_PORT', text)
            self.assertIn('MCP_HTTP_PORT must be set', text)
            self.assertNotIn("'9197'", text)
            self.assertNotIn("'9208'", text)
            self.assertNotIn("'9298'", text)

    def test_clickup_tree_is_not_named_local_clickup(self) -> None:
        """ClickUp sources live under ``clickup/``, not ``local_clickup/``."""
        self.assertTrue((servers_root() / 'clickup' / 'Dockerfile').is_file())
        self.assertFalse((servers_root() / 'local_clickup').exists())

    def test_auth_proxy_dockerfile_pins_mcp_proxy(self) -> None:
        """Auth-proxy image pins the upstream mcp-proxy release."""
        text = (auth_proxy_root() / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('ghcr.io/sparfenyuk/mcp-proxy:v0.12.0', text)
