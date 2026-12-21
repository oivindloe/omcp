# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Resolve the runtime working set from profile, env, and CLI selection flags."""

from omcp.catalog import Catalog
from omcp.runtime.errors import RuntimePlanError


def parse_csv(value: str) -> list[str]:
    """Split a comma-separated token list and drop empty tokens."""
    return [token.strip() for token in value.split(',') if token.strip()]


def _instances_by_type(catalog: Catalog) -> dict[str, list[str]]:
    """Map each type name to instance ids in catalog file order."""
    by_type: dict[str, list[str]] = {}
    for instance in catalog.servers.values():
        by_type.setdefault(instance.type_name, []).append(instance.name)
    return by_type


def _resolve_profile_members(catalog: Catalog, members: list[str]) -> list[str]:
    """Return profile member instance ids without type-name expansion."""
    selected: list[str] = []
    seen: set[str] = set()
    for member in members:
        if member not in catalog.servers:
            raise RuntimePlanError(f"unknown server '{member}'")
        if member not in seen:
            selected.append(member)
            seen.add(member)
    return selected


def _expand_selection_tokens(catalog: Catalog, tokens: list[str]) -> list[str]:
    """Expand ``--only``, ``MCP_SERVERS``, and ``--exclude`` tokens to instance ids."""
    by_type = _instances_by_type(catalog)
    selected: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token in by_type and len(by_type[token]) > 1:
            # Type-name expansion when multiple instances share the type (e.g. grafana + grafana-dev).
            names = by_type[token]
        elif token in catalog.servers:
            names = [token]
        elif token in by_type:
            names = by_type[token]
        else:
            raise RuntimePlanError(f"unknown server '{token}'")
        for name in names:
            if name not in seen:
                selected.append(name)
                seen.add(name)
    return selected


def resolve_working_set(
    catalog: Catalog,
    *,
    profile: str,
    only: str | None,
    exclude: str | None,
    env_servers: str,
) -> list[str]:
    """Return selected instance ids in expansion order."""
    if only and exclude:
        raise RuntimePlanError('use either --only or --exclude, not both')
    if only:
        selected = _expand_selection_tokens(catalog, parse_csv(only))
    elif env_servers.strip():
        selected = _expand_selection_tokens(catalog, parse_csv(env_servers))
    else:
        if profile not in catalog.profiles:
            raise RuntimePlanError(f"unknown profile '{profile}'")
        selected = _resolve_profile_members(catalog, list(catalog.profiles[profile]))
    if exclude:
        excluded = set(_expand_selection_tokens(catalog, parse_csv(exclude)))
        selected = [name for name in selected if name not in excluded]
    if not selected:
        raise RuntimePlanError('empty server selection (check --only / --exclude / MCP_SERVERS)')
    return selected
