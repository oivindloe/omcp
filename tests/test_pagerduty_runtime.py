# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Exercise PagerDuty catalog selection and generated runtime wiring."""

import io
import json
import os
import tempfile
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch

import yaml
from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.catalog import load_catalog_text, user_catalog_path
from omcp.cli import cli
from omcp.paths import config_home, state_home
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.plan import write_compose_plan
from omcp.runtime.requirements import check_selected_instance
from omcp.runtime.selection import resolve_working_set
from tests.django_setup import configure_django

configure_django()

_CATALOG = """\
servers:
  pagerduty-primary:
    type: pagerduty
    port: 9351
  pagerduty-eu:
    type: pagerduty
    port: 9352
    region: eu
    token_file: accounts/eu.token
  pagerduty-disabled:
    type: pagerduty
    port: 9353
    region: moon
profiles:
  default:
    - pagerduty-primary
    - pagerduty-eu
"""


@tag('omcp')
class TestPagerDutyRuntime(OTestCase):
    """Exercise the ordinary omcp runtime paths with two PagerDuty instances."""

    def setUp(self) -> None:
        """Create isolated catalog, credential and runtime directories."""
        super().setUp()
        tmp = self.enterContext(tempfile.TemporaryDirectory())  # pylint: disable=consider-using-with
        self.home = Path(tmp)
        self.enterContext(
            patch.dict(
                os.environ, HOME=tmp, XDG_CONFIG_HOME=str(self.home / 'cfg'), XDG_STATE_HOME=str(self.home / 'state')
            )
        )
        os.environ.pop('MCP_SERVERS', None)
        self.config = config_home()
        self.config.mkdir(parents=True)
        user_catalog_path(self.config).write_text(_CATALOG, encoding='utf-8')

    def _token(self, path: str, value: str) -> None:
        """Write a fixture token to a config-relative credential path."""
        destination = self.config / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(f'{value}\n', encoding='utf-8')

    def _cli(self, *args: str) -> tuple[int, str, str]:
        """Run the real CLI and capture both output streams."""
        err = io.StringIO()
        with self.captureStdout() as out, redirect_stderr(err):
            try:
                code = cli.main(list(args), standalone_mode=False)
            except SystemExit as exc:
                code = exc.code
        return int(code or 0), out.getvalue(), err.getvalue()

    def test_pagerduty_selection_and_auth(self) -> None:
        """Validate selected regions and follow existing credential and client config paths."""
        catalog = load_catalog_text(_CATALOG)
        names = resolve_working_set(catalog, profile='default', only=None, exclude=None, env_servers='')
        self.assertEqual(names, ['pagerduty-primary', 'pagerduty-eu'])
        for name in names:
            check_selected_instance(catalog.servers[name])
        for invalid in ('moon', 'EU', 'null', 'true', '[]'):
            with self.subTest(region=invalid):
                bad = load_catalog_text(_CATALOG.replace('moon', invalid)).servers['pagerduty-disabled']
                with self.assertRaises(RuntimePlanError):
                    check_selected_instance(bad)

        self._token('credentials/pagerduty-primary', 'fixture-token-primary')
        unused_fixture_key = 'unused-fixture-token'
        with patch.dict(os.environ, PAGERDUTY_USER_API_KEY=unused_fixture_key):
            code, out, _ = self._cli('auth', 'status')
            self.assertEqual(code, 0)
            self.assertIn('pagerduty-primary token_file present', out)
            self.assertIn('pagerduty-eu token_file missing', out)
            # Isolate Docker, host mounts and port availability from doctor selection.
            with ExitStack() as mocks:
                for name in (
                    'docker_cli_present',
                    'compose_plugin_ok',
                    'daemon_reachable',
                    'run_mount_check',
                    'bind_localhost_port',
                ):
                    mocks.enter_context(patch(f'omcp.doctor.{name}', return_value=True))
                code, out, stderr = self._cli('doctor')
            self.assertEqual(code, 0)
            self.assertIn('pagerduty-primary: ready', out)
            self.assertNotIn('pagerduty-eu: ready', out)
            self.assertIn('pagerduty-eu', stderr)

        code, out, _ = self._cli('--show-cursor')
        self.assertEqual(code, 0)
        config = json.loads(out)
        self.assertEqual(config['mcpServers']['pagerduty-primary']['url'], 'http://localhost:9351/mcp')
        self.assertEqual(config['mcpServers']['pagerduty-eu']['url'], 'http://localhost:9352/mcp')
        self.assertNotIn('pagerduty-disabled', config['mcpServers'])

    def test_pagerduty_instances_are_isolated(self) -> None:
        """Keep regional and credential settings separate and out of generated YAML."""
        tokens = ('fixture-token-primary', 'fixture-token-europe')
        self._token('credentials/pagerduty-primary', tokens[0])
        self._token('accounts/eu.token', tokens[1])
        catalog = load_catalog_text(_CATALOG)
        enabled = [catalog.servers[name] for name in ('pagerduty-primary', 'pagerduty-eu')]
        plan = write_compose_plan(enabled, config_home=self.config, state_home=state_home(), home=self.home)

        self.assertEqual(S_IMODE(plan.env_file.stat().st_mode), 0o600)
        env = plan.env_file.read_text()
        for server, region, token in zip(enabled, ('us', 'eu'), tokens, strict=True):
            path = plan.generated_dir / f'{server.name}.yml'
            fragment = path.read_text()
            (service,) = yaml.safe_load(fragment)['services'].values()
            self.assertEqual(service['ports'], [f'127.0.0.1:{server.port}:{server.port}'])
            self.assertEqual(service['build']['dockerfile'], 'pagerduty/Dockerfile')
            context = Path(service['build']['context'])
            self.assertTrue((context / service['build']['dockerfile']).is_file())
            self.assertEqual(
                {Path(item['path']) for item in service['develop']['watch']},
                {context / 'pagerduty', context / '_shared'},
            )
            prefix = 'OMCP_' + server.name.upper().replace('-', '_')
            self.assertEqual(service['environment']['PAGERDUTY_USER_API_KEY'], f'${{{prefix}_USER_API_KEY}}')
            self.assertEqual(service['environment']['PAGERDUTY_REGION'], f'${{{prefix}_REGION}}')
            self.assertIn(f'{prefix}_USER_API_KEY={token}', env)
            self.assertIn(f'{prefix}_REGION={region}', env)
            for value in tokens:
                self.assertNotIn(value, fragment)
        _, out, stderr = self._cli('auth', 'status')
        for value in tokens:
            self.assertNotIn(value, out + stderr)
