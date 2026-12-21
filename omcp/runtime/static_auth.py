# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Map static API-key files onto auth-proxy header environment."""

import base64
import json
from dataclasses import dataclass

from omcp.runtime.errors import RuntimePlanError


@dataclass(frozen=True, slots=True)
class StaticAuth:
    """Headers a static-key proxy sends upstream."""

    header_name: str
    header_value: str
    extra_headers_json: str


def static_auth_env_names(instance_name: str) -> tuple[str, str, str]:
    """Return the runtime env names that carry one instance's static headers."""
    prefix = instance_name.upper().replace('-', '_')
    return (
        f'{prefix}_AUTH_HEADER_NAME',
        f'{prefix}_AUTH_HEADER_VALUE',
        f'{prefix}_EXTRA_HEADERS',
    )


def static_auth(vendor: str, text: str) -> StaticAuth:
    """Map a key file onto the vendor's header scheme."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if vendor in ('glitchtip', 'umami'):
        if not lines:
            raise RuntimePlanError(f'{vendor} API key file is empty')
        return StaticAuth('Authorization', f'Bearer {lines[-1]}', '{}')
    if len(lines) == 1:
        return StaticAuth('Authorization', f'Bearer {lines[0]}', '{}')
    if len(lines) == 2 and vendor == 'atlassian':
        encoded = base64.b64encode(f'{lines[0]}:{lines[1]}'.encode()).decode('ascii')
        return StaticAuth('Authorization', f'Basic {encoded}', '{}')
    if len(lines) == 2 and vendor == 'datadog':
        extra = json.dumps({'DD_APPLICATION_KEY': lines[1]}, separators=(',', ':'))
        return StaticAuth('DD_API_KEY', lines[0], extra)
    raise RuntimePlanError(
        f'{vendor} API key file must contain one secret, or two lines for paired credentials',
    )
