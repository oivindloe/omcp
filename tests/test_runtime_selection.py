# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for omcp-next runtime instance selection."""

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.catalog import load_catalog_text
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.selection import resolve_working_set
from tests import django_setup

django_setup.configure_django()


def _probe_fixture() -> str:
    """Minimal generic catalog with probe on scratch port 9298."""
    return """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""


@tag('omcp')
class TestRuntimeSelection(OTestCase):
    """Selection precedence, expansion, and validation."""

    def test_profile_default_selects_profile_members_only(self) -> None:
        """Profile members win over other catalog servers not in that profile."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - probe
"""
        catalog = load_catalog_text(text)
        selected = resolve_working_set(
            catalog,
            profile='default',
            only=None,
            exclude=None,
            env_servers='',
        )
        self.assertEqual(selected, ['probe'])

    def test_profile_member_does_not_expand_type_name(self) -> None:
        """Profile lists name instances literally; type expansion applies only to --only / MCP_SERVERS."""
        text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://a.test
  grafana-dev:
    type: grafana
    port: 9191
    url: https://b.test
profiles:
  default:
    - grafana
"""
        catalog = load_catalog_text(text)
        selected = resolve_working_set(
            catalog,
            profile='default',
            only=None,
            exclude=None,
            env_servers='',
        )
        self.assertEqual(selected, ['grafana'])

    def test_only_expands_type_name_to_every_instance(self) -> None:
        """A type token expands to every instance of that type in catalog order."""
        text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://a.test
  grafana-dev:
    type: grafana
    port: 9191
    url: https://b.test
profiles:
  default:
    - grafana
"""
        catalog = load_catalog_text(text)
        selected = resolve_working_set(
            catalog,
            profile='default',
            only='grafana',
            exclude=None,
            env_servers='',
        )
        self.assertEqual(selected, ['grafana', 'grafana-dev'])

    def test_mcp_servers_used_when_only_omitted(self) -> None:
        """``MCP_SERVERS`` applies when ``--only`` is omitted."""
        catalog = load_catalog_text(_probe_fixture())
        selected = resolve_working_set(
            catalog,
            profile='default',
            only=None,
            exclude=None,
            env_servers='probe',
        )
        self.assertEqual(selected, ['probe'])

    def test_only_beats_mcp_servers(self) -> None:
        """``--only`` wins over a non-empty ``MCP_SERVERS``."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - probe
    - grafana
"""
        catalog = load_catalog_text(text)
        selected = resolve_working_set(
            catalog,
            profile='default',
            only='probe',
            exclude=None,
            env_servers='grafana',
        )
        self.assertEqual(selected, ['probe'])

    def test_exclude_removes_expanded_instances(self) -> None:
        """``--exclude`` removes instances after the base set is chosen."""
        text = """\
servers:
  probe:
    type: probe
    port: 9298
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - probe
    - grafana
"""
        catalog = load_catalog_text(text)
        selected = resolve_working_set(
            catalog,
            profile='default',
            only=None,
            exclude='grafana',
            env_servers='',
        )
        self.assertEqual(selected, ['probe'])

    def test_only_with_exclude_raises(self) -> None:
        """``--only`` and ``--exclude`` together are rejected."""
        catalog = load_catalog_text(_probe_fixture())
        with self.assertRaises(RuntimePlanError):
            resolve_working_set(
                catalog,
                profile='default',
                only='probe',
                exclude='probe',
                env_servers='',
            )

    def test_unknown_profile_raises(self) -> None:
        """An unknown profile name fails before instance expansion."""
        catalog = load_catalog_text(_probe_fixture())
        with self.assertRaises(RuntimePlanError):
            resolve_working_set(
                catalog,
                profile='missing',
                only=None,
                exclude=None,
                env_servers='',
            )

    def test_unknown_token_raises(self) -> None:
        """Unknown selection tokens fail with a short message."""
        catalog = load_catalog_text(_probe_fixture())
        with self.assertRaises(RuntimePlanError):
            resolve_working_set(
                catalog,
                profile='default',
                only='not-a-server',
                exclude=None,
                env_servers='',
            )

    def test_empty_selection_raises(self) -> None:
        """Excluding every selected instance is an empty working set."""
        catalog = load_catalog_text(_probe_fixture())
        with self.assertRaises(RuntimePlanError):
            resolve_working_set(
                catalog,
                profile='default',
                only=None,
                exclude='probe',
                env_servers='',
            )
