# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Filesystem paths used by the omcp-next CLI."""

import os
import pathlib
import sys


class PathConfigError(Exception):
    """Raised when ``HOME`` or an XDG base path cannot be resolved."""


def _require_home() -> str:
    """Return a non-empty ``HOME`` or raise ``PathConfigError``."""
    home = os.environ.get('HOME')
    if home is None or home == '':
        raise PathConfigError('HOME is not set')
    return home


def _default_config_base(home: str) -> pathlib.Path:
    """Return the platform default config base under ``home`` (no leaf directory)."""
    if sys.platform == 'darwin':
        return pathlib.Path(home) / 'Library' / 'Application Support'
    return pathlib.Path(home) / '.config'


def _default_state_base(home: str) -> pathlib.Path:
    """Return the platform default state base under ``home`` (ignores ``XDG_CACHE_HOME``)."""
    if sys.platform == 'darwin':
        return pathlib.Path(home) / 'Library' / 'Caches'
    return pathlib.Path(home) / '.local' / 'state'


def _xdg_base(env_var: str, default_under_home: pathlib.Path) -> pathlib.Path:
    """Resolve an XDG base directory, honoring empty-as-unset and absolute paths."""
    raw = os.environ.get(env_var)
    if raw is None or raw == '':
        return default_under_home
    if not os.path.isabs(raw):
        raise PathConfigError(f'{env_var} must be an absolute path')
    return pathlib.Path(raw)


def config_home() -> pathlib.Path:
    """Return the absolute config home without creating it."""
    home = _require_home()
    base = _xdg_base('XDG_CONFIG_HOME', _default_config_base(home))
    return (base / 'omcp-next').resolve()


def state_home() -> pathlib.Path:
    """Return the absolute state home without creating it."""
    home = _require_home()
    base = _xdg_base('XDG_STATE_HOME', _default_state_base(home))
    return (base / 'omcp-next').resolve()
