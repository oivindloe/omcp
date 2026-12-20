# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""omcp-next command-line interface."""

from pathlib import Path

import click

from omcp import __version__
from omcp.catalog import (
    Catalog,
    CatalogError,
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


def main() -> None:
    """Console entry point for the ``omcp-next`` script."""
    cli()  # pylint: disable=no-value-for-parameter
