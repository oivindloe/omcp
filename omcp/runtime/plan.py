# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Write generated compose fragments and runtime secrets for one command."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from omcp.auth.paths import resolve_credential_path
from omcp.catalog import ServerInstance
from omcp.runtime.compose import (
    COMPOSE_PROJECT,
    DEFAULT_POSTHOG_MCP_URL,
    render_base,
    render_instance,
    uses_api_key,
)
from omcp.runtime.envfile import instance_env_prefix, write_runtime_env
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.kubeconfig import ensure_kubeconfig_symlink
from omcp.runtime.static_auth import static_auth, static_auth_env_names

_OAUTH_MOUNT_TYPES = frozenset({'attio', 'oauth'})


@dataclass(frozen=True, slots=True)
class ComposePlan:
    """Generated compose files and state paths for one runtime command."""

    project: str
    state_home: Path
    generated_dir: Path
    env_file: Path
    compose_files: tuple[Path, ...]
    enabled: tuple[str, ...]


def _read_token_file(path: Path, instance: str) -> str:
    """Return the last non-empty line from a token file."""
    if not path.is_file():
        raise RuntimePlanError(f'{instance} token file not found at {path}')
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as exc:
        raise RuntimePlanError(f'{instance} token file not readable at {path}') from exc
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise RuntimePlanError(f'{instance} token file is empty: {path}')
    return lines[-1]


def _needs_oauth_host_ids(server: ServerInstance) -> bool:
    """Return whether an instance runs an OAuth proxy that uses host uid/gid."""
    if server.type_name in _OAUTH_MOUNT_TYPES:
        return True
    if server.type_name in ('atlassian', 'datadog') and not uses_api_key(server.config):
        return True
    return False


def _append_static_auth_env(
    values: dict[str, str],
    server: ServerInstance,
    *,
    config_home: Path,
    home: Path,
) -> None:
    """Read a static key file and append the three ``*_AUTH_*`` runtime keys."""
    path = resolve_credential_path(
        server.config.get('token_file'),
        config_home=config_home,
        home=home,
        instance=server.name,
    )
    material = static_auth(server.type_name, path.read_text(encoding='utf-8'))
    name_env, value_env, extra_env = static_auth_env_names(server.name)
    values[name_env] = material.header_name
    values[value_env] = material.header_value
    values[extra_env] = material.extra_headers_json


def collect_runtime_env(
    enabled: list[ServerInstance] | tuple[ServerInstance, ...],
    *,
    config_home: Path,
    home: Path,
) -> dict[str, str]:
    """Build runtime ``.env`` entries for enabled instances that inject secrets."""
    values: dict[str, str] = {}
    needs_host_ids = False
    for server in enabled:
        type_name = server.type_name
        prefix = instance_env_prefix(server.name)
        if _needs_oauth_host_ids(server):
            needs_host_ids = True
        if type_name == 'grafana':
            url = server.config.get('url')
            if not isinstance(url, str) or not url.strip():
                raise RuntimePlanError(f'{server.name} missing url')
            token_path = resolve_credential_path(
                server.config.get('token_file'),
                config_home=config_home,
                home=home,
                instance=server.name,
            )
            values[f'{prefix}_URL'] = url.strip()
            values[f'{prefix}_SERVICE_ACCOUNT_TOKEN'] = _read_token_file(token_path, server.name)
            org_id = server.config.get('org_id', 1)
            values[f'{prefix}_ORG_ID'] = str(org_id)
            continue
        if type_name == 'posthog':
            url = server.config.get('url')
            if not isinstance(url, str) or not url.strip():
                url = DEFAULT_POSTHOG_MCP_URL
            else:
                url = url.strip()
            token_path = resolve_credential_path(
                server.config.get('token_file'),
                config_home=config_home,
                home=home,
                instance=server.name,
            )
            values[f'{prefix}_API_KEY'] = _read_token_file(token_path, server.name)
            values[f'{prefix}_MCP_URL'] = url
            continue
        if type_name == 'sentry':
            token_path = resolve_credential_path(
                server.config.get('token_file'),
                config_home=config_home,
                home=home,
                instance=server.name,
            )
            values[f'{prefix}_ACCESS_TOKEN'] = _read_token_file(token_path, server.name)
            continue
        if type_name == 'clickup':
            workspace = server.config.get('workspace_id')
            if workspace is None:
                raise RuntimePlanError(f'{server.name} missing workspace_id')
            token_path = resolve_credential_path(
                server.config.get('token_file'),
                config_home=config_home,
                home=home,
                instance=server.name,
            )
            values[f'{prefix}_ACCESS_TOKEN'] = _read_token_file(token_path, server.name)
            values[f'{prefix}_WORKSPACE_ID'] = str(workspace)
            continue
        if type_name == 'pagerduty':
            token_path = resolve_credential_path(
                server.config.get('token_file'),
                config_home=config_home,
                home=home,
                instance=server.name,
            )
            values[f'{prefix}_USER_API_KEY'] = _read_token_file(token_path, server.name)
            values[f'{prefix}_REGION'] = str(server.config.get('region', 'us'))
            continue
        if type_name in ('glitchtip', 'umami') or (
            type_name in ('atlassian', 'datadog') and uses_api_key(server.config)
        ):
            _append_static_auth_env(values, server, config_home=config_home, home=home)
    if needs_host_ids:
        if 'OMCP_HOST_UID' not in os.environ:
            values['OMCP_HOST_UID'] = str(os.getuid())
        if 'OMCP_HOST_GID' not in os.environ:
            values['OMCP_HOST_GID'] = str(os.getgid())
    return values


def write_compose_plan(
    enabled: list[ServerInstance] | tuple[ServerInstance, ...],
    *,
    config_home: Path,
    state_home: Path,
    home: Path,
) -> ComposePlan:
    """Create state, replace generated files, write fragments, and write ``.env`` when needed."""
    state_home.mkdir(parents=True, exist_ok=True)
    os.chmod(state_home, 0o755)  # nosec B103 - spec fixes state home permissions at 0755

    if any(server.type_name in ('kubernetes', 'helm') for server in enabled):
        ensure_kubeconfig_symlink(state_home=state_home, home=home)

    generated_dir = state_home / 'generated'
    if generated_dir.exists():
        shutil.rmtree(generated_dir)
    generated_dir.mkdir(parents=True)

    base_path = generated_dir / 'base.yml'
    base_path.write_text(render_base(), encoding='utf-8')
    compose_files: list[Path] = [base_path]

    for server in enabled:
        fragment_path = generated_dir / f'{server.name}.yml'
        fragment_path.write_text(
            render_instance(
                server,
                config_home=config_home,
                state_home=state_home,
                home=home,
            ),
            encoding='utf-8',
        )
        compose_files.append(fragment_path)

    env_file = state_home / '.env'
    env_values = collect_runtime_env(enabled, config_home=config_home, home=home)
    if env_values:
        write_runtime_env(env_file, env_values)

    return ComposePlan(
        project=COMPOSE_PROJECT,
        state_home=state_home,
        generated_dir=generated_dir,
        env_file=env_file,
        compose_files=tuple(compose_files),
        enabled=tuple(server.name for server in enabled),
    )
