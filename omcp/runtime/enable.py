# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Skip selected catalog instances that cannot start; optionally refresh hosted OAuth."""

import sys
import time
from dataclasses import dataclass
from pathlib import Path

from omcp.auth.errors import AuthError
from omcp.auth.formats import (
    Presence,
    dropbox_grant_presence,
    google_grant_presence,
    read_hosted_token,
    service_account_presence,
    token_file_presence,
)
from omcp.auth.kinds import AuthKind, classify_instance
from omcp.auth.login import refresh_instance
from omcp.auth.paths import expand_catalog_path, pointer_omitted
from omcp.catalog import ServerInstance

HOSTED_EXPIRY_SKEW_SECONDS = 30

_STATIC_API_KEY_TYPES = frozenset({'atlassian', 'datadog'})


@dataclass(frozen=True, slots=True)
class EnableResult:
    """Enabled instances and skipped instance names, both in selection order."""

    enabled: tuple[ServerInstance, ...]
    skipped: tuple[str, ...]


def _skip_stderr(message: str) -> None:
    """Print one skip line on stderr without flushing secret values into messages elsewhere."""
    sys.stderr.write(message + '\n')


def _non_empty_lines(path: Path) -> list[str] | None:
    """Return non-empty stripped lines from a text file, or None when unreadable."""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    except UnicodeDecodeError:
        return None
    return [line for line in (item.strip() for item in text.splitlines()) if line]


def _kubeconfig_ok(home: Path) -> tuple[bool, Path]:
    """Return whether ``$HOME/.kube/config`` exists as a file."""
    path = (home / '.kube' / 'config').resolve()
    try:
        return path.is_file(), path
    except OSError:
        return False, path


def _hosted_access_usable(path: Path) -> bool:
    """Return whether a hosted token file can yield a non-expired access token."""
    try:
        token = read_hosted_token(path)
    except AuthError:
        return False
    if token is None or not token.access_token.strip():
        return False
    if token.expires_at is None:
        return True
    return time.time() < token.expires_at


def _should_refresh_hosted(path: Path) -> bool:
    """Return whether a hosted token is inside the near-expiry refresh window."""
    try:
        token = read_hosted_token(path)
    except AuthError:
        return False
    if token is None or token.expires_at is None or not token.refresh_token:
        return False
    return time.time() >= token.expires_at - HOSTED_EXPIRY_SKEW_SECONDS


def _static_api_key_file_ok(path: Path) -> bool:
    """Static Atlassian or Datadog token files must have one or two non-empty lines."""
    lines = _non_empty_lines(path)
    if lines is None:
        return False
    return 1 <= len(lines) <= 2


def _google_ok(server: ServerInstance, path: Path) -> bool:
    """Return whether Google credentials are present for the catalog identity."""
    identity_raw = server.config.get('identity')
    if not isinstance(identity_raw, str):
        return False
    identity = identity_raw.strip()
    if identity == 'service_account':
        return service_account_presence(path) == Presence.PRESENT
    if identity == 'user':
        return google_grant_presence(path) == Presence.PRESENT
    return False


def _instance_enabled(
    server: ServerInstance,
    *,
    config_home: Path,
    home: Path,
    refresh_hosted: bool,
) -> tuple[bool, str]:
    """Return whether one selected instance can start and a skip message when it cannot."""
    instance = server.name
    type_name = server.type_name

    if type_name == 'probe':
        return True, ''

    if type_name in ('kubernetes', 'helm'):
        ok, kube = _kubeconfig_ok(home)
        if ok:
            return True, ''
        return False, f'skipping {instance} (kubeconfig not found: {kube})'

    if type_name == 'obsidian':
        vault_raw = server.config.get('vault')
        if not isinstance(vault_raw, str) or not vault_raw.strip():
            return False, f'skipping {instance} (vault is not a directory)'
        vault = expand_catalog_path(vault_raw.strip(), config_home=config_home, home=home)
        try:
            if vault.is_dir():
                return True, ''
        except OSError:
            pass
        return False, f'skipping {instance} (vault is not a directory: {vault})'

    binding = classify_instance(server, config_home=config_home, home=home)

    if binding.kind == AuthKind.TOKEN_FILE:
        path = binding.credential_path
        if path is None:
            return False, f'skipping {instance} (token file missing)'
        if type_name in _STATIC_API_KEY_TYPES and not pointer_omitted(server.config.get('token_file')):
            if _static_api_key_file_ok(path):
                return True, ''
            return False, f'skipping {instance} (API key file missing or empty: {path})'
        if token_file_presence(path) == Presence.PRESENT:
            return True, ''
        return False, f'skipping {instance} (token file missing or empty: {path})'

    if binding.kind == AuthKind.SERVICE_ACCOUNT:
        path = binding.credential_path
        if path is not None and service_account_presence(path) == Presence.PRESENT:
            return True, ''
        hint = f' (credentials not found at {path})' if path is not None else ''
        return False, f'skipping {instance}{hint}'

    if binding.kind == AuthKind.USER_OAUTH:
        if type_name == 'dropbox':
            path = binding.credential_path
            if path is not None and dropbox_grant_presence(path) == Presence.PRESENT:
                return True, ''
            return False, f'skipping {instance} (run omcp-next auth login {instance})'
        path = binding.credential_path
        if path is not None and _google_ok(server, path):
            return True, ''
        return False, f'skipping {instance} (run omcp-next auth login {instance})'

    if binding.kind == AuthKind.HOSTED_OAUTH:
        path = binding.credential_path
        if path is None:
            return False, f'skipping {instance} (run omcp-next auth login {instance})'
        if refresh_hosted and _should_refresh_hosted(path):
            try:
                refresh_instance(binding, config_home=config_home, home=home)
            except AuthError:
                pass
        if _hosted_access_usable(path):
            return True, ''
        return False, f'skipping {instance} (run omcp-next auth login {instance})'

    if binding.kind == AuthKind.NONE:
        return True, ''

    return False, f'skipping {instance} (missing credentials)'


def enable_selected(
    servers: list[ServerInstance],
    *,
    config_home: Path,
    home: Path,
    refresh_hosted: bool,
) -> EnableResult:
    """Skip selected instances that cannot start. Refresh hosted tokens only when asked."""
    enabled: list[ServerInstance] = []
    skipped: list[str] = []
    for server in servers:
        ok, message = _instance_enabled(
            server,
            config_home=config_home,
            home=home,
            refresh_hosted=refresh_hosted,
        )
        if ok:
            enabled.append(server)
            continue
        skipped.append(server.name)
        if message:
            _skip_stderr(message)
    return EnableResult(enabled=tuple(enabled), skipped=tuple(skipped))
