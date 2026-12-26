# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for ``omcp doctor``."""

import io
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import click
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.cli import cli  # noqa: E402
from omcp.doctor import (  # noqa: E402
    MOUNT_TIMEOUT_SECONDS,
    bind_localhost_port,
    mount_check_argv,
    run_mount_check,
)
from omcp.paths import config_home, state_home

_PROBE_YAML = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""

_DUAL_PROBE_YAML = """\
servers:
  probe:
    type: probe
    port: 9298
  grafana-extra:
    type: grafana
    port: 9302
    url: https://doctor-test.invalid
profiles:
  default:
    - probe
    - grafana-extra
"""


def _bind_port(port: int) -> socket.socket:
    """Hold ``127.0.0.1:port`` until the returned socket is closed."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', port))
    return sock


def _listen_on_loopback(port: int) -> socket.socket:
    """Listen on ``127.0.0.1:port`` until the returned socket is closed."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', port))
    sock.listen(1)
    return sock


def _unused_loopback_port() -> int:
    """Return a currently unused loopback TCP port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@tag('omcp')
class TestBindLocalhostPort(OTestCase):
    """``bind_localhost_port`` distinguishes listeners from TIME-WAIT residue."""

    def test_free_port_returns_true(self) -> None:
        """An unused port is available."""
        port = _unused_loopback_port()
        self.assertTrue(bind_localhost_port(port))

    def test_bound_socket_without_listener_returns_false(self) -> None:
        """Another process holding the bind is treated as occupied."""
        port = _unused_loopback_port()
        holder = _bind_port(port)
        self.addCleanup(holder.close)
        self.assertFalse(bind_localhost_port(port))

    def test_listening_socket_returns_false(self) -> None:
        """A TCP listener on the port is occupied."""
        port = _unused_loopback_port()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', port))
        listener.listen(1)
        self.addCleanup(listener.close)
        self.assertFalse(bind_localhost_port(port))

    def test_timewait_after_listener_closes_returns_true(self) -> None:
        """TIME-WAIT without a listener does not fail the port check."""
        port = _unused_loopback_port()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', port))
        listener.listen(1)
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.connect(('127.0.0.1', port))
        accepted, _addr = listener.accept()
        accepted.shutdown(socket.SHUT_RDWR)
        accepted.close()
        client.close()
        listener.close()
        strict = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with self.assertRaises(OSError):
                strict.bind(('127.0.0.1', port))
        finally:
            strict.close()
        self.assertTrue(bind_localhost_port(port))


@tag('omcp')
class TestOmcpDoctor(OTestCase):
    """Doctor command checks Docker, bind mounts, and host ports."""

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
        os.environ.pop('XDG_CACHE_HOME', None)
        os.environ.pop('MCP_SERVERS', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

        for attr in (
            'docker_cli_present',
            'compose_plugin_ok',
            'daemon_reachable',
            'run_mount_check',
        ):
            patcher = patch(f'omcp.doctor.{attr}', return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _invoke(self, args: list[str]) -> tuple[int, str, str]:
        """Invoke the CLI and return exit code, stdout, and stderr."""
        stderr = io.StringIO()
        code = 0
        with (
            self.captureStdout() as stdout,
            redirect_stderr(stderr),
            patch.object(sys, 'argv', ['omcp', *args]),
        ):
            try:
                cli.main(args, standalone_mode=False)
            except SystemExit as exc:
                code = int(exc.code) if exc.code is not None else 0
            except click.ClickException as exc:
                code = exc.exit_code
        return code, stdout.getvalue(), stderr.getvalue()

    def _write_catalog(self, yaml_text: str) -> None:
        """Write a user catalog under the isolated config home."""
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / 'servers.yml').write_text(yaml_text, encoding='utf-8')

    def test_doctor_on_unsupported_platform_exits_before_docker(self) -> None:
        """Unsupported ``sys.platform`` exits before Docker probes or catalog writes."""
        with patch.object(sys, 'platform', 'win32'):
            with patch('omcp.doctor.docker_cli_present') as mock_cli:
                code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertNotEqual(code, 0)
        mock_cli.assert_not_called()
        self.assertFalse(config_home().exists())

    def test_doctor_writes_generic_catalog_when_missing(self) -> None:
        """Missing ``servers.yml`` is created from the packaged generic catalog."""
        code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0)
        servers_yml = config_home() / 'servers.yml'
        self.assertTrue(servers_yml.is_file())
        self.assertIn('probe', servers_yml.read_text(encoding='utf-8'))
        self.assertFalse(state_home().exists())

    def test_doctor_mount_check_uses_locked_docker_argv(self) -> None:
        """``run_mount_check`` runs the locked ``docker run`` argv and removes the marker."""
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)
        marker = cfg / '.doctor-mount'

        def _run_side_effect(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            text = marker.read_text(encoding='utf-8')
            return subprocess.CompletedProcess(argv, 0, text, '')

        with patch('omcp.doctor.subprocess.run', side_effect=_run_side_effect) as mock_run:
            passed = run_mount_check(cfg)
        self.assertTrue(passed)
        mock_run.assert_called_once()
        call = mock_run.call_args
        self.assertEqual(call.args[0], mount_check_argv(marker))
        self.assertEqual(call.kwargs.get('timeout'), MOUNT_TIMEOUT_SECONDS)
        self.assertFalse(marker.exists())

    def test_doctor_deletes_marker_after_failed_mount_check(self) -> None:
        """A failed mount check still deletes ``.doctor-mount``."""
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)
        failed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'run'],
            returncode=1,
            stdout='',
            stderr='',
        )
        with patch('omcp.doctor.subprocess.run', return_value=failed):
            passed = run_mount_check(cfg)
        self.assertFalse(passed)
        self.assertFalse((cfg / '.doctor-mount').exists())

    def test_only_probe_skips_unselected_fixture_port(self) -> None:
        """``--only probe`` bind-checks probe and skips an unselected fixture port."""
        self._write_catalog(_DUAL_PROBE_YAML)
        # Default profile also selects ``grafana-extra`` on 9302; ``--only probe`` must not check it.
        sock = _bind_port(9302)
        self.addCleanup(sock.close)
        code, _stdout, _stderr = self._invoke(['--only', 'probe', 'doctor'])
        self.assertEqual(code, 0, msg=_stderr)

    def test_reports_ready_and_skipped_instances_without_writing_state(self) -> None:
        """Probe can run even when another selected instance is missing credentials."""
        token_file = self.isolated_home / 'doctor-fixture-grafana.token'
        self._write_catalog(
            _DUAL_PROBE_YAML.replace(
                '    url:',
                f'    token_file: {token_file}\n    url:',
            )
        )
        code, stdout, stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=stderr)
        self.assertIn('probe: ready', stdout)
        self.assertNotIn('grafana-extra: ready', stdout)
        self.assertIn('skipping grafana-extra', stderr)
        self.assertIn(str(token_file), stderr)
        self.assertFalse(state_home().exists())

        fixture_value = 'doctor-fixture-secret-value'
        token_file.write_text(fixture_value + '\n', encoding='utf-8')
        code, stdout, stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=stderr)
        self.assertIn('grafana-extra: ready', stdout)
        self.assertNotIn(fixture_value, stdout + stderr)
        self.assertFalse(state_home().exists())

    def test_invalid_selected_instance_fails_before_docker(self) -> None:
        """Report selected catalog requirements the same way as runtime commands."""
        self._write_catalog(_DUAL_PROBE_YAML.replace('    url: https://doctor-test.invalid\n', ''))
        with patch('omcp.doctor.docker_cli_present') as mock_cli:
            code, _stdout, stderr = self._invoke(['doctor'])
        self.assertNotEqual(code, 0)
        self.assertIn('grafana-extra', stderr)
        self.assertIn('url', stderr)
        mock_cli.assert_not_called()

    def test_occupied_callback_port_makes_doctor_exit_nonzero(self) -> None:
        """Callback port ``9199`` must be free on the host during doctor."""
        self._write_catalog(_PROBE_YAML)
        sock = _listen_on_loopback(9199)
        self.addCleanup(sock.close)
        code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertNotEqual(code, 0)

    def test_occupied_selected_port_makes_doctor_exit_nonzero(self) -> None:
        """An occupied selected catalog port makes doctor exit non-zero."""
        self._write_catalog(_PROBE_YAML)
        sock = _listen_on_loopback(9298)
        self.addCleanup(sock.close)
        code, _stdout, stderr = self._invoke(['doctor'])
        self.assertNotEqual(code, 0)
        self.assertIn('probe', stderr)
        self.assertIn('9298', stderr)

    def test_doctor_does_not_invoke_compose_project(self) -> None:
        """Doctor does not start Compose project ``omcp``."""
        recorded: list[list[str]] = []
        cfg = config_home()
        cfg.mkdir(parents=True, exist_ok=True)

        def _record_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            recorded.append(list(argv))
            marker = cfg / '.doctor-mount'
            stdout = marker.read_text(encoding='utf-8') if marker.is_file() else ''
            return subprocess.CompletedProcess(argv, 0, stdout, '')

        with patch('omcp.doctor.subprocess.run', side_effect=_record_run):
            run_mount_check(cfg)
        self._write_catalog(_PROBE_YAML)
        with patch('omcp.doctor.subprocess.run', side_effect=_record_run):
            with patch('omcp.doctor.run_mount_check', wraps=run_mount_check):
                code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=_stderr)
        for argv in recorded:
            self.assertNotIn('up', argv)
            if '-p' in argv:
                self.assertIn('omcp', argv)
                self.assertNotIn('omcp-next', argv)

    def test_doctor_only_with_exclude_exits_before_docker(self) -> None:
        """``--only`` and ``--exclude`` together exit before Docker probes."""
        self._write_catalog(_PROBE_YAML)
        with patch('omcp.doctor.docker_cli_present') as mock_cli:
            code, _stdout, _stderr = self._invoke(['--only', 'probe', '--exclude', 'probe', 'doctor'])
        self.assertNotEqual(code, 0)
        mock_cli.assert_not_called()

    def _kubeconfig_path(self) -> Path:
        """Return the isolated ``$HOME/.kube/config`` path."""
        return self.isolated_home / '.kube' / 'config'

    def _write_kubeconfig(self, yaml_text: str) -> Path:
        """Write kubeconfig YAML under the isolated home."""
        path = self._kubeconfig_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml_text, encoding='utf-8')
        return path

    def test_missing_kubeconfig_exits_zero_and_leaves_file_uncreated(self) -> None:
        """Doctor stays successful when ``$HOME/.kube/config`` is absent."""
        self._write_catalog(_PROBE_YAML)
        path = self._kubeconfig_path()
        self.assertFalse(path.exists())
        code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=_stderr)
        self.assertFalse(path.exists())

    def test_kubeconfig_loopback_server_exits_zero_and_names_host(self) -> None:
        """Loopback cluster server hosts are reported on stderr without failing doctor."""
        self._write_catalog(_PROBE_YAML)
        kube_yaml = """\
clusters:
  - name: test
    cluster:
      server: https://127.0.0.1:6443
"""
        path = self._write_kubeconfig(kube_yaml)
        before = path.read_text(encoding='utf-8')
        code, _stdout, stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=stderr)
        self.assertIn('127.0.0.1', stderr)
        self.assertEqual(path.read_text(encoding='utf-8'), before)

    def test_kubeconfig_ipv6_loopback_server_exits_zero_and_names_host(self) -> None:
        """IPv6 loopback cluster server hosts are named on stderr."""
        self._write_catalog(_PROBE_YAML)
        self._write_kubeconfig(
            """\
clusters:
  - name: test
    cluster:
      server: https://[::1]:6443
""",
        )
        code, _stdout, stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=stderr)
        self.assertIn('::1', stderr)

    def test_kubeconfig_docker_internal_host_exits_zero_without_loopback_token(self) -> None:
        """Docker-internal Kubernetes hostnames do not emit loopback host tokens."""
        self._write_catalog(_PROBE_YAML)
        self._write_kubeconfig(
            """\
clusters:
  - name: test
    cluster:
      server: https://kubernetes.docker.internal:6443
""",
        )
        code, _stdout, stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=stderr)
        self.assertNotIn('127.0.0.1', stderr)
        self.assertNotIn('localhost', stderr)
        self.assertNotIn('::1', stderr)

    def test_unreadable_kubeconfig_exits_zero(self) -> None:
        """Non-mapping kubeconfig YAML produces a caution and doctor still exits zero."""
        self._write_catalog(_PROBE_YAML)
        self._write_kubeconfig('[]\n')
        code, _stdout, _stderr = self._invoke(['doctor'])
        self.assertEqual(code, 0, msg=_stderr)

    def test_spec2_spec3_and_spec4_commands_still_succeed(self) -> None:
        """Catalog and auth commands still succeed on the generic catalog."""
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
