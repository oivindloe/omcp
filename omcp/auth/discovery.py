# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Hosted MCP OAuth metadata discovery and Attio static fallback."""

from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from omcp.auth.errors import AuthError

_METADATA_TIMEOUT_SECONDS = 10.0

_ATTIO_AUTHORIZATION = 'https://app.attio.com/authorize'  # nosec B105 - OAuth endpoint URL, not a secret.
_ATTIO_TOKEN_ENDPOINT = 'https://app.attio.com/oauth/token'  # nosec B105 - OAuth endpoint URL, not a secret.


@dataclass(frozen=True, slots=True)
class HostedEndpoints:
    """OAuth endpoints resolved for one hosted MCP instance."""

    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None


def discover_hosted_endpoints(upstream_url: str, *, type_name: str, instance: str) -> HostedEndpoints:
    """Discover hosted MCP OAuth endpoints, with the Attio static fallback."""
    try:
        return _discover_endpoints(upstream_url)
    except Exception as exc:
        # Black py315 drops multi-type ``except`` parentheses; branch per type for 3.12.
        if not isinstance(exc, (httpx.HTTPError, AuthError, ValueError, OSError)):
            raise
        if type_name == 'attio':
            return HostedEndpoints(
                authorization_endpoint=_ATTIO_AUTHORIZATION,
                token_endpoint=_ATTIO_TOKEN_ENDPOINT,
            )
        raise AuthError(f'could not discover OAuth endpoints for {instance}') from None


def _discover_endpoints(upstream_url: str) -> HostedEndpoints:
    """Fetch protected-resource and authorization-server metadata."""
    resource_metadata = _get_json(_protected_resource_urls(upstream_url))
    servers = resource_metadata.get('authorization_servers')
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise AuthError('protected-resource metadata has no authorization server')

    authorization_server = servers[0].rstrip('/')
    metadata = _get_json(
        (
            f'{authorization_server}/.well-known/oauth-authorization-server',
            f'{authorization_server}/.well-known/openid-configuration',
        ),
    )
    return HostedEndpoints(
        authorization_endpoint=_required_endpoint(metadata, 'authorization_endpoint'),
        token_endpoint=_required_endpoint(metadata, 'token_endpoint'),
        registration_endpoint=_optional_endpoint(metadata, 'registration_endpoint'),
    )


def _protected_resource_urls(upstream_url: str) -> tuple[str, ...]:
    """Build RFC 9728 protected-resource metadata URL candidates."""
    upstream = upstream_url.rstrip('/')
    parsed = urlsplit(upstream)
    origin = f'{parsed.scheme}://{parsed.netloc}'
    path = parsed.path.rstrip('/')
    urls = [f'{upstream}/.well-known/oauth-protected-resource']
    if path:
        urls.append(f'{origin}/.well-known/oauth-protected-resource{path}')
    urls.append(f'{origin}/.well-known/oauth-protected-resource')
    return tuple(dict.fromkeys(urls))


def _get_json(urls: tuple[str, ...]) -> dict[str, object]:
    """Return the first JSON object fetched from candidate metadata URLs."""
    last_failure: BaseException | None = None
    for url in urls:
        try:
            response = httpx.get(url, timeout=_METADATA_TIMEOUT_SECONDS)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise AuthError(f'OAuth metadata at {url} is not an object')
            return payload
        except (httpx.HTTPError, ValueError, AuthError) as exc:
            last_failure = exc
    raise AuthError(f'could not resolve OAuth metadata from {", ".join(urls)}') from last_failure


def _required_endpoint(payload: dict[str, object], field: str) -> str:
    """Read a required OAuth endpoint URL from authorization-server metadata."""
    value = _optional_endpoint(payload, field)
    if value is None:
        raise AuthError(f'authorization-server metadata has no {field}')
    return value


def _optional_endpoint(payload: dict[str, object], field: str) -> str | None:
    """Read an optional non-empty endpoint URL from metadata."""
    value = payload.get(field)
    return value.strip() if isinstance(value, str) and value.strip() else None
