# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
# ~

"""Expand catalog credential pointers and default secret paths without creating them."""

import pathlib
import re

from omcp.auth.errors import AuthError

CALLBACK_PORT = 9199

_SHORT_APP_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')


def expand_catalog_path(
    value: str,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
) -> pathlib.Path:
    """Return an absolute catalog path without creating it."""
    path_value = pathlib.Path(value)
    if path_value.is_absolute():
        return path_value.resolve()
    if value == '~':
        return home.resolve()
    if value.startswith('~/'):
        return (home / value[2:]).resolve()
    return (config_home / value).resolve()


def default_credential_path(config_home: pathlib.Path, instance: str) -> pathlib.Path:
    """Return ``<config_home>/credentials/<instance>``."""
    return (config_home / 'credentials' / instance).resolve()


def default_app_client_path(config_home: pathlib.Path, app: str) -> pathlib.Path:
    """Return ``<config_home>/credentials/apps/<app>``."""
    return (config_home / 'credentials' / 'apps' / app).resolve()


def hosted_token_path(config_home: pathlib.Path, instance: str) -> pathlib.Path:
    """Return ``<config_home>/oauth/<instance>.json``."""
    return (config_home / 'oauth' / f'{instance}.json').resolve()


def pointer_omitted(pointer: object) -> bool:
    """Return whether a catalog pointer counts as omitted."""
    if pointer is None:
        return True
    if not isinstance(pointer, str):
        return False
    return not pointer.strip()


def resolve_credential_path(
    pointer: object,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
    instance: str,
) -> pathlib.Path:
    """Resolve a token-file, credentials, or user-grant pointer, or the instance default."""
    if pointer_omitted(pointer):
        return default_credential_path(config_home, instance)
    if not isinstance(pointer, str):
        raise AuthError(f'invalid credential pointer for {instance}')
    return expand_catalog_path(pointer, config_home=config_home, home=home)


def resolve_app_client_path(
    oauth_app: object,
    *,
    config_home: pathlib.Path,
    home: pathlib.Path,
    default_app: str,
) -> pathlib.Path:
    """Resolve catalog ``oauth_app`` or the default app-client path."""
    if pointer_omitted(oauth_app):
        return default_app_client_path(config_home, default_app)
    if not isinstance(oauth_app, str):
        raise AuthError(f'invalid oauth_app for {default_app}')
    if _SHORT_APP_NAME.fullmatch(oauth_app):
        return default_app_client_path(config_home, oauth_app)
    return expand_catalog_path(oauth_app, config_home=config_home, home=home)
