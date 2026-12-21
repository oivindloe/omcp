# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Symlink runtime kubeconfig at the state home to the operator kube config."""

from pathlib import Path

from omcp.runtime.errors import RuntimePlanError


def ensure_kubeconfig_symlink(*, state_home: Path, home: Path) -> None:
    """Create or update ``<state_home>/kubeconfig`` as a symlink to ``$HOME/.kube/config``.

    Raise ``RuntimePlanError`` when the state path exists and is not a symlink.
    """
    source = (home / '.kube' / 'config').resolve()
    if not source.is_file():
        raise RuntimePlanError(f'kubeconfig not found at {source}')
    link = state_home / 'kubeconfig'
    if link.is_symlink():
        if link.resolve() == source:
            return
        link.unlink()
    elif link.exists():
        raise RuntimePlanError(
            f'{link} exists and is not a symlink; remove it or use a clean state home',
        )
    link.symlink_to(source)
