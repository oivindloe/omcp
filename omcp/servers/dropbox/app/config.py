# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Dropbox MCP process limits from DROPBOX_* environment variables."""

import os
from dataclasses import dataclass

_CONFIG_INVALID = 'Dropbox runtime configuration is invalid'

_DEFAULT_TIMEOUT_SEC = 120.0
_DEFAULT_RETRY_ATTEMPTS = 5
_DEFAULT_RETRY_MAX_WAIT_SEC = 60.0
_DEFAULT_UPLOAD_MAX_BYTES = 157286400
_DEFAULT_DOWNLOAD_MAX_BYTES = 268435456
_UPLOAD_CAP_MAX = 157286400
_DOWNLOAD_CAP_MAX = 536870912


@dataclass(frozen=True)
class RuntimeConfig:
    """Process limits read from DROPBOX_* env. Public port is not included."""

    timeout_sec: float
    retry_attempts: int
    retry_max_wait_sec: float
    upload_max_bytes: int
    download_max_bytes: int


def validate_runtime_config() -> RuntimeConfig:
    """Return defaults for unset vars. Raise ValueError when a set value is out of bounds."""
    return RuntimeConfig(
        timeout_sec=_timeout_sec(),
        retry_attempts=_retry_attempts(),
        retry_max_wait_sec=_retry_max_wait_sec(),
        upload_max_bytes=upload_max_bytes(),
        download_max_bytes=download_max_bytes(),
    )


def upload_max_bytes() -> int:
    """Return the upload cap, or raise ValueError when DROPBOX_UPLOAD_MAX_BYTES is outside 1..157286400."""
    return _bounded_int_env('DROPBOX_UPLOAD_MAX_BYTES', _DEFAULT_UPLOAD_MAX_BYTES, 1, _UPLOAD_CAP_MAX)


def download_max_bytes() -> int:
    """Return the download cap, or raise ValueError when DROPBOX_DOWNLOAD_MAX_BYTES is outside 1..536870912."""
    return _bounded_int_env('DROPBOX_DOWNLOAD_MAX_BYTES', _DEFAULT_DOWNLOAD_MAX_BYTES, 1, _DOWNLOAD_CAP_MAX)


def public_port() -> int:
    """Return DROPBOX_PUBLIC_PORT when it is an integer in 1..65535."""
    raw = os.environ.get('DROPBOX_PUBLIC_PORT', '').strip()
    if not raw:
        raise ValueError(_CONFIG_INVALID)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(_CONFIG_INVALID) from exc
    if value < 1 or value > 65535:
        raise ValueError(_CONFIG_INVALID)
    return value


def _timeout_sec() -> float:
    """Parse DROPBOX_TIMEOUT_SEC when set; empty means the documented default."""
    return float(_lower_bounded_int_env('DROPBOX_TIMEOUT_SEC', int(_DEFAULT_TIMEOUT_SEC), minimum=1))


def _retry_attempts() -> int:
    """Parse DROPBOX_RETRY_ATTEMPTS when set; empty means the documented default."""
    return _lower_bounded_int_env('DROPBOX_RETRY_ATTEMPTS', _DEFAULT_RETRY_ATTEMPTS, minimum=1)


def _retry_max_wait_sec() -> float:
    """Parse DROPBOX_RETRY_MAX_WAIT_SEC when set; empty means the documented default."""
    return _positive_number_env('DROPBOX_RETRY_MAX_WAIT_SEC', _DEFAULT_RETRY_MAX_WAIT_SEC)


def _lower_bounded_int_env(name: str, default: int, *, minimum: int) -> int:
    """Read one integer env var with a default and a minimum inclusive bound."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(_CONFIG_INVALID) from exc
    if value < minimum:
        raise ValueError(_CONFIG_INVALID)
    return value


def _positive_number_env(name: str, default: float) -> float:
    """Read one numeric env var with a default and a strict lower bound at zero."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(_CONFIG_INVALID) from exc
    if value <= 0:
        raise ValueError(_CONFIG_INVALID)
    return value


def _bounded_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    """Read one integer env var with inclusive lower and upper bounds."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(_CONFIG_INVALID) from exc
    if value < minimum or value > maximum:
        raise ValueError(_CONFIG_INVALID)
    return value
