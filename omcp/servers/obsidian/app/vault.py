# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Jailed filesystem tools for one Obsidian vault."""

import base64
import os
from pathlib import Path

_MAX_BYTES = 1_048_576
_MAX_MATCHES = 100


class Vault:
    """Read and edit files under one vault root, never outside it or inside `.obsidian`."""

    def __init__(self, root: Path) -> None:
        """Remember the vault root. The directory must already exist."""
        self.root = root.resolve()

    def list_directory(self, path: str = '') -> dict[str, object]:
        """List one directory level. An empty path is the vault root."""
        resolved = self._resolve(path, allow_root=True)
        if isinstance(resolved, dict):
            return resolved
        if not resolved.is_dir():
            return _fail('not_found', f'not a directory: {path}')
        entries: list[dict[str, str]] = []
        for child in sorted(resolved.iterdir(), key=lambda item: item.name):
            if child.name == '.obsidian':
                continue
            entries.append({'name': child.name, 'kind': _kind(child)})
        return {'ok': True, 'entries': entries}

    def read_file(self, path: str) -> dict[str, object]:
        """Return UTF-8 text or base64 bytes, refusing files over 1 MiB."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if not resolved.is_file():
            return _fail('not_found', f'not a file: {path}')
        if resolved.stat().st_size > _MAX_BYTES:
            return _fail('too_large', f'{path} exceeds 1 MiB')
        data = resolved.read_bytes()
        try:
            content = data.decode('utf-8')
        except UnicodeError:
            return {'ok': True, 'encoding': 'base64', 'content': base64.b64encode(data).decode('ascii')}
        return {'ok': True, 'encoding': 'utf-8', 'content': content}

    def write_file(self, path: str, content: str) -> dict[str, object]:
        """Create or replace a UTF-8 file. The parent directory must already exist."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if resolved.exists() and not resolved.is_file():
            return _fail('invalid_path', f'not a file: {path}')
        if not resolved.parent.is_dir():
            return _fail('parent_missing', f'parent directory does not exist: {path}')
        try:
            resolved.write_text(content, encoding='utf-8')
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        return {'ok': True}

    def edit_file(self, path: str, old: str, new: str) -> dict[str, object]:
        """Replace the single occurrence of ``old``. Does not create the file."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if not resolved.is_file():
            return _fail('not_found', f'not a file: {path}')
        try:
            text = resolved.read_text(encoding='utf-8')
        except UnicodeError:
            return _fail('invalid_path', f'{path} is not utf-8 text')
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        count = text.count(old)
        if count == 0:
            return _fail('no_match', f'old text not found in {path}')
        if count != 1:
            return _fail('ambiguous_match', f'old text occurs {count} times in {path}')
        try:
            resolved.write_text(text.replace(old, new, 1), encoding='utf-8')
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        return {'ok': True}

    def append_file(self, path: str, content: str) -> dict[str, object]:
        """Append UTF-8 text, creating the file when it is missing. No extra newline."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if resolved.exists() and not resolved.is_file():
            return _fail('invalid_path', f'not a file: {path}')
        if not resolved.parent.is_dir():
            return _fail('parent_missing', f'parent directory does not exist: {path}')
        try:
            with resolved.open('a', encoding='utf-8') as handle:
                handle.write(content)
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        return {'ok': True}

    def search(self, query: str, kind: str) -> dict[str, object]:
        """Search filenames or UTF-8 content. At most 100 case-sensitive substring matches."""
        if kind not in {'filename', 'content'}:
            return _fail('invalid_path', f'unknown search kind: {kind}')
        matches: list[dict[str, object]] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [name for name in dirnames if name != '.obsidian']
            for filename in filenames:
                real = Path(dirpath, filename).resolve()
                try:
                    relative = real.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                if '.obsidian' in relative.split('/'):
                    continue
                if kind == 'filename':
                    if query in relative:
                        matches.append({'path': relative})
                else:
                    matches.extend(self._content_matches(real, relative, query, _MAX_MATCHES - len(matches)))
                if len(matches) >= _MAX_MATCHES:
                    return {'ok': True, 'matches': matches[:_MAX_MATCHES]}
        return {'ok': True, 'matches': matches}

    def create_directory(self, path: str) -> dict[str, object]:
        """Create a directory and any missing parents inside the vault."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if resolved.exists() and not resolved.is_dir():
            return _fail('invalid_path', f'not a directory: {path}')
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        return {'ok': True}

    def remove_empty_directory(self, path: str) -> dict[str, object]:
        """Remove one empty directory. Refuse the vault root and non-empty directories."""
        resolved = self._resolve(path, allow_root=False)
        if isinstance(resolved, dict):
            return resolved
        if resolved == self.root:
            return _fail('invalid_path', 'cannot remove the vault root')
        if not resolved.is_dir():
            return _fail('not_found', f'not a directory: {path}')
        if any(resolved.iterdir()):
            return _fail('not_empty', f'{path} is not empty')
        resolved.rmdir()
        return {'ok': True}

    def _resolve(self, path: str, *, allow_root: bool) -> Path | dict[str, object]:
        """Return a real path inside the vault, or an invalid_path failure."""
        if path == '':
            if allow_root:
                return self.root
            return _fail('invalid_path', 'path is empty')
        if path.startswith('/') or path.startswith('\\'):
            return _fail('invalid_path', 'absolute paths are not allowed')
        parts = Path(path).parts
        if any(part in {'..', '.obsidian'} for part in parts):
            return _fail('invalid_path', 'path is outside the vault or inside .obsidian')
        candidate = self.root.joinpath(*parts)
        try:
            real = candidate.resolve()
        except OSError as exc:
            return _fail('invalid_path', str(exc))
        try:
            relative = real.relative_to(self.root)
        except ValueError:
            return _fail('invalid_path', 'path escapes the vault')
        if any(part == '.obsidian' for part in relative.parts):
            return _fail('invalid_path', 'path is outside the vault or inside .obsidian')
        return real

    def _content_matches(
        self,
        file_path: Path,
        relative: str,
        query: str,
        limit: int,
    ) -> list[dict[str, object]]:
        """Return matching lines, skipping binary files and files over 1 MiB."""
        if limit <= 0:
            return []
        try:
            if file_path.stat().st_size > _MAX_BYTES:
                return []
            text = file_path.read_text(encoding='utf-8')
        except OSError:
            return []
        except UnicodeError:
            return []
        found: list[dict[str, object]] = []
        for index, line in enumerate(text.splitlines(), start=1):
            if query not in line:
                continue
            found.append({'path': relative, 'line': index, 'text': line})
            if len(found) >= limit:
                break
        return found


def _kind(path: Path) -> str:
    """Classify a directory entry without following the list into another tree."""
    if path.is_dir():
        return 'directory'
    if path.is_file():
        return 'file'
    return 'other'


def _fail(code: str, message: str) -> dict[str, object]:
    """Build the shared failure payload. Callers do not raise for these cases."""
    return {'ok': False, 'error': code, 'message': message}
