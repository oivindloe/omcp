# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for Docker runtime commands on the omcp-next CLI."""

import io
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from typing import cast
from unittest.mock import patch

import click
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.cli import cli  # noqa: E402
from omcp.paths import config_home, state_home
from omcp.runtime.docker import compose_argv
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.plan import ComposePlan

_PROBE_YAML = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""


def _recorded_compose_argv(plan: ComposePlan, command: str, extra_args: list[str]) -> list[str]:
    """Mirror ``run_compose`` argv assembly for assertions."""
    argv = ['docker', 'compose', '-p', plan.project]
    if plan.env_file.is_file():
        argv.extend(['--env-file', str(plan.env_file)])
    for path in plan.compose_files:
        argv.extend(['-f', str(path)])
    argv.extend(compose_argv(command, extra_args))
    return argv


@tag('omcp')
class TestRuntimeCommands(OTestCase):
    """Runtime commands prepare compose plans and invoke Docker Compose."""

    isolated_home: Path

    def setUp(self) -> None:
        super().setUp()
        tmp_home = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp_home.cleanup)
        self.isolated_home = Path(tmp_home.name)
        self._saved_environ = os.environ.copy()
        os.environ['HOME'] = str(self.isolated_home)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('MCP_SERVERS', None)
        os.environ.pop('CLICKUP_ACCESS_TOKEN', None)
        os.environ.pop('SENTRY_ACCESS_TOKEN', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

        self.compose_calls: list[dict[str, object]] = []

        def _record_run_compose(plan: ComposePlan, command: str, extra_args: list[str]) -> None:
            self.compose_calls.append(
                {
                    'argv': _recorded_compose_argv(plan, command, extra_args),
                    'files': list(plan.compose_files),
                    'generated_dir': plan.generated_dir,
                },
            )

        patcher = patch('omcp.cli.run_compose', side_effect=_record_run_compose)
        self.mock_run_compose = patcher.start()
        self.addCleanup(patcher.stop)
        docker_patcher = patch('omcp.cli.require_docker')
        self.mock_require_docker = docker_patcher.start()
        self.addCleanup(docker_patcher.stop)

    def _last_argv(self) -> list[str]:
        """Return argv from the most recent mocked ``run_compose`` call."""
        return cast(list[str], self.compose_calls[-1]['argv'])

    def _last_files(self) -> list[Path]:
        """Return compose file paths from the most recent mocked call."""
        return cast(list[Path], self.compose_calls[-1]['files'])

    def _write_catalog(self, yaml_text: str) -> None:
        """Write a user catalog under the isolated config home."""
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / 'servers.yml').write_text(yaml_text, encoding='utf-8')

    def _invoke(self, args: list[str]) -> tuple[int, str, str]:
        """Invoke the CLI and return exit code, stdout, and stderr."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with patch.object(sys, 'argv', ['omcp-next', *args]):
                try:
                    with self.captureStdout() as out:
                        cli.main(args, standalone_mode=False)
                    stdout.write(out.getvalue())
                except SystemExit as exc:
                    code = int(exc.code) if exc.code is not None else 0
                    return code, stdout.getvalue(), stderr.getvalue()
                except click.ClickException as exc:
                    return exc.exit_code, stdout.getvalue(), stderr.getvalue()
        return 0, stdout.getvalue(), stderr.getvalue()

    def test_up_detached_generates_probe_compose_and_omits_watch(self) -> None:
        """Detached ``up`` passes remove-orphans without watch and generates probe compose."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['up', '-d'])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.compose_calls), 1)
        argv = self._last_argv()
        self.assertIn('up', argv)
        self.assertIn('-d', argv)
        self.assertIn('--remove-orphans', argv)
        self.assertNotIn('--watch', argv)
        probe_yml = state_home() / 'generated' / 'probe.yml'
        self.assertTrue(probe_yml.is_file())
        self.assertIn('127.0.0.1:9298', probe_yml.read_text(encoding='utf-8'))

    def test_attached_up_adds_watch(self) -> None:
        """Attached ``up`` inserts ``--watch`` after ``--remove-orphans``."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['up'])
        self.assertEqual(code, 0)
        argv = self._last_argv()
        self.assertIn('--watch', argv)

    def test_down_targets_project_omcp_next(self) -> None:
        """``down`` targets the omcp-next Compose project."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['down'])
        self.assertEqual(code, 0)
        argv = self._last_argv()
        self.assertIn('-p', argv)
        self.assertIn('omcp-next', argv)
        self.assertIn('down', argv)

    def test_runtime_commands_do_not_use_local_mcp(self) -> None:
        """Runtime compose argv and generated files avoid the legacy compose project."""
        self._write_catalog(_PROBE_YAML)
        legacy_project = 'local' + '-mcp'
        code, _stdout, _stderr = self._invoke(['up', '-d'])
        self.assertEqual(code, 0)
        argv_text = ' '.join(str(item) for item in self._last_argv())
        self.assertNotIn(legacy_project, argv_text)
        for path in self._last_files():
            text = Path(path).read_text(encoding='utf-8')
            self.assertNotIn(legacy_project, text)

    def test_only_with_exclude_exits_nonzero(self) -> None:
        """``--only`` and ``--exclude`` together exit before Docker runs."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['--only', 'probe', '--exclude', 'probe', 'up', '-d'])
        self.assertNotEqual(code, 0)
        self.mock_run_compose.assert_not_called()
        self.mock_require_docker.assert_not_called()

    def test_missing_docker_exits_nonzero(self) -> None:
        """Missing Docker exits non-zero without a traceback."""
        self._write_catalog(_PROBE_YAML)
        self.mock_require_docker.side_effect = RuntimePlanError('docker not found on PATH')
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with patch.object(sys, 'argv', ['omcp-next', 'up', '-d']):
                with self.assertRaises(SystemExit) as raised:
                    with self.captureStdout():
                        cli.main(['up', '-d'], standalone_mode=False)
        self.assertNotEqual(raised.exception.code, 0)
        self.assertNotIn('Traceback', stderr.getvalue())

    def test_invalid_token_file_pointer_exits_without_traceback(self) -> None:
        """Non-string ``token_file`` values exit with a short message and no traceback."""
        self._write_catalog(
            """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://grafana.example.test
    token_file: 12345
profiles:
  default:
    - grafana
""",
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with patch.object(sys, 'argv', ['omcp-next', 'up', '-d']):
                with self.assertRaises(SystemExit) as raised:
                    with self.captureStdout():
                        cli.main(['up', '-d'], standalone_mode=False)
        self.assertNotEqual(raised.exception.code, 0)
        err = stderr.getvalue()
        self.assertIn('grafana', err)
        self.assertNotIn('Traceback', err)
        self.mock_run_compose.assert_not_called()

    def test_selected_grafana_without_url_exits_before_docker(self) -> None:
        """Selected Grafana without ``url`` fails validation before Docker."""
        self._write_catalog(
            """\
servers:
  grafana:
    type: grafana
    port: 9190
profiles:
  default:
    - grafana
""",
        )
        code, _stdout, _stderr = self._invoke(['up', '-d'])
        self.assertNotEqual(code, 0)
        self.mock_run_compose.assert_not_called()
        self.mock_require_docker.assert_not_called()

    def test_missing_token_file_skips_instance_and_still_starts_probe(self) -> None:
        """Missing Grafana token skips that instance while probe still starts."""
        self._write_catalog(
            """\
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
""",
        )
        code, _stdout, stderr = self._invoke(['up', '-d'])
        self.assertEqual(code, 0)
        generated = state_home() / 'generated'
        self.assertTrue((generated / 'probe.yml').is_file())
        self.assertFalse((generated / 'grafana.yml').exists())
        self.assertIn('grafana', stderr)

    def test_restart_rewrites_unique_shorthand(self) -> None:
        """``restart`` rewrites a unique shorthand to the Compose service name."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['restart', 'probe'])
        self.assertEqual(code, 0)
        argv = self._last_argv()
        self.assertIn('probe-mcp', argv)

    def test_restart_rejects_ambiguous_shorthand(self) -> None:
        """Ambiguous restart queries exit non-zero."""
        self._write_catalog(
            """\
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
    - grafana-dev
""",
        )
        code, _stdout, _stderr = self._invoke(['restart', 'grafana'])
        self.assertNotEqual(code, 0)
        self.mock_run_compose.assert_not_called()

    def test_show_cursor_prints_generic_probe_url_without_creating_state_home(self) -> None:
        """``--show-cursor`` prints probe wiring without creating runtime state."""
        self._write_catalog(_PROBE_YAML)
        code, stdout, _stderr = self._invoke(['--show-cursor'])
        self.assertEqual(code, 0)
        self.assertIn('http://localhost:9298/mcp', stdout)
        self.assertFalse(state_home().exists())
        self.mock_run_compose.assert_not_called()

    def test_show_claude_prints_generic_probe_url(self) -> None:
        """``--show-claude`` prints probe wiring for the selected profile."""
        self._write_catalog(_PROBE_YAML)
        code, stdout, _stderr = self._invoke(['--show-claude'])
        self.assertEqual(code, 0)
        self.assertIn('http://localhost:9298/mcp', stdout)

    def test_rebuild_is_detached_up_build_force_recreate(self) -> None:
        """``rebuild`` becomes detached up with build and force-recreate flags."""
        self._write_catalog(_PROBE_YAML)
        code, _stdout, _stderr = self._invoke(['rebuild', 'probe'])
        self.assertEqual(code, 0)
        argv = self._last_argv()
        self.assertIn('-d', argv)
        self.assertIn('--build', argv)
        self.assertIn('--force-recreate', argv)

    def test_spec2_and_spec3_commands_still_succeed(self) -> None:
        """Catalog and auth commands still exit zero on the generic catalog."""
        self._write_catalog(_PROBE_YAML)
        for args in (
            ['identity'],
            ['init'],
            ['list-servers'],
            ['list-profiles'],
            ['auth', 'status'],
        ):
            code, _stdout, _stderr = self._invoke(args)
            self.assertEqual(code, 0, msg=f'failed for {args!r}')


@tag('omcp')
class TestRuntimeCommandsDockerGate(OTestCase):
    """Runtime commands call the real ``require_docker`` probe chain."""

    isolated_home: Path

    def setUp(self) -> None:
        super().setUp()
        tmp_home = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp_home.cleanup)
        self.isolated_home = Path(tmp_home.name)
        self._saved_environ = os.environ.copy()
        os.environ['HOME'] = str(self.isolated_home)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('MCP_SERVERS', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

        patcher = patch('omcp.cli.run_compose')
        self.mock_run_compose = patcher.start()
        self.addCleanup(patcher.stop)

    def _write_catalog(self, yaml_text: str) -> None:
        """Write a user catalog under the isolated config home."""
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / 'servers.yml').write_text(yaml_text, encoding='utf-8')

    def _invoke(self, args: list[str]) -> tuple[int, str, str]:
        """Invoke the CLI and return exit code, stdout, and stderr."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with patch.object(sys, 'argv', ['omcp-next', *args]):
                try:
                    with self.captureStdout() as out:
                        cli.main(args, standalone_mode=False)
                    stdout.write(out.getvalue())
                except SystemExit as exc:
                    code = int(exc.code) if exc.code is not None else 0
                    return code, stdout.getvalue(), stderr.getvalue()
                except click.ClickException as exc:
                    return exc.exit_code, stdout.getvalue(), stderr.getvalue()
        return 0, stdout.getvalue(), stderr.getvalue()

    def test_up_exits_before_compose_when_docker_info_fails(self) -> None:
        """``up`` exits non-zero when the daemon probe fails and skips Compose."""
        self._write_catalog(_PROBE_YAML)
        compose_ok: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'compose', 'version'],
            returncode=0,
            stdout='',
            stderr='',
        )
        info_fail: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'info'],
            returncode=1,
            stdout='',
            stderr='',
        )

        def _run_side_effect(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv == ['docker', 'compose', 'version']:
                return compose_ok
            if argv == ['docker', 'info']:
                return info_fail
            raise AssertionError(f'unexpected argv {argv!r}')

        with patch('omcp.runtime.docker.shutil.which', return_value='/usr/bin/docker'):
            with patch('omcp.runtime.docker.subprocess.run', side_effect=_run_side_effect):
                code, _stdout, stderr = self._invoke(['up', '-d'])
        self.assertNotEqual(code, 0)
        self.mock_run_compose.assert_not_called()
        self.assertNotIn('Traceback', stderr)

    def test_selected_grafana_without_url_exits_before_docker_info(self) -> None:
        """Selected Grafana without ``url`` fails validation before ``docker info``."""
        self._write_catalog(
            """\
servers:
  grafana:
    type: grafana
    port: 9190
profiles:
  default:
    - grafana
""",
        )
        compose_ok: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'compose', 'version'],
            returncode=0,
            stdout='',
            stderr='',
        )

        def _run_side_effect(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv == ['docker', 'compose', 'version']:
                return compose_ok
            if argv == ['docker', 'info']:
                raise AssertionError('docker info should not run')
            raise AssertionError(f'unexpected argv {argv!r}')

        with patch('omcp.runtime.docker.subprocess.run', side_effect=_run_side_effect) as mock_run:
            code, _stdout, _stderr = self._invoke(['up', '-d'])
        self.assertNotEqual(code, 0)
        self.mock_run_compose.assert_not_called()
        for call in mock_run.call_args_list:
            self.assertNotEqual(call.args[0], ['docker', 'info'])
