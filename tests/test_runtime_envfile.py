# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for runtime ``.env`` file writing."""

import tempfile
from pathlib import Path
from typing import Literal
from unittest.mock import patch

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.runtime.envfile import write_runtime_env
from tests import django_setup

django_setup.configure_django()


class _WriteFailsHandle:
    """Context manager whose ``write`` raises a fixed ``OSError``."""

    def __enter__(self) -> _WriteFailsHandle:
        return self

    def __exit__(self, *_args: object) -> Literal[False]:
        return False

    def write(self, _data: str) -> None:
        raise OSError('disk full')


@tag('omcp')
class TestRuntimeEnvfile(OTestCase):
    """``write_runtime_env`` preserves write failures after ``fdopen`` succeeds."""

    def test_write_failure_surfaces_original_oserror(self) -> None:
        """A failing ``write`` must not be masked by a second ``close`` on the same fd."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'runtime.env'
            with patch('omcp.runtime.envfile.os.fdopen', return_value=_WriteFailsHandle()):
                with self.assertRaises(OSError) as ctx:
                    write_runtime_env(target, {'KEY': 'value'})
            self.assertIn('disk full', str(ctx.exception))
