# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Resolve packaged first-party server and auth-proxy directories."""

from pathlib import Path

import omcp


def package_root() -> Path:
    """Return the installed or source ``omcp`` package directory."""
    return Path(omcp.__file__).resolve().parent


def servers_root() -> Path:
    """Return ``package_root() / 'servers'``."""
    return package_root() / 'servers'


def auth_proxy_root() -> Path:
    """Return ``package_root() / 'auth_proxy'``."""
    return package_root() / 'auth_proxy'
