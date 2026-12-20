# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
# ~

"""Auth failures with short messages that name an instance or path only."""


class AuthError(Exception):
    """Raised when auth classification, format reads, or login cannot proceed."""
