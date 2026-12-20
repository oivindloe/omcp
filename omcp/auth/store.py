# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Atomic writes and deletes for login grant files under the config home."""

import os
import pathlib
import tempfile

from omcp.auth.errors import AuthError

SECRET_DIR_MODE = 0o700
SECRET_FILE_MODE = 0o600


def _ensure_secret_parents(path: pathlib.Path) -> None:
    """Create missing ancestor directories with mode 0700 (umask-safe via chmod)."""
    missing: list[pathlib.Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for directory in reversed(missing):
        directory.mkdir(mode=SECRET_DIR_MODE)
        os.chmod(directory, SECRET_DIR_MODE)


def write_secret_file(path: pathlib.Path, text: str) -> None:
    """Atomically replace one secret file with mode 0600."""
    parent = path.parent
    tmp_path: pathlib.Path | None = None
    try:
        _ensure_secret_parents(parent)
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=parent,
            delete=False,
            prefix=f'.{path.name}.',
            suffix='.tmp',
        ) as handle:
            handle.write(text)
            tmp_path = pathlib.Path(handle.name)
        os.chmod(tmp_path, SECRET_FILE_MODE)
        os.replace(tmp_path, path)
        os.chmod(path, SECRET_FILE_MODE)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
        raise AuthError(str(path.resolve())) from exc
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
        raise


def delete_secret_file(path: pathlib.Path) -> bool:
    """Delete one grant file if it exists. Return whether a file was removed."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AuthError(str(path.resolve())) from exc
    return True
