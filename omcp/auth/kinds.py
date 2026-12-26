# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
# ~

"""Classify catalog instances into public auth kinds and resolved credential paths."""

import enum
import pathlib
from dataclasses import dataclass

from omcp.auth.errors import AuthError
from omcp.auth.paths import (
    hosted_token_path,
    pointer_omitted,
    resolve_app_client_path,
    resolve_credential_path,
)
from omcp.catalog import ServerInstance

_GOOGLE_TYPES = frozenset({'gmail', 'googledrive', 'googlesheets', 'googleslides', 'googledocs'})
_GOOGLE_SHEETS_TYPES = frozenset({'googlesheets', 'googleslides', 'googledocs'})
_NO_AUTH_TYPES = frozenset({'probe', 'kubernetes', 'helm', 'obsidian'})
_TOKEN_FILE_TYPES = frozenset({'grafana', 'posthog', 'sentry', 'clickup', 'pagerduty', 'glitchtip', 'umami'})
_HOSTED_TYPES = frozenset({'atlassian', 'datadog', 'attio', 'oauth'})

_DEFAULT_UPSTREAM_URL: dict[str, str] = {
    'attio': 'https://mcp.attio.com/mcp',
    'atlassian': 'https://mcp.atlassian.com/v2/mcp',
    'datadog': 'https://mcp.datadoghq.com/v1/mcp',
}


class AuthKind(enum.StrEnum):
    """Public auth-kind tokens printed by status."""

    NONE = 'none'
    TOKEN_FILE = 'token_file'  # nosec B105 - public auth-kind label, not a secret.
    SERVICE_ACCOUNT = 'service_account'
    USER_OAUTH = 'user_oauth'
    HOSTED_OAUTH = 'hosted_oauth'
    UNKNOWN = 'unknown'


@dataclass(frozen=True, slots=True)
class AuthBinding:
    """Resolved auth files for one catalog instance."""

    instance: str
    type_name: str
    kind: AuthKind
    login: bool
    credential_path: pathlib.Path | None
    app_client_path: pathlib.Path | None
    app_name: str | None
    upstream_url: str | None


def _non_empty_token_file(config: dict[str, object], *, instance: str) -> str | None:
    """Return token_file when it is a non-empty string after strip."""
    raw = config.get('token_file')
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AuthError(f'server {instance} invalid token_file pointer')
    stripped = raw.strip()
    return stripped if stripped else None


def _resolve_upstream_url(server: ServerInstance) -> str:
    """Resolve the MCP upstream URL for a hosted instance."""
    type_name = server.type_name
    instance = server.name
    url_raw = server.config.get('url')
    if url_raw is None:
        if type_name == 'oauth':
            raise AuthError(f'server {instance} requires url')
        default = _DEFAULT_UPSTREAM_URL.get(type_name)
        if default is None:
            raise AuthError(f'server {instance} missing url')
        return default
    if not isinstance(url_raw, str):
        raise AuthError(f'server {instance} url must be a string')
    url = url_raw.strip()
    if type_name == 'oauth' and not url:
        raise AuthError(f'server {instance} requires url')
    if not url:
        default = _DEFAULT_UPSTREAM_URL.get(type_name)
        if default is None:
            raise AuthError(f'server {instance} missing url')
        return default
    if not url.startswith(('http://', 'https://')):
        raise AuthError(f'server {instance} url must be http or https')
    return url


def _classify_google(
    server: ServerInstance,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
) -> AuthBinding:
    """Classify gmail, googledrive, and sheets-type Google instances."""
    instance = server.name
    type_name = server.type_name
    identity_raw = server.config.get('identity')
    if identity_raw is None:
        raise AuthError(f'server {instance} requires identity')
    if not isinstance(identity_raw, str):
        raise AuthError(f'server {instance} identity must be a string')
    identity = identity_raw.strip()
    if identity not in ('service_account', 'user'):
        raise AuthError(f'server {instance} identity must be service_account or user')
    if identity == 'user' and type_name in _GOOGLE_SHEETS_TYPES:
        raise AuthError(f'server {instance} cannot use user identity')
    if identity == 'service_account':
        cred = resolve_credential_path(
            server.config.get('credentials'),
            config_home=config_home,
            home=home,
            instance=instance,
        )
        return AuthBinding(
            instance=instance,
            type_name=type_name,
            kind=AuthKind.SERVICE_ACCOUNT,
            login=False,
            credential_path=cred,
            app_client_path=None,
            app_name=None,
            upstream_url=None,
        )
    cred = resolve_credential_path(
        server.config.get('credentials'),
        config_home=config_home,
        home=home,
        instance=instance,
    )
    app_client = resolve_app_client_path(
        server.config.get('oauth_app'),
        config_home=config_home,
        home=home,
        default_app='google',
    )
    return AuthBinding(
        instance=instance,
        type_name=type_name,
        kind=AuthKind.USER_OAUTH,
        login=True,
        credential_path=cred,
        app_client_path=app_client,
        app_name='google',
        upstream_url=None,
    )


def _classify_hosted(
    server: ServerInstance,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
) -> AuthBinding:
    """Classify hosted OAuth instances (atlassian, datadog, attio, oauth)."""
    instance = server.name
    type_name = server.type_name
    upstream = _resolve_upstream_url(server)
    cred = hosted_token_path(config_home, instance)
    oauth_app = server.config.get('oauth_app')
    app_client_path = None
    app_name = None
    if not pointer_omitted(oauth_app):
        default_app = 'attio' if type_name == 'attio' else instance
        app_client_path = resolve_app_client_path(
            oauth_app,
            config_home=config_home,
            home=home,
            default_app=default_app,
        )
    elif type_name == 'attio':
        app_name = 'attio'
    return AuthBinding(
        instance=instance,
        type_name=type_name,
        kind=AuthKind.HOSTED_OAUTH,
        login=True,
        credential_path=cred,
        app_client_path=app_client_path,
        app_name=app_name,
        upstream_url=upstream,
    )


def classify_instance(
    server: ServerInstance,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
) -> AuthBinding:
    """Classify one catalog instance. Raise AuthError when the row cannot be classified."""
    instance = server.name
    type_name = server.type_name
    config = server.config

    if type_name in _NO_AUTH_TYPES:
        return AuthBinding(
            instance=instance,
            type_name=type_name,
            kind=AuthKind.NONE,
            login=False,
            credential_path=None,
            app_client_path=None,
            app_name=None,
            upstream_url=None,
        )

    if type_name in _TOKEN_FILE_TYPES:
        cred = resolve_credential_path(
            config.get('token_file'),
            config_home=config_home,
            home=home,
            instance=instance,
        )
        return AuthBinding(
            instance=instance,
            type_name=type_name,
            kind=AuthKind.TOKEN_FILE,
            login=False,
            credential_path=cred,
            app_client_path=None,
            app_name=None,
            upstream_url=None,
        )

    if type_name in _GOOGLE_TYPES:
        return _classify_google(server, config_home=config_home, home=home)

    if type_name == 'dropbox':
        cred = resolve_credential_path(
            config.get('credentials'),
            config_home=config_home,
            home=home,
            instance=instance,
        )
        app_client = resolve_app_client_path(
            config.get('oauth_app'),
            config_home=config_home,
            home=home,
            default_app='dropbox',
        )
        return AuthBinding(
            instance=instance,
            type_name=type_name,
            kind=AuthKind.USER_OAUTH,
            login=True,
            credential_path=cred,
            app_client_path=app_client,
            app_name='dropbox',
            upstream_url=None,
        )

    if type_name in ('atlassian', 'datadog'):
        token_file = _non_empty_token_file(config, instance=instance)
        if token_file is not None:
            cred = resolve_credential_path(
                token_file,
                config_home=config_home,
                home=home,
                instance=instance,
            )
            return AuthBinding(
                instance=instance,
                type_name=type_name,
                kind=AuthKind.TOKEN_FILE,
                login=False,
                credential_path=cred,
                app_client_path=None,
                app_name=None,
                upstream_url=None,
            )
        return _classify_hosted(server, config_home=config_home, home=home)

    if type_name in _HOSTED_TYPES:
        return _classify_hosted(server, config_home=config_home, home=home)

    if type_name:
        return AuthBinding(
            instance=instance,
            type_name=type_name,
            kind=AuthKind.UNKNOWN,
            login=False,
            credential_path=None,
            app_client_path=None,
            app_name=None,
            upstream_url=None,
        )

    raise AuthError(f'server {instance} has no type')
