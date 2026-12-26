# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Validate required catalog keys for instances in the runtime working set."""

from omcp.catalog import ServerInstance
from omcp.runtime.errors import RuntimePlanError

KNOWN_TYPES: frozenset[str] = frozenset(
    {
        'probe',
        'kubernetes',
        'helm',
        'obsidian',
        'grafana',
        'posthog',
        'sentry',
        'clickup',
        'pagerduty',
        'glitchtip',
        'umami',
        'googlesheets',
        'googleslides',
        'googledocs',
        'gmail',
        'googledrive',
        'dropbox',
        'atlassian',
        'datadog',
        'attio',
        'oauth',
    }
)

_GOOGLE_TYPES = frozenset({'gmail', 'googledrive', 'googlesheets', 'googleslides', 'googledocs'})
_SHEETS_FAMILY = frozenset({'googlesheets', 'googleslides', 'googledocs'})


def _non_empty_config_str(server: ServerInstance, key: str) -> str | None:
    """Return a stripped non-empty string config value when present."""
    raw = server.config.get(key)
    if raw is None:
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        return stripped if stripped else None
    return None


def _require_non_empty_str(server: ServerInstance, key: str) -> None:
    """Raise when ``key`` is missing or blank on ``server``."""
    if _non_empty_config_str(server, key) is None:
        raise RuntimePlanError(f'server {server.name} missing {key}')


def _check_google_identity(server: ServerInstance) -> None:
    """Require service-account identity; reject user on Sheets-family types."""
    identity_raw = server.config.get('identity')
    if identity_raw is None:
        raise RuntimePlanError(f'server {server.name} missing identity')
    if not isinstance(identity_raw, str):
        raise RuntimePlanError(f'server {server.name} identity must be a string')
    identity = identity_raw.strip()
    if identity not in ('service_account', 'user'):
        raise RuntimePlanError(f'server {server.name} identity must be service_account or user')
    if identity == 'user' and server.type_name in _SHEETS_FAMILY:
        raise RuntimePlanError(f'server {server.name} cannot use user identity')


def _check_oauth_url(server: ServerInstance) -> None:
    """Require an http(s) ``url`` for custom oauth instances."""
    url = _non_empty_config_str(server, 'url')
    if url is None:
        raise RuntimePlanError(f'server {server.name} missing url')
    if not url.startswith(('http://', 'https://')):
        raise RuntimePlanError(f'server {server.name} url must be http or https')


def _check_clickup_workspace_id(server: ServerInstance) -> None:
    """Require a non-empty ``workspace_id`` string or integer."""
    raw = server.config.get('workspace_id')
    if raw is None:
        raise RuntimePlanError(f'server {server.name} missing workspace_id')
    if isinstance(raw, bool):
        raise RuntimePlanError(f'server {server.name} workspace_id must be a string or int')
    if isinstance(raw, int):
        return
    if isinstance(raw, str) and raw.strip():
        return
    raise RuntimePlanError(f'server {server.name} missing workspace_id')


def _check_helm_allowed_contexts(server: ServerInstance) -> None:
    """Validate ``allowed_contexts`` when the catalog supplies it."""
    raw = server.config.get('allowed_contexts')
    if raw is None:
        return
    if isinstance(raw, str):
        return
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise RuntimePlanError(f'server {server.name} allowed_contexts must be non-empty strings')
        return
    raise RuntimePlanError(f'server {server.name} allowed_contexts must be a string or list')


def check_selected_instance(server: ServerInstance) -> None:
    """Raise RuntimePlanError when a selected instance has an unknown type or a missing required key."""
    type_name = server.type_name
    if type_name not in KNOWN_TYPES:
        raise RuntimePlanError(f"unknown server type '{type_name}'")
    if type_name in ('probe', 'kubernetes', 'sentry', 'posthog', 'dropbox', 'atlassian', 'datadog', 'attio'):
        return
    if type_name == 'helm':
        _check_helm_allowed_contexts(server)
        return
    if type_name == 'grafana':
        _require_non_empty_str(server, 'url')
        return
    if type_name in ('glitchtip', 'umami'):
        _require_non_empty_str(server, 'url')
        return
    if type_name == 'clickup':
        _check_clickup_workspace_id(server)
        return
    if type_name == 'pagerduty':
        if server.config.get('region', 'us') not in ('us', 'eu'):
            raise RuntimePlanError(f'server {server.name} region must be us or eu')
        return
    if type_name == 'obsidian':
        _require_non_empty_str(server, 'vault')
        return
    if type_name in _GOOGLE_TYPES:
        _check_google_identity(server)
        return
    if type_name == 'oauth':
        _check_oauth_url(server)
        return
