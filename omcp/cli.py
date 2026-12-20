# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""omcp-next command-line interface."""

import click

from omcp import __version__
from omcp.paths import config_home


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
    """Print product name, command name, and config directory."""
    home = config_home()
    click.echo('product: omcp')
    click.echo('command: omcp-next')
    click.echo(f'config_home: {home}')


def main() -> None:
    """Console entry point for the ``omcp-next`` script."""
    cli()  # pylint: disable=no-value-for-parameter
