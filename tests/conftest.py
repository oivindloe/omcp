# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Shared pytest fixtures for omcp tests."""

# mypy: disable-error-code=untyped-decorator

from pathlib import Path

import pytest  # pylint: disable=import-error


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``HOME`` at a temporary directory for the test."""
    monkeypatch.setenv('HOME', str(tmp_path))
    return tmp_path
