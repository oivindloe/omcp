# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Drive v3 client for folder-safe placement and content locks.

Create, copy, move, rename, and trash require a destination folder preflighted through
``files.get``: a service account's My Drive has zero quota, so a file created or
moved without an explicit validated parent lands somewhere unusable. Lock,
unlock, and lock-status reads need only ``file_id`` and use Drive content
restrictions instead of parent placement.

All calls set ``supportsAllDrives`` so Shared Drive items behave like My Drive
items. Results are normalized to bounded shapes for the MCP tools.
"""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from drive_media import (  # pylint: disable=import-error
    DriveMediaRequest,
    fetch_drive_media,
)
from googleapiclient.http import MediaFileUpload

from .auth import get_auth_request, get_credentials, get_drive_service

NATIVE_MIME_TYPES = {
    'spreadsheet': 'application/vnd.google-apps.spreadsheet',
    'presentation': 'application/vnd.google-apps.presentation',
    'document': 'application/vnd.google-apps.document',
    'folder': 'application/vnd.google-apps.folder',
}
# Drive's files.copy does not support folders, so a folder is a valid creation
# type and destination but never a copy source.
COPYABLE_MIME_TYPES = frozenset(mime_type for name, mime_type in NATIVE_MIME_TYPES.items() if name != 'folder')
FOLDER_MIME_TYPE = NATIVE_MIME_TYPES['folder']
SHORTCUT_MIME_TYPE = 'application/vnd.google-apps.shortcut'

# Mutation metadata excludes read-only size; download preflight owns that field.
FILE_FIELDS = 'id,name,mimeType,parents,driveId,webViewLink'
DOWNLOAD_FILE_FIELDS = 'id,name,mimeType,size'
LOCK_FIELDS = 'id,mimeType,contentRestrictions'
CSVQUERY_FIELDS = 'id,name,mimeType,modifiedTime,md5Checksum,version,size'
DEFAULT_DOWNLOAD_MAX_BYTES = 50 * 1024 * 1024
UPLOAD_TRANSFER_DEADLINE_SEC = 900

DRAWING_MIME_TYPE = 'application/vnd.google-apps.drawing'


@dataclass(frozen=True)
class NativeExportFormat:
    """Bind one canonical export MIME to all accepted names and suffixes."""

    mime_type: str
    extension: str
    names: tuple[str, ...]
    valid_extensions: tuple[str, ...] = ()


NATIVE_EXPORT_FORMATS: dict[str, tuple[NativeExportFormat, ...]] = {
    NATIVE_MIME_TYPES['document']: (
        NativeExportFormat('application/pdf', '.pdf', ('pdf',)),
        NativeExportFormat(
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document', '.docx', ('docx',)
        ),
        NativeExportFormat('application/vnd.oasis.opendocument.text', '.odt', ('odt',)),
        NativeExportFormat('application/rtf', '.rtf', ('rtf',)),
        NativeExportFormat('text/plain', '.txt', ('txt',)),
        NativeExportFormat('application/zip', '.zip', ('zip',)),
        NativeExportFormat('application/epub+zip', '.epub', ('epub',)),
    ),
    NATIVE_MIME_TYPES['spreadsheet']: (
        NativeExportFormat('application/pdf', '.pdf', ('pdf',)),
        NativeExportFormat('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', '.xlsx', ('xlsx',)),
        NativeExportFormat('application/vnd.oasis.opendocument.spreadsheet', '.ods', ('ods',)),
        NativeExportFormat('text/csv', '.csv', ('csv',)),
        NativeExportFormat('text/tab-separated-values', '.tsv', ('tsv',)),
        NativeExportFormat('application/zip', '.zip', ('zip',)),
    ),
    NATIVE_MIME_TYPES['presentation']: (
        NativeExportFormat('application/pdf', '.pdf', ('pdf',)),
        NativeExportFormat(
            'application/vnd.openxmlformats-officedocument.presentationml.presentation', '.pptx', ('pptx',)
        ),
        NativeExportFormat('application/vnd.oasis.opendocument.presentation', '.odp', ('odp',)),
        NativeExportFormat('text/plain', '.txt', ('txt',)),
    ),
    DRAWING_MIME_TYPE: (
        NativeExportFormat('application/pdf', '.pdf', ('pdf',)),
        NativeExportFormat('image/jpeg', '.jpg', ('jpg', 'jpeg'), ('.jpg', '.jpeg')),
        NativeExportFormat('image/png', '.png', ('png',)),
        NativeExportFormat('image/svg+xml', '.svg', ('svg',)),
    ),
}
STORED_MIME_EXTENSIONS = {
    'application/pdf': '.pdf',
    'application/octet-stream': '.bin',
    'application/zip': '.zip',
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/svg+xml': '.svg',
    'text/csv': '.csv',
    'text/plain': '.txt',
    'text/tab-separated-values': '.tsv',
}
# Stored JPEG accepts either suffix so an existing .jpeg is not doubled with .jpg.
STORED_MIME_VALID_EXTENSIONS = {
    'image/jpeg': ('.jpg', '.jpeg'),
}

MAX_FILE_ID_LENGTH = 1024
MAX_NAME_LENGTH = 250
MAX_REASON_LENGTH = 500
MAX_PAGE_TOKEN_LENGTH = 4096
MAX_SEARCH_TERM_LENGTH = 250
LIST_PAGE_SIZE = 100
LIST_FIELDS = f'nextPageToken,files({FILE_FIELDS})'

_MALFORMED_FILE_RESPONSE = 'malformed Google Drive file response'
_MALFORMED_LOCK_RESPONSE = 'malformed Google Drive lock response'
_MALFORMED_FRESHNESS_RESPONSE = 'malformed Google Drive freshness response'
_MALFORMED_LIST_RESPONSE = 'malformed Google Drive list response'


def _has_unsafe_characters(value: str) -> bool:
    """Return whether a string carries control characters that break requests."""
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def validate_file_id(file_id: str, *, label: str = 'file_id') -> str:
    """Return a bounded whitespace-free Drive id or reject caller input."""
    if (
        not isinstance(file_id, str)
        or not file_id
        or len(file_id) > MAX_FILE_ID_LENGTH
        or any(character.isspace() for character in file_id)
        or _has_unsafe_characters(file_id)
    ):
        raise ValueError(f'invalid_input:{label} must be a non-empty whitespace-free Drive id')
    return file_id


def validate_page_token(page_token: str) -> str:
    """Return a bounded Drive continuation token, or '' when the first page is requested."""
    if not isinstance(page_token, str):
        raise ValueError('invalid_input:page_token must be a string')
    normalized = page_token.strip()
    if not normalized:
        return ''
    if len(normalized) > MAX_PAGE_TOKEN_LENGTH:
        raise ValueError('invalid_input:page_token is too long')
    if any(character.isspace() for character in normalized):
        raise ValueError('invalid_input:page_token must not contain whitespace')
    if _has_unsafe_characters(normalized):
        raise ValueError('invalid_input:page_token contains control characters')
    return normalized


def validate_search_term(value: str, *, label: str) -> str:
    """Return one bounded Drive query fragment or reject caller input."""
    if not isinstance(value, str):
        raise ValueError(f'invalid_input:{label} must be a string')
    normalized = value.strip()
    if not normalized:
        raise ValueError(f'invalid_input:{label} must not be empty')
    if len(normalized) > MAX_SEARCH_TERM_LENGTH:
        raise ValueError(f'invalid_input:{label} is too long')
    if _has_unsafe_characters(normalized):
        raise ValueError(f'invalid_input:{label} contains control characters')
    return normalized


def validate_file_name(name: str) -> str:
    """Trim and validate a bounded Drive file name without control characters."""
    if not isinstance(name, str):
        raise ValueError('invalid_input:name must be a string')
    normalized = name.strip()
    if not normalized:
        raise ValueError('invalid_input:name must not be empty')
    if len(normalized) > MAX_NAME_LENGTH:
        raise ValueError(f'invalid_input:name must be at most {MAX_NAME_LENGTH} characters')
    if _has_unsafe_characters(normalized):
        raise ValueError('invalid_input:name must not contain control characters')
    return normalized


def validate_lock_reason(reason: str) -> str:
    """Trim an optional lock reason or reject control characters and overlong text."""
    if not isinstance(reason, str):
        raise ValueError('invalid_input:reason must be a string')
    normalized = reason.strip()
    if len(normalized) > MAX_REASON_LENGTH:
        raise ValueError(f'invalid_input:reason must be at most {MAX_REASON_LENGTH} characters')
    if _has_unsafe_characters(normalized):
        raise ValueError('invalid_input:reason must not contain control characters')
    return normalized


def normalize_lock_status(value: Any) -> dict[str, Any]:
    """Map one Drive file payload to the bounded lock result used by tools."""
    if not isinstance(value, dict):
        raise RuntimeError(_MALFORMED_LOCK_RESPONSE)
    file_id_raw = value.get('id')
    if not isinstance(file_id_raw, str) or not file_id_raw:
        raise RuntimeError(_MALFORMED_LOCK_RESPONSE)
    result: dict[str, Any] = {'file_id': file_id_raw}
    restrictions = value.get('contentRestrictions')
    if restrictions is None or restrictions == []:
        result['locked'] = False
        return result
    if not isinstance(restrictions, list):
        raise RuntimeError(_MALFORMED_LOCK_RESPONSE)
    first = restrictions[0]
    if not isinstance(first, dict):
        raise RuntimeError(_MALFORMED_LOCK_RESPONSE)
    result['locked'] = first.get('readOnly') is True
    reason = first.get('reason')
    if isinstance(reason, str) and reason:
        result['reason'] = reason
    if first.get('ownerRestricted') is True:
        result['owner_restricted'] = True
    if first.get('systemRestricted') is True:
        result['system_restricted'] = True
    restriction_time = first.get('restrictionTime')
    if isinstance(restriction_time, str) and restriction_time:
        result['restriction_time'] = restriction_time
    return result


def _restriction_matches(status: dict[str, Any], *, owner_restricted: bool, reason: str) -> bool:
    """Return whether current lock flags already match a requested lock."""
    if status.get('locked') is not True:
        return False
    if status.get('owner_restricted', False) != owner_restricted:
        return False
    current_reason = status.get('reason', '')
    return isinstance(current_reason, str) and current_reason == reason


def validate_file_type(file_type: str) -> str:
    """Map a strict native file-type name to its Google MIME type."""
    if not isinstance(file_type, str) or file_type not in NATIVE_MIME_TYPES:
        supported = ', '.join(sorted(NATIVE_MIME_TYPES))
        raise ValueError(f'invalid_input:file_type must be one of {supported}')
    return NATIVE_MIME_TYPES[file_type]


def _escape_drive_query_literal(value: str) -> str:
    """Escape one user fragment for embedding in a Drive ``q`` string."""
    return value.replace('\\', '\\\\').replace("'", "\\'")


def _parent_list_query(folder_id: str) -> str:
    """Build the Drive ``q`` clause that lists direct children of one folder."""
    escaped = _escape_drive_query_literal(folder_id)
    return f"'{escaped}' in parents and trashed = false"


def _fulltext_contains_clause(term: str) -> str:
    """Format one fullText contains clause, double-quoting multi-word phrases."""
    validated = validate_search_term(term, label='full_text')
    escaped = _escape_drive_query_literal(validated)
    if any(character.isspace() for character in validated):
        return f'fullText contains \'"{escaped}"\''
    return f"fullText contains '{escaped}'"


def _build_search_query(name: str, full_text: str) -> str:
    """Compose one files.list query from optional name and full-text terms."""
    clauses: list[str] = []
    if name:
        escaped_name = _escape_drive_query_literal(validate_search_term(name, label='name'))
        clauses.append(f"name contains '{escaped_name}'")
    if full_text:
        clauses.append(_fulltext_contains_clause(full_text))
    return ' and '.join(clauses) + ' and trashed = false'


def _project_list_page(value: Any) -> dict[str, Any]:
    """Project one files.list page to normalized entries and a continuation token."""
    if not isinstance(value, dict):
        raise RuntimeError(_MALFORMED_LIST_RESPONSE)
    raw_files = value.get('files', [])
    if not isinstance(raw_files, list):
        raise RuntimeError(_MALFORMED_LIST_RESPONSE)
    entries = [normalize_file(item) for item in raw_files if isinstance(item, dict)]
    raw_next = value.get('nextPageToken', '')
    if raw_next is None:
        raw_next = ''
    if not isinstance(raw_next, str):
        raise RuntimeError(_MALFORMED_LIST_RESPONSE)
    return {
        'entries': entries,
        'has_more': bool(raw_next),
        'next_page_token': raw_next,
    }


def normalize_file(value: Any) -> dict[str, Any]:
    """Map one Drive file payload to the generic result shape used by tools.

    Required identity fields must be present and typed; optional Drive fields
    are omitted rather than reported as empty so callers never see invented
    locations. Anything else is treated as a malformed response, not a success.
    """
    if not isinstance(value, dict):
        raise RuntimeError(_MALFORMED_FILE_RESPONSE)
    required: dict[str, Any] = {}
    for source, target in (('id', 'file_id'), ('name', 'name'), ('mimeType', 'mime_type')):
        raw = value.get(source)
        if not isinstance(raw, str) or not raw:
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        required[target] = raw
    parents = value.get('parents', [])
    if not isinstance(parents, list) or not all(isinstance(parent, str) and parent for parent in parents):
        raise RuntimeError(_MALFORMED_FILE_RESPONSE)
    result: dict[str, Any] = {
        'file_id': required['file_id'],
        'name': required['name'],
        'mime_type': required['mime_type'],
        'parents': list(parents),
    }
    for source, target in (('driveId', 'drive_id'), ('webViewLink', 'web_view_link')):
        raw = value.get(source)
        if raw is None:
            continue
        if not isinstance(raw, str) or not raw:
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        result[target] = raw
    return result


def normalize_download_metadata(value: Any) -> dict[str, Any]:
    """Map bounded download metadata and strictly parse an optional Drive size."""
    if not isinstance(value, dict):
        raise RuntimeError(_MALFORMED_FILE_RESPONSE)
    result: dict[str, Any] = {}
    for source, target in (('id', 'file_id'), ('name', 'name'), ('mimeType', 'mime_type')):
        raw = value.get(source)
        if not isinstance(raw, str) or not raw:
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        result[target] = raw
    raw_size = value.get('size')
    if raw_size is not None:
        if not isinstance(raw_size, str) or not raw_size.isdigit():
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        result['size_bytes'] = int(raw_size)
    return result


def normalize_csvquery_metadata(value: Any) -> dict[str, object]:
    """Map a Drive response to stable JSON types used by snapshot metadata."""
    if not isinstance(value, dict):
        raise RuntimeError(_MALFORMED_FRESHNESS_RESPONSE)
    result: dict[str, object] = {}
    for source, target in (
        ('id', 'file_id'),
        ('name', 'name'),
        ('mimeType', 'mime_type'),
        ('modifiedTime', 'modified_time'),
    ):
        raw = value.get(source)
        if not isinstance(raw, str) or not raw:
            raise RuntimeError(_MALFORMED_FRESHNESS_RESPONSE)
        result[target] = raw
    for source, target in (
        ('md5Checksum', 'md5_checksum'),
        ('version', 'version'),
        ('size', 'size'),
    ):
        raw = value.get(source)
        if raw is not None and (not isinstance(raw, str) or not raw):
            raise RuntimeError(_MALFORMED_FRESHNESS_RESPONSE)
        result[target] = raw
    return result


def download_max_bytes() -> int:
    """Return the configured raw-byte hard cap for one Drive download."""
    raw = os.environ.get('GOOGLE_DRIVE_DOWNLOAD_MAX_BYTES', '').strip()
    if not raw:
        return DEFAULT_DOWNLOAD_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DRIVE_DOWNLOAD_MAX_BYTES must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_DRIVE_DOWNLOAD_MAX_BYTES must be >= 1, got {value}')
    return value


def _fetch_media(request: DriveMediaRequest, max_size_bytes: int) -> bytes:
    """Fetch one Drive media request through the shared bounded transport."""
    return cast(
        bytes,
        fetch_drive_media(
            request,
            max_size_bytes=max_size_bytes,
            credentials_factory=get_credentials,
            auth_request_factory=get_auth_request,
            environment_prefix='GOOGLE_DRIVE',
        ),
    )


def _filename_with_extension(
    name: str,
    extension: str,
    *,
    fallback: str,
    valid_extensions: tuple[str, ...] = (),
) -> str:
    """Append an extension unless the source already has an equivalent suffix."""
    normalized = name.strip() or fallback
    accepted = valid_extensions or (extension,)
    return normalized if normalized.lower().endswith(accepted) else f'{normalized}{extension}'


def _resolve_native_export_format(native_mime_type: str, requested_type: str) -> NativeExportFormat:
    """Resolve one native format name or full MIME to a canonical format."""
    selected_type = requested_type or 'application/pdf'
    if selected_type.strip().lower() in {'xls', 'application/vnd.ms-excel'}:
        raise ValueError('invalid_input:xls is unsupported; use xlsx for an OpenXML whole-workbook export')
    for export_format in NATIVE_EXPORT_FORMATS[native_mime_type]:
        if selected_type == export_format.mime_type or selected_type in export_format.names:
            return export_format
    raise ValueError('invalid_input:mime_type is not supported for this native Google file')


class DriveClient:
    """Thin Drive v3 boundary for placement, locks, and bounded downloads.

    Placement helpers (create, copy, move, rename, trash) validate a destination
    folder before writing. Lock helpers (get, lock, unlock) validate only ``file_id``
    and reject folders and shortcuts. Downloads preflight bounded metadata,
    export allowlisted native formats, and stream all other stored files. The
    Drive service is injected in tests and built lazily in production.
    """

    def __init__(
        self,
        drive: Any | None = None,
        media_fetcher: Callable[[DriveMediaRequest, int], bytes] | None = None,
    ) -> None:
        """Accept injected Drive discovery and bounded media boundaries for tests."""
        self._drive = drive
        self._media_fetcher = media_fetcher or _fetch_media

    @property
    def drive(self) -> Any:
        """Return the Drive v3 discovery service, building it only when needed."""
        if self._drive is None:
            self._drive = get_drive_service()
        return self._drive

    def _file_metadata(self, file_id: str, *, require_parents: bool = False) -> dict[str, Any]:
        """Read one file's bounded metadata as a safe, retryable request.

        Normalized mutation replies may legally omit ``parents`` and default to
        an empty list. A move preflight is different: it must know whether the
        source explicitly has no parents before replacing them, so omission is
        rejected there rather than guessed to mean an empty list.
        """
        value = self.drive.files().get(fileId=file_id, fields=FILE_FIELDS, supportsAllDrives=True).execute()
        if require_parents and (not isinstance(value, dict) or 'parents' not in value):
            raise RuntimeError('malformed Google Drive parents response')
        return normalize_file(value)

    def _download_metadata(self, file_id: str) -> dict[str, Any]:
        """Read only metadata needed to select and cap a download."""
        value = self.drive.files().get(fileId=file_id, fields=DOWNLOAD_FILE_FIELDS, supportsAllDrives=True).execute()
        return normalize_download_metadata(value)

    def csvquery_metadata(self, file_id: str) -> dict[str, object]:
        """Return normalized metadata used to validate and refresh one snapshot."""
        validated_id = validate_file_id(file_id)
        value = (
            self.drive.files()
            .get(
                fileId=validated_id,
                fields=CSVQUERY_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        return normalize_csvquery_metadata(value)

    def _list_drive_page(self, *, q: str, page_token: str | None = None) -> dict[str, Any]:
        """Execute one files.list page and project children plus paging metadata."""
        kwargs: dict[str, Any] = {
            'pageSize': LIST_PAGE_SIZE,
            'fields': LIST_FIELDS,
            'supportsAllDrives': True,
            'includeItemsFromAllDrives': True,
            'q': q,
        }
        if page_token:
            kwargs['pageToken'] = page_token
        value = self.drive.files().list(**kwargs).execute()
        return _project_list_page(value)

    def _require_list_folder(self, folder_id: str) -> dict[str, Any]:
        """Require folder_id to identify a Drive folder before listing children."""
        metadata = self._file_metadata(folder_id)
        if metadata['mime_type'] != FOLDER_MIME_TYPE:
            raise ValueError('invalid_input:folder_id must identify a Google Drive folder')
        return metadata

    def list_folder(self, folder_id: str, page_token: str | None = None) -> dict[str, Any]:
        """List one page of direct children under a validated Drive folder."""
        token = validate_page_token(page_token or '')
        folder = validate_file_id(folder_id, label='folder_id')
        self._require_list_folder(folder)
        return self._list_drive_page(q=_parent_list_query(folder), page_token=token or None)

    def search_files(
        self,
        name: str | None = None,
        full_text: str | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """Find files by title substring and/or full-text content on one list page."""
        token = validate_page_token(page_token or '')
        normalized_name = (name or '').strip()
        normalized_full_text = (full_text or '').strip()
        if not normalized_name and not normalized_full_text:
            raise ValueError('invalid_input:provide name and/or full_text')
        q = _build_search_query(normalized_name, normalized_full_text)
        return self._list_drive_page(q=q, page_token=token or None)

    def get_metadata(self, file_id: str) -> dict[str, Any]:
        """Return bounded identity metadata for one file or folder."""
        return self._file_metadata(validate_file_id(file_id))

    def download_file(self, file_id: str, mime_type: str = '') -> dict[str, Any]:
        """Download stored bytes or export one native file under a hard size cap."""
        normalized_id = validate_file_id(file_id)
        if not isinstance(mime_type, str):
            raise ValueError('invalid_input:mime_type must be a string')
        requested_type = mime_type.strip().lower()
        metadata = self._download_metadata(normalized_id)
        stored_type = cast(str, metadata['mime_type']).lower()
        if stored_type == FOLDER_MIME_TYPE:
            raise ValueError('invalid_input:file_id must not identify a folder')
        if stored_type == SHORTCUT_MIME_TYPE:
            raise ValueError('invalid_input:file_id must not identify a Drive shortcut')

        max_size_bytes = download_max_bytes()
        native_formats = NATIVE_EXPORT_FORMATS.get(stored_type)
        kind: Literal['media', 'export']
        if native_formats is not None:
            export_format = _resolve_native_export_format(stored_type, requested_type)
            selected_type = export_format.mime_type
            request = DriveMediaRequest.export(normalized_id, selected_type)
            kind = 'export'
            filename = _filename_with_extension(
                str(metadata['name']),
                export_format.extension,
                fallback='download',
                valid_extensions=export_format.valid_extensions,
            )
        else:
            selected_type = stored_type.lower()
            if requested_type and requested_type != selected_type:
                raise ValueError('invalid_input:mime_type must exactly match the stored file MIME type')
            declared_size = metadata.get('size_bytes')
            if isinstance(declared_size, int) and declared_size > max_size_bytes:
                raise ValueError('download_too_large:Drive download exceeds the configured hard size limit')
            extension = STORED_MIME_EXTENSIONS.get(selected_type, '')
            request = DriveMediaRequest.media(normalized_id)
            kind = 'media'
            filename = _filename_with_extension(
                str(metadata['name']),
                extension,
                fallback='download',
                valid_extensions=STORED_MIME_VALID_EXTENSIONS.get(selected_type, ()),
            )
        content = self._media_fetcher(request, max_size_bytes)
        return {
            'file_id': normalized_id,
            'filename': filename,
            'mime_type': selected_type,
            'content': content,
            'kind': kind,
        }

    def _require_destination_folder(self, destination_folder_id: str) -> dict[str, Any]:
        """Require the destination to exist and be a Drive folder before writing."""
        metadata = self._file_metadata(destination_folder_id)
        if metadata['mime_type'] != FOLDER_MIME_TYPE:
            raise ValueError('invalid_input:destination_folder_id must identify a Google Drive folder')
        return metadata

    def _lock_preflight(self, file_id: str) -> dict[str, Any]:
        """Read lock metadata and reject folders and shortcuts before lock I/O."""
        validated_id = validate_file_id(file_id)
        value = self.drive.files().get(fileId=validated_id, fields=LOCK_FIELDS, supportsAllDrives=True).execute()
        if not isinstance(value, dict):
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        mime_type = value.get('mimeType')
        file_id_raw = value.get('id')
        if not isinstance(file_id_raw, str) or not file_id_raw or not isinstance(mime_type, str) or not mime_type:
            raise RuntimeError(_MALFORMED_FILE_RESPONSE)
        if mime_type == FOLDER_MIME_TYPE:
            raise ValueError('invalid_input:file_id must not identify a folder')
        if mime_type == SHORTCUT_MIME_TYPE:
            raise ValueError('invalid_input:file_id must not identify a Drive shortcut')
        return normalize_lock_status(value)

    def get_file_lock(self, file_id: str) -> dict[str, Any]:
        """Return the bounded lock status for one Drive file."""
        return self._lock_preflight(file_id)

    def lock_file(self, file_id: str, reason: str = '', owner_restricted: bool = False) -> dict[str, Any]:
        """Set a Drive content restriction, skipping the write when already matching."""
        if not isinstance(owner_restricted, bool):
            raise ValueError('invalid_input:owner_restricted must be a boolean')
        normalized_reason = validate_lock_reason(reason)
        status = self._lock_preflight(file_id)
        if status.get('locked') is True and _restriction_matches(
            status, owner_restricted=owner_restricted, reason=normalized_reason
        ):
            return status
        restriction: dict[str, Any] = {'readOnly': True}
        if normalized_reason:
            restriction['reason'] = normalized_reason
        if owner_restricted:
            restriction['ownerRestricted'] = True
        value = (
            self.drive.files()
            .update(
                fileId=validate_file_id(file_id),
                body={'contentRestrictions': [restriction]},
                fields=LOCK_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        return normalize_lock_status(value)

    def unlock_file(self, file_id: str) -> dict[str, Any]:
        """Clear a Drive content restriction, skipping the write when already unlocked."""
        status = self._lock_preflight(file_id)
        if status.get('locked') is not True:
            return status
        value = (
            self.drive.files()
            .update(
                fileId=validate_file_id(file_id),
                body={'contentRestrictions': [{'readOnly': False}]},
                fields=LOCK_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        return normalize_lock_status(value)

    def _require_copyable_source(self, file_id: str) -> dict[str, Any]:
        """Require the copy source to be a native Docs, Sheets, or Slides file."""
        metadata = self._file_metadata(file_id)
        if metadata['mime_type'] not in COPYABLE_MIME_TYPES:
            raise ValueError(
                'invalid_input:file_id must identify a native Google spreadsheet, presentation, or document'
            )
        return metadata

    def create_file(self, name: str, file_type: str, destination_folder_id: str) -> dict[str, Any]:
        """Create one empty native Google file inside a validated folder.

        The create mutation is single-attempt: Drive offers no idempotency key,
        so a retry could leave a duplicate file behind.
        """
        normalized_name = validate_file_name(name)
        mime_type = validate_file_type(file_type)
        destination = validate_file_id(destination_folder_id, label='destination_folder_id')
        self._require_destination_folder(destination)
        value = (
            self.drive.files()
            .create(
                body={'name': normalized_name, 'mimeType': mime_type, 'parents': [destination]},
                fields=FILE_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        return normalize_file(value)

    def upload_file(
        self,
        local_path: Path,
        name: str,
        mime_type: str,
        destination_folder_id: str,
        size: int,
    ) -> dict[str, Any]:
        """Store one prepared file with a single resumable files.create.

        Chunk retries stay inside that session. A failure must not call
        files.create again. size is the byte count already received.
        """
        media = MediaFileUpload(
            str(local_path),
            mimetype=mime_type,
            resumable=True,
            chunksize=8 * 1024 * 1024,
        )
        request = self.drive.files().create(
            body={'name': name, 'mimeType': mime_type, 'parents': [destination_folder_id]},
            fields=FILE_FIELDS,
            supportsAllDrives=True,
            media_body=media,
        )
        started = time.monotonic()
        deadline = started + UPLOAD_TRANSFER_DEADLINE_SEC
        response: dict[str, Any] | None = None
        while response is None:
            if time.monotonic() >= deadline:
                raise TimeoutError('upload_timeout:Drive upload timed out')
            _status, response = request.next_chunk(num_retries=1)
        result = normalize_file(response)
        result['size'] = size
        return result

    def copy_file(self, file_id: str, destination_folder_id: str, name: str = '') -> dict[str, Any]:
        """Copy one native Google document into a validated folder.

        An empty ``name`` means "keep Drive's own copy title"; a blank-but-not-
        empty name is caller input and is rejected. Both the destination and the
        source are preflighted so an unsupported source never reaches files.copy.
        """
        if not isinstance(name, str):
            raise ValueError('invalid_input:name must be a string')
        source_id = validate_file_id(file_id)
        destination = validate_file_id(destination_folder_id, label='destination_folder_id')
        normalized_name = validate_file_name(name) if name != '' else ''
        self._require_destination_folder(destination)
        self._require_copyable_source(source_id)
        body: dict[str, Any] = {'parents': [destination]}
        if normalized_name:
            body['name'] = normalized_name
        value = (
            self.drive.files().copy(fileId=source_id, body=body, fields=FILE_FIELDS, supportsAllDrives=True).execute()
        )
        return normalize_file(value)

    def move_file(self, file_id: str, destination_folder_id: str) -> dict[str, Any]:
        """Replace a file's parents with one validated destination folder.

        Move is deliberately single-parent. Only the parent delta is sent: Drive
        treats an id that is both added and removed in one update as ambiguous,
        so a destination that is already a parent is neither re-added nor
        removed. A file already sitting alone in the destination is returned
        unchanged rather than rewritten.
        """
        source_id = validate_file_id(file_id)
        destination = validate_file_id(destination_folder_id, label='destination_folder_id')
        self._require_destination_folder(destination)
        source = self._file_metadata(source_id, require_parents=True)
        current_parents = source['parents']
        if current_parents == [destination]:
            return source
        request_kwargs: dict[str, Any] = {
            'fileId': source_id,
            'fields': FILE_FIELDS,
            'supportsAllDrives': True,
        }
        if destination not in current_parents:
            request_kwargs['addParents'] = destination
        stale_parents = [parent for parent in current_parents if parent != destination]
        if stale_parents:
            request_kwargs['removeParents'] = ','.join(stale_parents)
        value = self.drive.files().update(**request_kwargs).execute()
        return normalize_file(value)

    def rename_file(self, file_id: str, name: str, destination_folder_id: str) -> dict[str, Any]:
        """Rename one Drive item that already lives in a validated folder.

        The folder check matches trash: a wrong id must not rename an item that
        lives somewhere else. An already-matching trimmed name skips files.update.
        The write is single-attempt and does not change parents. Folders and
        uploaded files are allowed.
        """
        source_id = validate_file_id(file_id)
        normalized_name = validate_file_name(name)
        destination = validate_file_id(destination_folder_id, label='destination_folder_id')
        self._require_destination_folder(destination)
        source = self._file_metadata(source_id, require_parents=True)
        if destination not in source['parents']:
            raise ValueError('invalid_input:file_id must currently live in destination_folder_id')
        if source['name'] == normalized_name:
            return source
        value = (
            self.drive.files()
            .update(
                fileId=source_id,
                body={'name': normalized_name},
                fields=FILE_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        return normalize_file(value)

    def trash_file(self, file_id: str, destination_folder_id: str) -> dict[str, Any]:
        """Move one non-folder file in a named folder to Drive trash.

        Hard delete is not offered: a Shared Drive Contributor can trash its
        own uploads but cannot delete them. The destination check keeps a
        cleanup call from reaching a file that lives somewhere else.
        """
        source_id = validate_file_id(file_id)
        destination = validate_file_id(destination_folder_id, label='destination_folder_id')
        self._require_destination_folder(destination)
        source = self._file_metadata(source_id, require_parents=True)
        if source['mime_type'] == FOLDER_MIME_TYPE:
            raise ValueError('invalid_input:file_id must not identify a folder')
        if destination not in source['parents']:
            raise ValueError('invalid_input:file_id must currently live in destination_folder_id')
        value = (
            self.drive.files()
            .update(
                fileId=source_id,
                body={'trashed': True},
                fields=FILE_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
        result = normalize_file(value)
        result['trashed'] = True
        return result


def get_drive_client() -> DriveClient:
    """Create a Drive client per tool call so authorized transports are not global."""
    return DriveClient()
