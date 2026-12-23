# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for the public omcp catalog loader."""

import os
import stat
import tempfile
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.catalog import (  # noqa: E402
    CatalogError,
    ServerInstance,
    ensure_user_catalog,
    load_catalog,
    load_catalog_text,
    packaged_catalog_bytes,
    profiles_for_server,
    service_name,
)


def _probe_fixture() -> str:
    """Minimal valid catalog with probe on 9298 and profile default."""
    return """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
  other:
    - probe
"""


@tag('omcp')
class TestOmcpCatalogLoader(OTestCase):
    """Structural validation and parsing for catalog YAML."""

    def test_load_catalog_text_reads_probe_fixture(self) -> None:
        """A probe fixture loads with the expected server and profiles."""
        catalog = load_catalog_text(_probe_fixture())
        probe = catalog.servers['probe']
        self.assertEqual(probe.name, 'probe')
        self.assertEqual(probe.type_name, 'probe')
        self.assertEqual(probe.port, 9298)
        self.assertEqual(catalog.profiles['default'], ('probe',))
        self.assertIn('default', catalog.profiles)
        self.assertIn('other', catalog.profiles)

    def test_loader_keeps_type_specific_keys_unexpanded(self) -> None:
        """Type-specific keys remain literal strings without tilde expansion."""
        text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    vault: ~/example
profiles:
  default:
    - grafana
"""
        catalog = load_catalog_text(text)
        self.assertEqual(catalog.servers['grafana'].config['vault'], '~/example')

    def test_loader_accepts_oauth_product_name(self) -> None:
        """OAuth instances may use arbitrary non-empty product names."""
        text = """\
servers:
  fpa-circuit:
    type: oauth
    port: 9195
profiles:
  default:
    - fpa-circuit
"""
        catalog = load_catalog_text(text)
        self.assertIn('fpa-circuit', catalog.servers)

    def test_loader_rejects_port_9199(self) -> None:
        """Port 9199 is reserved for the OAuth callback listener."""
        text = """\
servers:
  probe-9199:
    type: probe
    port: 9199
profiles:
  default:
    - probe-9199
"""
        with self.assertRaisesRegex(CatalogError, r'probe-9199.*9199'):
            load_catalog_text(text)

    def test_loader_accepts_port_9198(self) -> None:
        """Port 9198 remains valid for catalog instances."""
        text = """\
servers:
  probe-9198:
    type: probe
    port: 9198
profiles:
  default:
    - probe-9198
"""
        catalog = load_catalog_text(text)
        self.assertEqual(catalog.servers['probe-9198'].port, 9198)

    def test_loader_accepts_port_9299(self) -> None:
        """Port 9299 is allowed for catalog instances after cutover."""
        text = """\
servers:
  probe-9299:
    type: probe
    port: 9299
profiles:
  default:
    - probe-9299
"""
        catalog = load_catalog_text(text)
        self.assertEqual(catalog.servers['probe-9299'].port, 9299)

    def test_service_name_for_type_suffix_and_oauth(self) -> None:
        """Compose service names follow type, suffix, and oauth instance rules."""
        grafana = ServerInstance(name='grafana', type_name='grafana', port=9190, config={})
        grafana_dev = ServerInstance(name='grafana-dev', type_name='grafana', port=9191, config={})
        notes = ServerInstance(name='notes', type_name='oauth', port=9195, config={'url': 'https://x.test/mcp'})
        self.assertEqual(service_name(grafana), 'grafana-mcp')
        self.assertEqual(service_name(grafana_dev), 'grafana-mcp-dev')
        self.assertEqual(service_name(notes), 'notes-mcp')

    def test_loader_accepts_google_type_without_identity(self) -> None:
        """Grafana-shaped servers load extra keys without an identity field."""
        text = """\
servers:
  grafana:
    type: grafana
    port: 9191
    url: https://example.test
    token_file: /tmp/token
profiles:
  default:
    - grafana
"""
        catalog = load_catalog_text(text)
        inst = catalog.servers['grafana']
        self.assertEqual(inst.type_name, 'grafana')
        self.assertEqual(inst.config['url'], 'https://example.test')
        self.assertEqual(inst.config['token_file'], '/tmp/token')

    def test_loader_rejects_missing_default_profile(self) -> None:
        """A catalog without profile default is invalid."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  work:
    - probe
"""
        with self.assertRaises(CatalogError):
            load_catalog_text(text)

    def test_loader_rejects_duplicate_ports(self) -> None:
        """Two servers may not share a port."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  probe-b:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""
        with self.assertRaisesRegex(CatalogError, r'duplicate port 9298'):
            load_catalog_text(text)

    def test_loader_rejects_unknown_profile_member(self) -> None:
        """Profile members must name declared servers."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - missing
"""
        with self.assertRaises(CatalogError):
            load_catalog_text(text)

    def test_loader_rejects_non_integer_port(self) -> None:
        """String ports are rejected."""
        text = """\
servers:
  probe:
    type: probe
    port: "9298"
profiles:
  default:
    - probe
"""
        with self.assertRaises(CatalogError):
            load_catalog_text(text)

    def test_loader_rejects_boolean_port(self) -> None:
        """Boolean YAML ports are rejected because bool is a subclass of int."""
        text = """\
servers:
  probe:
    type: probe
    port: true
profiles:
  default:
    - probe
"""
        with self.assertRaises(CatalogError):
            load_catalog_text(text)

    def test_loader_rejects_mismatched_instance_id(self) -> None:
        """Instance names must match the type-name rule."""
        text = """\
servers:
  grafana:
    type: probe
    port: 9298
profiles:
  default:
    - grafana
"""
        with self.assertRaises(CatalogError):
            load_catalog_text(text)

    def test_loader_rejects_invalid_yaml(self) -> None:
        """Broken YAML raises CatalogError."""
        with self.assertRaises(CatalogError):
            load_catalog_text('servers: [')

    def test_load_catalog_wraps_unreadable_path(self) -> None:
        """Disk read failures become CatalogError for the CLI short-error contract."""
        with tempfile.TemporaryDirectory() as tmp:
            catalog_path = Path(tmp) / 'servers.yml'
            catalog_path.mkdir()
            with self.assertRaises(CatalogError):
                load_catalog(catalog_path)

    def test_profiles_for_server_keeps_profile_file_order(self) -> None:
        """``profiles_for_server`` lists profiles in mapping file order."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  first:
    - probe
  second:
    - probe
  default:
    - probe
"""
        catalog = load_catalog_text(text)
        self.assertEqual(profiles_for_server(catalog, 'probe'), ('first', 'second', 'default'))


@tag('omcp')
class TestOmcpPackagedCatalog(OTestCase):
    """Packaged generic catalog and ensure-user-catalog behavior."""

    def test_packaged_catalog_is_probe_on_scratch_port(self) -> None:
        """The packaged bytes describe a single probe server outside port range 9190–9217."""
        catalog = load_catalog_text(packaged_catalog_bytes().decode('utf-8'))
        self.assertEqual(set(catalog.servers.keys()), {'probe'})
        probe = catalog.servers['probe']
        self.assertEqual(probe.type_name, 'probe')
        self.assertEqual(probe.port, 9298)
        self.assertFalse(9190 <= probe.port <= 9217)
        self.assertEqual(catalog.profiles['default'], ('probe',))
        self.assertEqual(probe.config, {})

    def test_ensure_user_catalog_writes_generic_file_when_missing(self) -> None:
        """Missing user catalog is created with packaged bytes and expected modes."""
        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / 'cfg'
            path = ensure_user_catalog(config_home)
            self.assertEqual(path, config_home / 'servers.yml')
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), packaged_catalog_bytes())
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(os.stat(config_home).st_mode), 0o755)

    def test_ensure_user_catalog_leaves_existing_file_unchanged(self) -> None:
        """An existing user catalog is never overwritten."""
        custom = b'servers:\n  custom:\n    type: probe\n    port: 9200\nprofiles:\n  default:\n    - custom\n'
        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / 'cfg'
            config_home.mkdir(parents=True)
            catalog_path = config_home / 'servers.yml'
            catalog_path.write_bytes(custom)
            ensure_user_catalog(config_home)
            self.assertEqual(catalog_path.read_bytes(), custom)
