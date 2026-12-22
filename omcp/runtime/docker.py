# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Invoke Docker Compose for a generated runtime plan."""

import shutil
import subprocess  # nosec B404 - fixed docker compose argv, not a shell

from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.plan import ComposePlan

COMPOSE_VERSION_TIMEOUT_SECONDS = 15
DOCKER_INFO_TIMEOUT_SECONDS = 30


def docker_cli_present() -> bool:
    """Return True when ``docker`` is on PATH."""
    return shutil.which('docker') is not None


def compose_plugin_ok() -> bool:
    """Return True when ``docker compose version`` exits 0 within 15 seconds."""
    try:
        result = subprocess.run(  # nosec B603 B607 - fixed docker argv
            ['docker', 'compose', 'version'],
            capture_output=True,
            text=True,
            check=False,
            timeout=COMPOSE_VERSION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return False
    return result.returncode == 0


def daemon_reachable() -> bool:
    """Return True when ``docker info`` exits 0 within 30 seconds."""
    try:
        result = subprocess.run(  # nosec B603 B607 - fixed docker argv
            ['docker', 'info'],
            capture_output=True,
            text=True,
            check=False,
            timeout=DOCKER_INFO_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return False
    return result.returncode == 0


def require_docker() -> None:
    """Raise RuntimePlanError unless the CLI, Compose plugin, and daemon probes succeed."""
    if not docker_cli_present():
        raise RuntimePlanError('docker not found on PATH')
    if not compose_plugin_ok():
        raise RuntimePlanError('docker compose is not available')
    if not daemon_reachable():
        raise RuntimePlanError('docker daemon is not reachable')


def up_compose_args(extra_args: list[str]) -> list[str]:
    """Build docker compose ``up`` argv with ``--watch`` unless detached."""
    args = ['up', '--remove-orphans', *extra_args]
    detached = '-d' in extra_args or '--detach' in extra_args
    if not detached and '--watch' not in extra_args:
        args.insert(2, '--watch')
    return args


def compose_argv(command: str, extra_args: list[str]) -> list[str]:
    """Build the docker compose subcommand argv after project and file flags."""
    if command == 'up':
        return up_compose_args(extra_args)
    if command == 'down':
        return ['down', '--remove-orphans', *extra_args]
    if command == 'rebuild':
        return up_compose_args(['-d', '--build', '--force-recreate', *extra_args])
    if command in {'ps', 'logs', 'config', 'restart'}:
        return [command, *extra_args]
    raise RuntimePlanError(
        f"unknown command '{command}' (expected: up|down|ps|logs|config|restart|rebuild)",
    )


def run_compose(plan: ComposePlan, command: str, extra_args: list[str]) -> None:
    """Invoke docker compose for one plan. Raise RuntimePlanError on a non-zero exit."""
    cmd = ['docker', 'compose', '-p', plan.project]
    if plan.env_file.is_file():
        cmd.extend(['--env-file', str(plan.env_file)])
    for path in plan.compose_files:
        cmd.extend(['-f', str(path)])
    cmd.extend(compose_argv(command, extra_args))
    result = subprocess.run(cmd, check=False)  # nosec B603 - argv built from trusted plan paths
    if result.returncode != 0:
        raise RuntimePlanError('docker compose exited with a non-zero status')
