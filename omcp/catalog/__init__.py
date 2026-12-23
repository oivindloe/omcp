# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Load and validate omcp catalog YAML; ship and install the generic user catalog."""

import os
import pathlib
from dataclasses import dataclass
from typing import Any

import yaml

_PACKAGE_DIR = pathlib.Path(__file__).resolve().parent
_DEFAULT_CATALOG_PATH = _PACKAGE_DIR / 'default_servers.yml'


class CatalogError(Exception):
    """Raised when catalog YAML is syntactically or structurally invalid."""


@dataclass(frozen=True, slots=True)
class ServerInstance:
    """One catalog instance. ``config`` holds keys other than type and port."""

    name: str
    type_name: str
    port: int
    config: dict[str, object]


@dataclass(frozen=True, slots=True)
class Catalog:
    """Servers and profiles in file order."""

    servers: dict[str, ServerInstance]
    profiles: dict[str, tuple[str, ...]]


def service_name(instance: ServerInstance) -> str:
    """Return the Compose service name for one catalog instance."""
    if instance.type_name == 'oauth':
        return f'{instance.name}-mcp'
    if instance.name == instance.type_name:
        return f'{instance.type_name}-mcp'
    prefix = f'{instance.type_name}-'
    if instance.name.startswith(prefix) and len(instance.name) > len(prefix):
        suffix = instance.name[len(prefix) :]
        return f'{instance.type_name}-mcp-{suffix}'
    raise CatalogError(
        f"invalid catalog: server {instance.name!r} does not match type {instance.type_name!r}",
    )


def _require_mapping(value: object, what: str) -> dict[Any, Any]:
    """Return ``value`` if it is a mapping; otherwise raise ``CatalogError``."""
    if not isinstance(value, dict):
        raise CatalogError(f'invalid catalog: {what} must be a mapping')
    return value


def _require_non_empty_str(value: object, what: str) -> str:
    """Return ``value`` if it is a non-empty string."""
    if not isinstance(value, str) or not value:
        raise CatalogError(f'invalid catalog: {what} must be a non-empty string')
    return value


def _parse_port(raw: object, server_name: str) -> int:
    """Parse a server port, rejecting bools and non-integers."""
    if isinstance(raw, bool):
        raise CatalogError(f'invalid catalog: server {server_name} port must be an integer')
    if not isinstance(raw, int):
        raise CatalogError(f'invalid catalog: server {server_name} port must be an integer')
    return raw


def _validate_instance_name(name: str, type_name: str) -> None:
    """Enforce instance id rules: type name, ``<type>-<suffix>``, or oauth product names."""
    if type_name == 'oauth':
        if not name:
            raise CatalogError('invalid catalog: server name must be non-empty')
        return
    if name == type_name:
        return
    prefix = f'{type_name}-'
    if name.startswith(prefix) and len(name) > len(prefix):
        return
    raise CatalogError(
        f'invalid catalog: server {name!r} does not match type {type_name!r}',
    )


def load_catalog_text(text: str) -> Catalog:
    """Parse catalog YAML and reject structurally invalid documents."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CatalogError('invalid catalog: YAML parse failed') from exc
    if document is None:
        raise CatalogError('invalid catalog: document is empty')
    root = _require_mapping(document, 'document')
    servers_raw = _require_mapping(root.get('servers'), 'servers')
    if not servers_raw:
        raise CatalogError('invalid catalog: servers must be non-empty')
    profiles_raw = _require_mapping(root.get('profiles'), 'profiles')
    if not profiles_raw:
        raise CatalogError('invalid catalog: profiles must be non-empty')

    seen_ports: dict[int, str] = {}
    servers: dict[str, ServerInstance] = {}
    for name_key, instance_raw in servers_raw.items():
        name = _require_non_empty_str(name_key, 'server name')
        instance = _require_mapping(instance_raw, f'server {name}')
        type_name = _require_non_empty_str(instance.get('type'), f'server {name} type')
        if 'port' not in instance:
            raise CatalogError(f'invalid catalog: server {name} missing port')
        port = _parse_port(instance['port'], name)
        if port == 9199:
            raise CatalogError(f'invalid catalog: server {name} port 9199 is reserved')
        if port in seen_ports:
            raise CatalogError(f'invalid catalog: duplicate port {port}')
        seen_ports[port] = name
        _validate_instance_name(name, type_name)
        config: dict[str, object] = {key: value for key, value in instance.items() if key not in ('type', 'port')}
        servers[name] = ServerInstance(
            name=name,
            type_name=type_name,
            port=port,
            config=config,
        )

    profiles: dict[str, tuple[str, ...]] = {}
    for profile_key, members_raw in profiles_raw.items():
        profile_name = _require_non_empty_str(profile_key, 'profile name')
        if not isinstance(members_raw, list) or not members_raw:
            raise CatalogError(f'invalid catalog: profile {profile_name} must be a non-empty list')
        members: list[str] = []
        for member_raw in members_raw:
            member = _require_non_empty_str(member_raw, f'profile {profile_name} member')
            if member not in servers:
                raise CatalogError(
                    f'invalid catalog: profile {profile_name} references unknown server {member!r}',
                )
            members.append(member)
        profiles[profile_name] = tuple(members)

    if 'default' not in profiles:
        raise CatalogError('invalid catalog: profile default is required')

    return Catalog(servers=servers, profiles=profiles)


def load_catalog(path: pathlib.Path) -> Catalog:
    """Load a catalog file from disk."""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as exc:
        raise CatalogError(f'invalid catalog: cannot read {path}') from exc
    except UnicodeDecodeError as exc:
        raise CatalogError(f'invalid catalog: cannot decode {path}') from exc
    return load_catalog_text(text)


def profiles_for_server(catalog: Catalog, name: str) -> tuple[str, ...]:
    """Return profile names that list ``name``, in profile file order."""
    return tuple(profile_name for profile_name in catalog.profiles if name in catalog.profiles[profile_name])


def packaged_catalog_bytes() -> bytes:
    """Return the packaged generic catalog bytes."""
    return _DEFAULT_CATALOG_PATH.read_bytes()


def user_catalog_path(config_home: pathlib.Path) -> pathlib.Path:
    """Return ``<config_home>/servers.yml``."""
    return config_home / 'servers.yml'


def ensure_user_catalog(config_home: pathlib.Path) -> pathlib.Path:
    """Write the generic catalog when missing. Never overwrite. Return the catalog path."""
    catalog_path = user_catalog_path(config_home)
    if catalog_path.exists():
        return catalog_path
    config_home.mkdir(parents=True, mode=0o755, exist_ok=True)
    os.chmod(config_home, 0o755)  # nosec B103 - spec 2 locks config home mode at 0o755.
    try:
        fd = os.open(catalog_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return catalog_path
    try:
        os.write(fd, packaged_catalog_bytes())
    finally:
        os.close(fd)
    return catalog_path
