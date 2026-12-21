# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Apps Script API client: address resolution, project CRUD, locked RMW file ops."""

import threading
from collections.abc import Callable
from typing import Any

from googleapiclient.discovery import Resource

from .appscript_meta import get_bound_script_id as _meta_get_bound_script_id
from .appscript_meta import set_bound_script_id as _meta_set_bound_script_id
from .auth import get_script_service, get_sheets_service

# Apps Script Management API file types accepted by projects.updateContent.
SCRIPT_FILE_TYPES = frozenset({'SERVER_JS', 'HTML', 'JSON'})

# Every Apps Script project requires exactly one JSON manifest with this name;
# the Management API rejects (or silently drops the project) without it, so
# it can never be deleted through this client.
MANIFEST_NAME = 'appsscript'


class AppsScriptClient:
    """Wrapper around the Apps Script Management API with safe, locked file ops.

    Content mutations (upsert/delete/rename) never expose the raw
    `projects.updateContent` full-replace call; they go through a private
    getContent -> mutate in memory -> updateContent cycle, guarded by an
    in-process lock per resolved `script_id`, so concurrent MCP tool calls
    against the same project can't race and drop files.
    """

    def __init__(self, script_service: Resource | None = None, sheets_service: Resource | None = None) -> None:
        """Create a client; lazily builds Script/Sheets services if not injected (tests inject mocks)."""
        self._script_service = script_service
        self._sheets_service = sheets_service
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    @property
    def script_service(self) -> Resource:
        """Lazy-load the Apps Script Management API service."""
        if self._script_service is None:
            self._script_service = get_script_service()
        return self._script_service

    @property
    def sheets_service(self) -> Resource:
        """Lazy-load the Sheets API service (used for bound-script metadata)."""
        if self._sheets_service is None:
            self._sheets_service = get_sheets_service()
        return self._sheets_service

    # =========================================================================
    # Address resolution
    # =========================================================================

    def resolve_script_id(self, script_id: str = '', spreadsheet_id: str = '') -> str:
        """Resolve a script id, preferring an explicit `script_id` over a `spreadsheet_id` mapping.

        Args:
            script_id: Apps Script project id, if already known.
            spreadsheet_id: Spreadsheet id to look up via bound-script metadata
                when `script_id` is not given.

        Returns:
            The resolved Apps Script project id.

        Raises:
            ValueError: `script_ambiguous_address:...` when neither id is
                given; `script_not_resolved:...` when only `spreadsheet_id`
                is given and no bound-script metadata exists for it.
        """
        if script_id:
            return script_id
        if spreadsheet_id:
            resolved = _meta_get_bound_script_id(self.sheets_service, spreadsheet_id)
            if resolved is None:
                raise ValueError(f'script_not_resolved:{spreadsheet_id}')
            return resolved
        raise ValueError('script_ambiguous_address:script_id or spreadsheet_id is required')

    # =========================================================================
    # Project metadata / creation
    # =========================================================================

    def _project_summary(self, result: dict[str, Any]) -> dict[str, Any]:
        """Reshape a `projects.get`/`projects.create` response into a stable dict."""
        return {
            'script_id': result.get('scriptId'),
            'title': result.get('title'),
            'parent_id': result.get('parentId'),
            'create_time': result.get('createTime'),
            'update_time': result.get('updateTime'),
        }

    def get_project(self, script_id: str = '', spreadsheet_id: str = '') -> dict[str, Any]:
        """Return project metadata (script_id, title, parent_id, timestamps)."""
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        result = self.script_service.projects().get(scriptId=resolved).execute()
        return self._project_summary(result)

    def create_project(self, title: str = '') -> dict[str, Any]:
        """Create a standalone Apps Script project (not bound to any spreadsheet)."""
        body: dict[str, Any] = {}
        if title:
            body['title'] = title
        result = self.script_service.projects().create(body=body).execute()
        return self._project_summary(result)

    def create_bound_project(self, spreadsheet_id: str, title: str = '') -> dict[str, Any]:
        """Create a container-bound project under `spreadsheet_id` and record the mapping.

        The spreadsheet id doubles as the Drive file id used for `parentId`.
        After creation, writes the `spreadsheet_id -> script_id` mapping via
        `appscript_meta.set_bound_script_id` so later calls can address the
        project by `spreadsheet_id` alone.
        """
        if not spreadsheet_id:
            raise ValueError('invalid_input:spreadsheet_id is required')
        body: dict[str, Any] = {'parentId': spreadsheet_id}
        if title:
            body['title'] = title
        result = self.script_service.projects().create(body=body).execute()
        summary = self._project_summary(result)
        _meta_set_bound_script_id(self.sheets_service, spreadsheet_id, summary['script_id'])
        return summary

    def register_bound_script(self, spreadsheet_id: str, script_id: str) -> dict[str, Any]:
        """Record (or update) the `spreadsheet_id -> script_id` mapping for a pre-existing project."""
        _meta_set_bound_script_id(self.sheets_service, spreadsheet_id, script_id)
        return {'success': True, 'spreadsheet_id': spreadsheet_id, 'script_id': script_id}

    def get_bound_script_id(self, spreadsheet_id: str) -> dict[str, Any]:
        """Return `{'script_id': ...}` for the bound-script mapping, or raise if unset.

        Raises:
            ValueError: `script_not_resolved:...` when no mapping exists.
        """
        script_id = _meta_get_bound_script_id(self.sheets_service, spreadsheet_id)
        if script_id is None:
            raise ValueError(f'script_not_resolved:{spreadsheet_id}')
        return {'script_id': script_id}

    # =========================================================================
    # Locked read-modify-write content helpers
    # =========================================================================

    def _get_lock(self, script_id: str) -> threading.Lock:
        """Return the per-`script_id` lock, creating it under a small guard lock if needed."""
        with self._locks_guard:
            lock = self._locks.get(script_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[script_id] = lock
            return lock

    def _replace_content(
        self, script_id: str, mutator: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Locked getContent -> mutate in memory -> updateContent with the full file array.

        `mutator` receives the current file list and returns the full
        post-mutation file list (unchanged files + required manifest
        included); this is sent verbatim to `updateContent`, which replaces
        the entire project source. This method is intentionally private:
        never expose it (or a thin wrapper that omits files) as a public
        "replace all" API — callers must go through `upsert_files`,
        `delete_files`, or `rename_file`.
        """
        lock = self._get_lock(script_id)
        with lock:
            content = self.script_service.projects().getContent(scriptId=script_id).execute()
            existing = content.get('files', []) or []
            updated = mutator(existing)
            self.script_service.projects().updateContent(scriptId=script_id, body={'files': updated}).execute()
            return updated

    @staticmethod
    def _file_view(file: dict[str, Any], include_source: bool) -> dict[str, Any]:
        """Project one Apps Script file dict down to `name`/`type` (+ optional `source`)."""
        view = {'name': file.get('name'), 'type': file.get('type')}
        if include_source:
            view['source'] = file.get('source', '')
        return view

    def _validate_upsert_file(self, file: dict[str, Any]) -> None:
        """Raise `invalid_input:...` for a malformed upsert file dict."""
        if not file.get('name'):
            raise ValueError('invalid_input:file name is required')
        if file.get('type') not in SCRIPT_FILE_TYPES:
            raise ValueError(f'invalid_input:unknown file type {file.get("type")!r}')

    def _merge_upsert(self, existing: list[dict[str, Any]], files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Merge `files` into `existing` by name; validates each file before merging."""
        by_name = {f['name']: dict(f) for f in existing}
        for file in files:
            self._validate_upsert_file(file)
            by_name[file['name']] = {
                'name': file['name'],
                'type': file['type'],
                'source': file.get('source', ''),
            }
        return list(by_name.values())

    def _remove_names(self, existing: list[dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
        """Drop files named in `names` from `existing`; refuses the manifest and missing names."""
        if MANIFEST_NAME in names:
            raise ValueError(f'script_manifest_required:{MANIFEST_NAME}')
        existing_names = {f['name'] for f in existing}
        missing = [name for name in names if name not in existing_names]
        if missing:
            raise ValueError(f'script_file_not_found:{missing[0]}')
        to_remove = set(names)
        return [f for f in existing if f['name'] not in to_remove]

    def _apply_rename(self, existing: list[dict[str, Any]], old_name: str, new_name: str) -> list[dict[str, Any]]:
        """Rename `old_name` to `new_name` within `existing`; refuses missing source or a name collision."""
        names = {f['name'] for f in existing}
        if old_name not in names:
            raise ValueError(f'script_file_not_found:{old_name}')
        if new_name != old_name and new_name in names:
            raise ValueError(f'script_file_exists:{new_name}')
        return [{**f, 'name': new_name} if f['name'] == old_name else f for f in existing]

    # =========================================================================
    # File ops (public)
    # =========================================================================

    def list_files(self, script_id: str = '', spreadsheet_id: str = '', include_source: bool = False) -> dict[str, Any]:
        """List files in the resolved project: `name`/`type` (+ `source` when `include_source`)."""
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        content = self.script_service.projects().getContent(scriptId=resolved).execute()
        files = content.get('files', []) or []
        return {'script_id': resolved, 'files': [self._file_view(f, include_source) for f in files]}

    def get_file(self, name: str, script_id: str = '', spreadsheet_id: str = '') -> dict[str, Any]:
        """Return one file's `name`/`type`/`source` by name.

        Raises:
            ValueError: `script_file_not_found:...` when no file matches `name`.
        """
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        content = self.script_service.projects().getContent(scriptId=resolved).execute()
        for file in content.get('files', []) or []:
            if file.get('name') == name:
                return self._file_view(file, include_source=True)
        raise ValueError(f'script_file_not_found:{name}')

    def upsert_files(
        self, files: list[dict[str, Any]], script_id: str = '', spreadsheet_id: str = ''
    ) -> dict[str, Any]:
        """Create or update files by name, preserving every other file (including the manifest).

        Each entry in `files` needs `name`, `type` (one of `SCRIPT_FILE_TYPES`),
        and optional `source` (defaults to `''`).

        Raises:
            ValueError: `invalid_input:...` for a missing name or unknown type.
        """
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        updated = self._replace_content(resolved, lambda existing: self._merge_upsert(existing, files))
        return {
            'success': True,
            'script_id': resolved,
            'files': [self._file_view(f, include_source=False) for f in updated],
        }

    def delete_files(self, names: list[str], script_id: str = '', spreadsheet_id: str = '') -> dict[str, Any]:
        """Delete files by name, refusing to delete the required manifest.

        Raises:
            ValueError: `script_manifest_required:...` if `names` includes the
                manifest; `script_file_not_found:...` for any other missing name.
        """
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        updated = self._replace_content(resolved, lambda existing: self._remove_names(existing, names))
        return {
            'success': True,
            'script_id': resolved,
            'deleted': list(names),
            'files': [self._file_view(f, include_source=False) for f in updated],
        }

    def rename_file(
        self, old_name: str, new_name: str, script_id: str = '', spreadsheet_id: str = ''
    ) -> dict[str, Any]:
        """Rename one file, preserving every other file.

        Raises:
            ValueError: `script_file_not_found:...` when `old_name` is missing;
                `script_file_exists:...` when `new_name` already names another file.
        """
        resolved = self.resolve_script_id(script_id, spreadsheet_id)
        # Same name is a no-op for content; still verify the source file exists
        # without calling updateContent.
        if old_name == new_name:
            content = self.script_service.projects().getContent(scriptId=resolved).execute()
            files = content.get('files', []) or []
            if not any(f.get('name') == old_name for f in files):
                raise ValueError(f'script_file_not_found:{old_name}')
            updated = files
        else:
            updated = self._replace_content(resolved, lambda existing: self._apply_rename(existing, old_name, new_name))
        return {
            'success': True,
            'script_id': resolved,
            'old_name': old_name,
            'new_name': new_name,
            'files': [self._file_view(f, include_source=False) for f in updated],
        }


# Global client instance, mirroring `sheets_client.get_client`.
_client: AppsScriptClient | None = None
_client_guard = threading.Lock()


def get_appscript_client() -> AppsScriptClient:
    """Get the process-wide `AppsScriptClient` instance, creating it lazily.

    Creation is guarded so concurrent first access cannot produce two clients
    (and two separate per-script_id lock maps), which would defeat RMW locking.
    """
    global _client
    if _client is None:
        with _client_guard:
            if _client is None:
                _client = AppsScriptClient()
    return _client
