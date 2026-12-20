# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Minimal Django settings so omcp tests can use OTestCase."""

import django
from django.conf import settings


def configure_django() -> None:
    """Configure sqlite in-memory Django once for the unittest process."""
    if settings.configured:
        return
    settings.configure(
        DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
        INSTALLED_APPS=[],
        SECRET_KEY='test-only',
        TEST_BREAK_ON_ERROR=False,
        TEST_DEBUG_MEM=False,
        TEST_PARALLEL=False,
    )
    django.setup()
