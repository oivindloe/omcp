# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for required catalog keys on selected runtime instances."""

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.catalog import load_catalog_text
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.requirements import check_selected_instance
from tests import django_setup

django_setup.configure_django()


@tag('omcp')
class TestRuntimeRequirements(OTestCase):
    """Unknown types and missing required keys fail before Docker."""

    def test_selected_unknown_type_raises(self) -> None:
        """A selected instance with an unknown type is rejected."""
        text = """\
servers:
  custom-mcp:
    type: custom-mcp
    port: 9270
profiles:
  default:
    - custom-mcp
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['custom-mcp'])

    def test_grafana_without_url_raises(self) -> None:
        """Grafana requires a non-empty ``url`` when selected."""
        text = """\
servers:
  grafana:
    type: grafana
    port: 9190
profiles:
  default:
    - grafana
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['grafana'])

    def test_clickup_without_workspace_id_raises(self) -> None:
        """ClickUp requires ``workspace_id`` when selected."""
        text = """\
servers:
  clickup:
    type: clickup
    port: 9192
profiles:
  default:
    - clickup
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['clickup'])

    def test_google_row_without_identity_raises(self) -> None:
        """Selected Google instances must declare ``identity``."""
        text = """\
servers:
  gmail:
    type: gmail
    port: 9193
profiles:
  default:
    - gmail
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['gmail'])

    def test_user_identity_on_googlesheets_raises(self) -> None:
        """Sheets-family types reject ``identity: user``."""
        text = """\
servers:
  googlesheets:
    type: googlesheets
    port: 9194
    identity: user
profiles:
  default:
    - googlesheets
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['googlesheets'])

    def test_obsidian_without_vault_raises(self) -> None:
        """Obsidian requires a non-empty ``vault`` path when selected."""
        text = """\
servers:
  obsidian:
    type: obsidian
    port: 9200
profiles:
  default:
    - obsidian
"""
        catalog = load_catalog_text(text)
        with self.assertRaises(RuntimePlanError):
            check_selected_instance(catalog.servers['obsidian'])

    def test_helm_omitted_allowed_contexts_is_valid(self) -> None:
        """Helm may omit ``allowed_contexts`` (means every kubeconfig context)."""
        text = """\
servers:
  helm:
    type: helm
    port: 9188
profiles:
  default:
    - helm
"""
        catalog = load_catalog_text(text)
        check_selected_instance(catalog.servers['helm'])

    def test_posthog_omitted_url_is_valid(self) -> None:
        """PostHog may omit ``url`` (runtime supplies the default upstream)."""
        text = """\
servers:
  posthog:
    type: posthog
    port: 9195
profiles:
  default:
    - posthog
"""
        catalog = load_catalog_text(text)
        check_selected_instance(catalog.servers['posthog'])
