# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""RFC 7636 PKCE verifier and S256 challenge generation."""

import base64
import hashlib
import secrets


def generate_pkce() -> tuple[str, str, str]:
    """Return ``(verifier, challenge, 'S256')``."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return verifier, challenge, 'S256'
