# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""omcp-next command-line interface."""

import os
from collections.abc import Iterable
from pathlib import Path

import click

from omcp import __version__
from omcp.auth.errors import AuthError
from omcp.auth.formats import (
    Presence,
    app_client_presence,
    dropbox_grant_presence,
    google_grant_presence,
    hosted_token_presence,
    read_hosted_token,
    service_account_presence,
    token_file_presence,
)
from omcp.auth.kinds import AuthBinding, AuthKind, classify_instance
from omcp.auth.login import login_instance, logout_instance, refresh_instance
from omcp.catalog import (
    Catalog,
    CatalogError,
    ServerInstance,
    ensure_user_catalog,
    load_catalog,
    profiles_for_server,
)
from omcp.paths import PathConfigError, config_home, state_home


@click.group(
    invoke_without_command=True,
    context_settings={'help_option_names': ['-h', '--help']},
)
@click.version_option(
    __version__,
    prog_name='omcp-next',
    message='%(prog)s %(version)s',
)
@click.pass_context
def cli(ctx: click.Context) -> None:
    """omcp-next — public omcp CLI."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        ctx.exit(0)


@cli.command()
def identity() -> None:
    """Print product name, command name, and resolved config and state homes."""
    try:
        cfg = config_home()
        state = state_home()
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    click.echo('product: omcp')
    click.echo('command: omcp-next')
    click.echo(f'config_home: {cfg}')
    click.echo(f'state_home: {state}')


def _load_user_catalog() -> tuple[Path, Catalog]:
    """Resolve config home, ensure the user catalog exists, and load it."""
    try:
        cfg = config_home()
        catalog_path = ensure_user_catalog(cfg)
        catalog = load_catalog(catalog_path)
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except CatalogError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    return catalog_path, catalog


@cli.command()
def init() -> None:
    """Create the generic catalog when missing and print its path."""
    catalog_path, _ = _load_user_catalog()
    click.echo(catalog_path)


@cli.command('list-servers')
def list_servers() -> None:
    """List catalog servers in file order with types, ports, and profiles."""
    _, catalog = _load_user_catalog()
    for name, server in catalog.servers.items():
        profile_names = profiles_for_server(catalog, name)
        if profile_names:
            profiles_part = ','.join(profile_names)
            click.echo(f'{name} {server.type_name} {server.port} {profiles_part}')
        else:
            click.echo(f'{name} {server.type_name} {server.port}')


@cli.command('list-profiles')
def list_profiles() -> None:
    """List catalog profiles in file order with their member servers."""
    _, catalog = _load_user_catalog()
    for profile_name, members in catalog.profiles.items():
        click.echo(f'{profile_name} {",".join(members)}')


def _resolved_home() -> Path:
    """Return absolute ``HOME`` for auth path expansion."""
    home = os.environ.get('HOME')
    if home is None or home == '':
        raise PathConfigError('HOME is not set')
    return Path(home).resolve()


def _credential_presence(binding: AuthBinding) -> Presence:
    """Map a classified instance to the credential presence token for status."""
    if binding.kind in (AuthKind.NONE, AuthKind.UNKNOWN):
        return Presence.NONE
    path = binding.credential_path
    if path is None:
        return Presence.NONE
    if binding.kind == AuthKind.TOKEN_FILE:
        return token_file_presence(path)
    if binding.kind == AuthKind.SERVICE_ACCOUNT:
        return service_account_presence(path)
    if binding.kind == AuthKind.USER_OAUTH:
        if binding.type_name in ('gmail', 'googledrive'):
            return google_grant_presence(path)
        return dropbox_grant_presence(path)
    if binding.kind == AuthKind.HOSTED_OAUTH:
        return hosted_token_presence(path)
    return Presence.NONE


def _format_status_line(binding: AuthBinding) -> str:
    """Build one ``auth status`` output line for a classified catalog instance."""
    cred = _credential_presence(binding)
    parts = [binding.instance, binding.kind.value, cred.value]
    if binding.kind == AuthKind.USER_OAUTH and binding.app_client_path is not None:
        app_presence = app_client_presence(binding.app_client_path)
        parts.extend(['app_client', app_presence.value])
    if binding.kind == AuthKind.HOSTED_OAUTH and cred == Presence.PRESENT and binding.credential_path is not None:
        token = read_hosted_token(binding.credential_path)
        if token is not None and token.expires_at is not None:
            parts.extend(['expires_at', str(token.expires_at)])
    return ' '.join(parts)


def _auth_status(instance_filter: str | None) -> None:
    """Print credential kind and presence for catalog instances."""
    cfg = config_home()
    home = _resolved_home()
    _, catalog = _load_user_catalog()
    if instance_filter is not None:
        if instance_filter not in catalog.servers:
            raise AuthError(f'unknown server {instance_filter}')
        server_items: Iterable[tuple[str, ServerInstance]] = ((instance_filter, catalog.servers[instance_filter]),)
    else:
        server_items = catalog.servers.items()
    for _name, server in server_items:
        binding = classify_instance(server, config_home=cfg, home=home)
        click.echo(_format_status_line(binding))


@cli.group(
    'auth',
    invoke_without_command=True,
    context_settings={'help_option_names': ['-h', '--help']},
)
@click.pass_context
def auth(ctx: click.Context) -> None:
    """Manage omcp-next credentials."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        ctx.exit(0)


@auth.command('status')
@click.argument('instance', required=False)
def auth_status(instance: str | None) -> None:
    """Print auth kind and credential presence for each catalog instance."""
    try:
        _auth_status(instance)
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except AuthError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None


@auth.command('login')
@click.argument('instance')
def auth_login(instance: str) -> None:
    """Run interactive PKCE login for one login-capable catalog instance."""
    try:
        cfg = config_home()
        home = _resolved_home()
        _, catalog = _load_user_catalog()
        if instance not in catalog.servers:
            raise AuthError(f'unknown server {instance}')
        server = catalog.servers[instance]
        binding = classify_instance(server, config_home=cfg, home=home)
        login_instance(binding, config_home=cfg, home=home)
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except AuthError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None


@auth.command('refresh')
@click.argument('instance', required=False)
def auth_refresh(instance: str | None) -> None:
    """Refresh login grants for one instance or every logged-in login-capable instance."""
    try:
        cfg = config_home()
        home = _resolved_home()
        _, catalog = _load_user_catalog()
        if instance is not None:
            if instance not in catalog.servers:
                raise AuthError(f'unknown server {instance}')
            server = catalog.servers[instance]
            binding = classify_instance(server, config_home=cfg, home=home)
            refresh_instance(binding, config_home=cfg, home=home)
            return
        for _name, server in catalog.servers.items():
            binding = classify_instance(server, config_home=cfg, home=home)
            if not binding.login:
                continue
            if _credential_presence(binding) != Presence.PRESENT:
                continue
            refresh_instance(binding, config_home=cfg, home=home)
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except AuthError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None


@auth.command('logout')
@click.argument('instance')
def auth_logout(instance: str) -> None:
    """Remove the login grant for one login-capable catalog instance."""
    try:
        cfg = config_home()
        home = _resolved_home()
        _, catalog = _load_user_catalog()
        if instance not in catalog.servers:
            raise AuthError(f'unknown server {instance}')
        server = catalog.servers[instance]
        binding = classify_instance(server, config_home=cfg, home=home)
        logout_instance(binding)
    except PathConfigError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None
    except AuthError as exc:
        click.echo(str(exc), err=True)
        raise SystemExit(1) from None


def main() -> None:
    """Console entry point for the ``omcp-next`` script."""
    cli()  # pylint: disable=no-value-for-parameter
