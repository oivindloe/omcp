# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Tests that omcp is wired as a public olib consumer."""

from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from olib.py.utils.module import importModuleFromPath
from tests import django_setup

django_setup.configure_django()

REPO_ROOT = Path(__file__).resolve().parents[1]
MANAGED_WORKFLOW = REPO_ROOT / '.github' / 'workflows' / 'olib-dev-test-all.yml'


@tag('omcp')
class TestConsumer(OTestCase):
    """Verify omcp ``config.py`` and managed CI match the public consumer contract."""

    def test_config_marks_omcp_public_apache_project(self) -> None:
        """``config.py`` marks omcp Apache-licensed, public, and on the light runner."""
        config = importModuleFromPath('config.py').Config
        self.assertEqual(config.license, 'apache')
        self.assertTrue(config.public)
        self.assertEqual(config.githubTestRunner, 'ol-base-oivindloe-light')

    def test_managed_workflow_uses_light_runner_and_olib_token(self) -> None:
        """Managed workflow runs on the light runner and checks out private olib."""
        workflow = MANAGED_WORKFLOW.read_text(encoding='utf-8')
        self.assertIn('ol-base-oivindloe-light', workflow)
        self.assertIn('OLIB_CHECKOUT_TOKEN', workflow)
        self.assertIn('orunr cleanliness check', workflow)
