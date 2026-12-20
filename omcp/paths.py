# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Filesystem paths used by the omcp-next CLI."""

from __future__ import annotations

import os
import pathlib


def config_home() -> pathlib.Path:
    """Return the absolute ``$HOME/.config/omcp-next`` path without creating it.

    Reads ``HOME`` only; ignores ``XDG_CONFIG_HOME``. Raises ``RuntimeError`` when
    ``HOME`` is unset.
    """
    home = os.environ.get("HOME")
    if not home:
        raise RuntimeError("HOME is not set")
    return (pathlib.Path(home) / ".config" / "omcp-next").resolve()
