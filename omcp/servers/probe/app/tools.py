# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Dependency-free tools exposed by the probe server."""


def probe_ping() -> dict[str, bool | str]:
    """Report that the Streamable HTTP probe is ready."""
    return {'ok': True, 'transport': 'streamable-http'}
