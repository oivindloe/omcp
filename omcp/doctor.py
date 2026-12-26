# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Host readiness checks for ``omcp doctor``."""

import os
import secrets
import socket
import subprocess  # nosec B404 - fixed docker argv, not a shell
import sys
import urllib.parse
from pathlib import Path

import click
import yaml

from omcp.auth.errors import AuthError
from omcp.catalog import CatalogError, ensure_user_catalog, load_catalog
from omcp.paths import PathConfigError, config_home
from omcp.runtime.docker import compose_plugin_ok, daemon_reachable, docker_cli_present
from omcp.runtime.enable import enable_selected
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.requirements import check_selected_instance
from omcp.runtime.selection import resolve_working_set

MOUNT_TIMEOUT_SECONDS = 180
MARKER_NAME = '.doctor-mount'
CALLBACK_PORT = 9199
MOUNT_PYTHON = 'print(open("/omcp-doctor/marker", encoding="utf-8").read(), end="")'
_LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def _localhost_has_tcp_listener(port: int) -> bool:
    """Return True when a peer accepts TCP connections on 127.0.0.1:port."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.25)
        return probe.connect_ex(('127.0.0.1', port)) == 0
    except OSError:
        return False
    finally:
        probe.close()


def bind_localhost_port(port: int) -> bool:
    """Return True when no listener holds the port (TIME-WAIT alone is acceptable)."""
    if _localhost_has_tcp_listener(port):
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', port))
        return True
    except OSError:
        # Login rebinding uses SO_REUSEADDR; TIME-WAIT without a listener is not occupied.
        reuse_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            reuse_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reuse_sock.bind(('127.0.0.1', port))
            return True
        except OSError:
            return False
        finally:
            reuse_sock.close()
    finally:
        sock.close()


def mount_check_argv(marker: Path) -> list[str]:
    """Return the docker run argv for the config-home bind-mount check."""
    return [
        'docker',
        'run',
        '--rm',
        '--network',
        'none',
        '--entrypoint',
        'python',
        '-v',
        f'{marker}:/omcp-doctor/marker:ro',
        'python:3.12-slim',
        '-c',
        MOUNT_PYTHON,
    ]


def run_mount_check(config_home: Path) -> bool:  # pylint: disable=redefined-outer-name
    """Write the marker, run the bind-mount container, delete the marker, and return pass or fail."""
    marker = config_home / MARKER_NAME
    content = ''
    try:
        content = secrets.token_hex(16) + '\n'
        marker.write_text(content, encoding='utf-8')
        marker.chmod(0o644)
        result = subprocess.run(  # nosec B603 - argv from ``mount_check_argv``
            mount_check_argv(marker),
            capture_output=True,
            text=True,
            check=False,
            timeout=MOUNT_TIMEOUT_SECONDS,
        )
        return result.returncode == 0 and result.stdout == content
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return False
    finally:
        marker.unlink(missing_ok=True)


def report_kubeconfig(home: Path) -> None:
    """Write kubeconfig informational or caution lines to stderr. Never fail doctor."""
    path = home / '.kube' / 'config'
    if not path.is_file():
        click.echo(f'kubeconfig: {path} is not present', err=True)
        return
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError:
        click.echo(f'kubeconfig: could not read {path}', err=True)
        return
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError:
        click.echo('kubeconfig: invalid YAML', err=True)
        return
    if not isinstance(document, dict):
        click.echo('kubeconfig: expected a mapping at the top level', err=True)
        return
    clusters = document.get('clusters')
    if not isinstance(clusters, list):
        click.echo('kubeconfig: clusters must be a list', err=True)
        return
    for entry in clusters:
        if not isinstance(entry, dict):
            click.echo('kubeconfig: invalid cluster entry', err=True)
            continue
        cluster = entry.get('cluster')
        if not isinstance(cluster, dict):
            click.echo('kubeconfig: missing cluster mapping', err=True)
            continue
        server = cluster.get('server')
        if not isinstance(server, str):
            click.echo('kubeconfig: cluster server is not a string', err=True)
            continue
        hostname = urllib.parse.urlsplit(server).hostname
        if hostname is None:
            click.echo(f'kubeconfig: could not parse cluster server {server!r}', err=True)
            continue
        if hostname.lower() in _LOOPBACK_HOSTS:
            click.echo(f'kubeconfig: cluster server uses loopback host {hostname}', err=True)


def run_doctor(
    *,
    profile: str,
    only: str | None,
    exclude: str | None,
    env_servers: str,
) -> int:
    """Run doctor checks and return the process exit code."""
    if sys.platform not in ('linux', 'darwin'):
        click.echo('omcp doctor supports Linux and macOS only.', err=True)
        return 1
    try:
        cfg = config_home()
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        return 1

    try:
        catalog_path = ensure_user_catalog(cfg)
        catalog = load_catalog(catalog_path)
    except CatalogError as exc:
        click.echo(str(exc), err=True)
        return 1

    try:
        names = resolve_working_set(
            catalog,
            profile=profile,
            only=only,
            exclude=exclude,
            env_servers=env_servers,
        )
        servers = [catalog.servers[name] for name in names]
        for server in servers:
            check_selected_instance(server)
        home = Path(os.environ['HOME']).resolve()  # config_home() already checked HOME.
        readiness = enable_selected(servers, config_home=cfg, home=home, refresh_hosted=False)
    except (RuntimePlanError, AuthError) as exc:
        click.echo(str(exc), err=True)
        return 1

    for server in readiness.enabled:
        click.echo(f'{server.name}: ready (local prerequisites)')

    any_failed = False

    if docker_cli_present():
        click.echo('docker: ok')
    else:
        any_failed = True
        click.echo('docker: not on PATH', err=True)

    if compose_plugin_ok():
        click.echo('docker compose: ok')
    else:
        any_failed = True
        click.echo('docker compose: not available', err=True)

    if daemon_reachable():
        click.echo('docker daemon: ok')
    else:
        any_failed = True
        click.echo('docker daemon: not reachable', err=True)

    if run_mount_check(cfg):
        click.echo('config bind mount: ok')
    else:
        any_failed = True
        click.echo('config bind mount: failed', err=True)

    if bind_localhost_port(CALLBACK_PORT):
        click.echo(f'callback port {CALLBACK_PORT}: ok')
    else:
        any_failed = True
        click.echo(f'callback port {CALLBACK_PORT}: in use', err=True)

    for name in names:
        server = catalog.servers[name]
        if bind_localhost_port(server.port):
            click.echo(f'{name} port {server.port}: ok')
        else:
            any_failed = True
            click.echo(f'{name} port {server.port}: in use', err=True)

    report_kubeconfig(home)

    return 1 if any_failed else 0
