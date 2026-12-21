# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Bounded whole-deck exports for Google Slides."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from drive_media import (  # pylint: disable=import-error
    DriveMediaRequest,
    download_json,
    fetch_drive_media,
)

from .auth import get_auth_request, get_credentials, get_drive_service

PPTX_MIME_TYPE = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
ODP_MIME_TYPE = 'application/vnd.oasis.opendocument.presentation'
DEFAULT_EXPORT_MAX_BYTES = 50 * 1024 * 1024
_RESULT_ENVELOPE_ALLOWANCE_BYTES = 16 * 1024


@dataclass(frozen=True)
class ExportFormat:
    """Describe one accepted Slides export representation."""

    mime_type: str
    extension: str


_FORMATS = {
    'pdf': ExportFormat('application/pdf', '.pdf'),
    'pptx': ExportFormat(PPTX_MIME_TYPE, '.pptx'),
    'odp': ExportFormat(ODP_MIME_TYPE, '.odp'),
    'txt': ExportFormat('text/plain', '.txt'),
}
_FORMATS_BY_MIME = {export_format.mime_type: export_format for export_format in _FORMATS.values()}


def export_max_bytes() -> int:
    """Return the configured raw-byte hard cap for one Slides export."""
    raw = os.environ.get('GOOGLE_SLIDES_EXPORT_MAX_BYTES', '').strip()
    if not raw:
        return DEFAULT_EXPORT_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SLIDES_EXPORT_MAX_BYTES must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_SLIDES_EXPORT_MAX_BYTES must be >= 1, got {value}')
    return value


def export_result_max_bytes() -> int:
    """Return retention needed for a capped export's base64 JSON envelope."""
    raw_cap = export_max_bytes()
    base64_bytes = 4 * ((raw_cap + 2) // 3)
    return base64_bytes + _RESULT_ENVELOPE_ALLOWANCE_BYTES


def _normalize_format(requested: str) -> ExportFormat:
    """Resolve a short name or exact canonical MIME to an export format."""
    if not isinstance(requested, str):
        raise ValueError('invalid_input:mime_type must be a string')
    normalized = requested.strip().lower() or 'pdf'
    export_format = _FORMATS.get(normalized) or _FORMATS_BY_MIME.get(normalized)
    if export_format is None:
        choices = ', '.join(_FORMATS)
        raise ValueError(f'invalid_input:mime_type must be one of {choices} or its canonical MIME type')
    return export_format


def _fetch_export_media(request: DriveMediaRequest, max_size_bytes: int) -> bytes:
    """Fetch Drive export bytes through the shared fixed-host transport."""
    return cast(
        bytes,
        fetch_drive_media(
            request,
            max_size_bytes=max_size_bytes,
            credentials_factory=get_credentials,
            auth_request_factory=get_auth_request,
            environment_prefix='GOOGLE_SLIDES',
        ),
    )


def _filename_with_extension(name: str, extension: str) -> str:
    """Append the export suffix unless the Drive title already has it."""
    normalized = name.strip() or 'presentation'
    return normalized if normalized.lower().endswith(extension) else f'{normalized}{extension}'


class ExportClient:
    """Export a whole presentation through Drive files.export."""

    def __init__(
        self,
        drive: Any | None = None,
        *,
        media_fetcher: Callable[[DriveMediaRequest, int], bytes] = _fetch_export_media,
    ) -> None:
        """Retain Drive discovery and the shared media fetcher for tests."""
        self._drive = drive
        self._media_fetcher = media_fetcher

    @property
    def drive(self) -> Any:
        """Return the Drive service, building it only when a tool needs metadata."""
        if self._drive is None:
            self._drive = get_drive_service()
        return self._drive

    def _source_name(self, presentation_id: str) -> str:
        """Read the Drive file name used to label the exported bytes."""
        value = self.drive.files().get(fileId=presentation_id, fields='id,name', supportsAllDrives=True).execute() or {}
        if not isinstance(value, dict):
            raise RuntimeError('malformed Google Drive file response')
        name = value.get('name')
        return name.strip() if isinstance(name, str) and name.strip() else 'presentation'

    def export(self, presentation_id: str, mime_type: str = 'application/pdf') -> str:
        """Export one presentation as bounded base64 JSON."""
        if not isinstance(presentation_id, str) or not presentation_id.strip():
            raise ValueError('invalid_input:presentation_id must be a non-empty string')
        export_format = _normalize_format(mime_type)
        normalized_id = presentation_id.strip()
        max_size_bytes = export_max_bytes()
        filename = _filename_with_extension(self._source_name(normalized_id), export_format.extension)
        content = self._media_fetcher(
            DriveMediaRequest.export(normalized_id, export_format.mime_type),
            max_size_bytes,
        )
        return cast(
            str,
            download_json(
                file_id=normalized_id,
                filename=filename,
                mime_type=export_format.mime_type,
                content=content,
                kind='export',
                presentation_id=normalized_id,
            ),
        )


_export_client: ExportClient | None = None


def get_export_client() -> ExportClient:
    """Return the process-global export client."""
    global _export_client  # pylint: disable=global-statement
    if _export_client is None:
        _export_client = ExportClient()
    return _export_client
