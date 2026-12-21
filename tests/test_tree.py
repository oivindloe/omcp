# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Ensure the public omcp repository stays thin and consumer-ready."""

import subprocess
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

REPO_ROOT = Path(__file__).resolve().parents[1]

_FORBIDDEN_BASENAMES = frozenset({'servers.yml', 'docker-compose.yml', 'compose.yml'})

_ALLOWED_DOCKERFILE_PREFIXES = (
    'omcp/servers/',
    'omcp/auth_proxy/',
)

_FORBIDDEN_EXACT_PATHS = frozenset(
    {
        'scripts/check_license.py',
        'scripts/check_cleanliness.py',
        '.github/workflows/ci.yml',
    }
)


def _tracked_files() -> list[str]:
    """Return paths tracked in the omcp git repository."""
    completed = subprocess.run(
        ['git', 'ls-files'],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _forbidden_reason(path: str) -> str | None:
    """Return a short label when ``path`` must not appear in the public tree."""
    basename = path.rsplit('/', 1)[-1]
    if basename in _FORBIDDEN_BASENAMES:
        return basename
    if basename == 'Dockerfile' and not path.startswith(_ALLOWED_DOCKERFILE_PREFIXES):
        return 'Dockerfile outside packaged runtime trees'
    if path in _FORBIDDEN_EXACT_PATHS:
        return path
    if path == 'services/mcp' or path.startswith('services/mcp/'):
        return 'services/mcp'
    return None


@tag('omcp')
class TestPublicTree(OTestCase):
    """Tracked paths must stay public-safe while allowing the olib submodule."""

    def test_public_tree_allows_packaged_dockerfiles_and_forbids_servers_yml(self) -> None:
        """Tracked tree ships packaged runtime files and forbids personal ``servers.yml``."""
        tracked = _tracked_files()
        self.assertIn('olib', tracked)
        self.assertIn('.gitmodules', tracked)
        self.assertIn('omcp/catalog/default_servers.yml', tracked)
        self.assertIn('omcp/servers/probe/Dockerfile', tracked)

        for path in tracked:
            if path.rsplit('/', 1)[-1] == 'servers.yml':
                self.fail(f'tracked servers.yml is forbidden: {path}')

        violations: list[str] = []
        for path in tracked:
            reason = _forbidden_reason(path)
            if reason:
                violations.append(f'{path} ({reason})')
        self.assertEqual(
            violations,
            [],
            msg='forbidden paths in public tree: ' + ', '.join(violations),
        )
