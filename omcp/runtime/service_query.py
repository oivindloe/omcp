# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Resolve unique service shorthands to Compose service names."""

from omcp.catalog import Catalog, service_name
from omcp.runtime.errors import RuntimePlanError


def _catalog_entries(catalog: Catalog) -> tuple[tuple[str, str], ...]:
    """Return instance id and Compose service name pairs for query resolution."""
    entries: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for server in catalog.servers.values():
        compose_name = service_name(server)
        for key in (server.name, compose_name):
            if key in seen_keys:
                continue
            seen_keys.add(key)
            entries.append((key, compose_name))
    return tuple(entries)


def resolve_service_query(catalog: Catalog, query: str) -> str | None:
    """Return the unique Compose service for ``query``, or None when unmatched."""
    folded = query.casefold()
    services: list[str] = []
    seen: set[str] = set()
    for key, compose_name in _catalog_entries(catalog):
        if folded not in key.casefold():
            continue
        if compose_name in seen:
            continue
        seen.add(compose_name)
        services.append(compose_name)
    if not services:
        return None
    if len(services) > 1:
        listed = ', '.join(sorted(services))
        raise RuntimePlanError(f"ambiguous '{query}': {listed}")
    return services[0]


def rewrite_compose_service_args(catalog: Catalog, args: list[str]) -> list[str]:
    """Replace non-option tokens that uniquely match the catalog with service names."""
    rewritten: list[str] = []
    for token in args:
        if token.startswith('-'):
            rewritten.append(token)
            continue
        resolved = resolve_service_query(catalog, token)
        rewritten.append(resolved if resolved is not None else token)
    return rewritten


def require_service_query(args: list[str], verb: str) -> None:
    """Fail when extras contain no Compose service name token."""
    has_service = any(not token.startswith('-') and not token.isdigit() for token in args)
    if not has_service:
        raise RuntimePlanError(f'{verb} requires a unique service query')
