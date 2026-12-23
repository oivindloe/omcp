# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for Docker CLI and daemon probes used by runtime commands."""

import subprocess
from typing import cast
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

from omcp.runtime.docker import (  # noqa: E402
    COMPOSE_VERSION_TIMEOUT_SECONDS,
    DOCKER_INFO_TIMEOUT_SECONDS,
    require_docker,
)
from omcp.runtime.errors import RuntimePlanError


@tag('omcp')
class TestRequireDocker(OTestCase):
    """``require_docker`` probes the CLI, Compose plugin, and daemon."""

    def test_require_docker_raises_when_cli_missing(self) -> None:
        """Missing ``docker`` on PATH raises without calling subprocess."""
        with patch('omcp.runtime.docker.shutil.which', return_value=None):
            with patch('omcp.runtime.docker.subprocess.run') as mock_run:
                with self.assertRaises(RuntimePlanError) as ctx:
                    require_docker()
        self.assertIn('docker', str(ctx.exception))
        mock_run.assert_not_called()

    def test_require_docker_raises_when_compose_exits_nonzero(self) -> None:
        """A failed Compose version probe raises and need not call ``docker info``."""
        compose_result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'compose', 'version'],
            returncode=1,
            stdout='',
            stderr='',
        )
        with patch('omcp.runtime.docker.shutil.which', return_value='/usr/bin/docker'):
            with patch('omcp.runtime.docker.subprocess.run', return_value=compose_result) as mock_run:
                with self.assertRaises(RuntimePlanError) as ctx:
                    require_docker()
        self.assertIn('docker compose', str(ctx.exception))
        for call in mock_run.call_args_list:
            self.assertNotEqual(call.args[0], ['docker', 'info'])

    def test_require_docker_invokes_info_and_raises_when_info_exits_nonzero(self) -> None:
        """``docker info`` failure raises ``RuntimePlanError`` naming docker."""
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
            with patch('omcp.runtime.docker.subprocess.run', side_effect=_run_side_effect) as mock_run:
                with self.assertRaises(RuntimePlanError) as ctx:
                    require_docker()
        self.assertIn('docker', str(ctx.exception))
        recorded = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(['docker', 'info'], recorded)

    def test_require_docker_raises_when_info_times_out(self) -> None:
        """A timed-out ``docker info`` probe raises ``RuntimePlanError``."""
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
                timeout = cast(int, _kwargs.get('timeout', 30))
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
            raise AssertionError(f'unexpected argv {argv!r}')

        with patch('omcp.runtime.docker.shutil.which', return_value='/usr/bin/docker'):
            with patch('omcp.runtime.docker.subprocess.run', side_effect=_run_side_effect):
                with self.assertRaises(RuntimePlanError) as ctx:
                    require_docker()
        self.assertIn('docker', str(ctx.exception))

    def test_require_docker_uses_compose_and_info_timeouts(self) -> None:
        """Compose and daemon probes use the locked timeout values."""
        compose_ok: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'compose', 'version'],
            returncode=0,
            stdout='',
            stderr='',
        )
        info_ok: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=['docker', 'info'],
            returncode=0,
            stdout='',
            stderr='',
        )

        def _run_side_effect(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv == ['docker', 'compose', 'version']:
                return compose_ok
            if argv == ['docker', 'info']:
                return info_ok
            raise AssertionError(f'unexpected argv {argv!r}')

        with patch('omcp.runtime.docker.shutil.which', return_value='/usr/bin/docker'):
            with patch('omcp.runtime.docker.subprocess.run', side_effect=_run_side_effect) as mock_run:
                require_docker()
        compose_call = next(c for c in mock_run.call_args_list if c.args[0] == ['docker', 'compose', 'version'])
        info_call = next(c for c in mock_run.call_args_list if c.args[0] == ['docker', 'info'])
        self.assertEqual(compose_call.kwargs.get('timeout'), COMPOSE_VERSION_TIMEOUT_SECONDS)
        self.assertEqual(info_call.kwargs.get('timeout'), DOCKER_INFO_TIMEOUT_SECONDS)
