# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Runtime planning failures surfaced to the omcp-next CLI."""


class RuntimePlanError(Exception):
    """Raised when selection, requirements, compose, or Docker planning fails."""
