# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Focused, dependency-injectable Google Drive helpers for Docs tools."""

import os
from collections.abc import Callable
from typing import Any, cast

from drive_media import (  # pylint: disable=import-error
    DriveMediaRequest,
    fetch_drive_media,
)
from pydantic import ValidationError

from .auth import (
    SAFE_THUMBNAIL_MEDIA_TYPES,
    fetch_signed_thumbnail,
    get_auth_request,
    get_credentials,
    get_drive_service,
    validate_thumbnail_url,
)
from .schema_types import (
    THUMBNAIL_MAX_BYTES,
    DocumentId,
    ExportMimeType,
    PermissionDetail,
    PermissionsSummary,
    PermissionSummaryItem,
)

DEFAULT_EXPORT_MAX_BYTES = 50 * 1024 * 1024
DRIVE_PERMISSION_PAGE_SIZE = 100
MAX_PERMISSION_RESULTS = 1000
MAX_PERMISSION_PAGES = 100
MAX_PERMISSION_DETAILS = 100
SUPPORTED_EXPORT_MIME_TYPES: dict[str, str] = {
    'application/pdf': '.pdf',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
    'application/vnd.oasis.opendocument.text': '.odt',
    'application/rtf': '.rtf',
    'text/plain': '.txt',
    'application/zip': '.zip',
    'application/epub+zip': '.epub',
}


def _fetch_export(request: DriveMediaRequest, max_size_bytes: int) -> bytes:
    """Fetch one Docs export through the canonical shared media boundary."""
    return cast(
        bytes,
        fetch_drive_media(
            request,
            max_size_bytes=max_size_bytes,
            credentials_factory=get_credentials,
            auth_request_factory=get_auth_request,
        ),
    )


def validate_document_id(document_id: str) -> DocumentId:
    """Return a bounded whitespace-free Google file id or reject caller input."""
    if (
        not isinstance(document_id, str)
        or not document_id
        or len(document_id) > 1024
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in document_id)
    ):
        raise ValueError('invalid_input:document id must be a non-empty whitespace-free value')
    return document_id


def _export_max_bytes() -> int:
    """Return the configured hard cap for one raw Drive export."""
    raw = os.environ.get('GOOGLE_DOCS_EXPORT_MAX_BYTES', '').strip()
    if not raw:
        return DEFAULT_EXPORT_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DOCS_EXPORT_MAX_BYTES must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_DOCS_EXPORT_MAX_BYTES must be >= 1, got {value}')
    return value


def validate_export_mime_type(mime_type: str) -> ExportMimeType:
    """Return an allowlisted Drive export MIME type or reject caller input."""
    normalized = mime_type.strip().lower()
    if normalized not in SUPPORTED_EXPORT_MIME_TYPES:
        raise ValueError('invalid_input:unsupported export mime_type')
    return cast(ExportMimeType, normalized)


def export_filename(source_name: str, mime_type: str) -> str:
    """Append the allowlisted export extension unless the source already has it."""
    extension = SUPPORTED_EXPORT_MIME_TYPES[validate_export_mime_type(mime_type)]
    name = source_name.strip() or 'document'
    return name if name.lower().endswith(extension) else f'{name}{extension}'


def _safe_permission_details(raw: Any) -> list[PermissionDetail]:
    """Keep only non-empty documented permission detail fragments."""
    if not isinstance(raw, list):
        return []
    details: list[PermissionDetail] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            detail = PermissionDetail.model_validate(item)
        except ValidationError:
            continue
        if detail.model_dump(exclude_none=True):
            details.append(detail)
        if len(details) >= MAX_PERMISSION_DETAILS:
            break
    return details


def _permission_item(raw: Any) -> PermissionSummaryItem:
    """Map one permission while tolerating sparse optional inheritance details."""
    if not isinstance(raw, dict):
        raise RuntimeError('malformed Google Drive permissions response')
    value = dict(raw)
    value['permissionDetails'] = _safe_permission_details(raw.get('permissionDetails'))
    try:
        return PermissionSummaryItem.model_validate(value)
    except ValidationError as exc:
        raise RuntimeError('malformed Google Drive permissions response') from exc


class DriveClient:
    """Expose bounded Drive reads supporting Docs inspection and export tools."""

    def __init__(
        self,
        drive: Any | None = None,
        thumbnail_fetcher: Callable[[str, int], tuple[bytes, str]] | None = None,
        export_fetcher: Callable[[DriveMediaRequest, int], bytes] | None = None,
    ) -> None:
        """Accept injected Drive and streaming boundaries for tests."""
        self._drive = drive
        self._thumbnail_fetcher = thumbnail_fetcher or fetch_signed_thumbnail
        self._export_fetcher = export_fetcher or _fetch_export

    @property
    def drive(self) -> Any:
        """Return the Drive v3 discovery service, building it only when needed."""
        if self._drive is None:
            self._drive = get_drive_service()
        return self._drive

    def get_file_metadata(self, document_id: str) -> dict[str, Any]:
        """Fetch bounded Drive source metadata used by exports and thumbnails."""
        value = (
            self.drive.files()
            .get(
                fileId=document_id,
                fields='thumbnailLink,name,mimeType',
                supportsAllDrives=True,
            )
            .execute()
        )
        if not isinstance(value, dict):
            raise RuntimeError('malformed Google Drive metadata response')
        return cast(dict[str, Any], value)

    def list_permissions(self, document_id: str) -> dict[str, Any]:
        """Return a bounded documented permission summary under hard page limits.

        Safe GET pages use the shared read retry policy. Shared-drive inheritance
        is included only through Drive's documented ``permissionDetails`` fields.
        """
        normalized_id = validate_document_id(document_id)
        permissions: list[PermissionSummaryItem] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        truncated = False
        fields = (
            'nextPageToken,permissions('
            'id,type,role,displayName,emailAddress,domain,expirationTime,deleted,'
            'allowFileDiscovery,permissionDetails(inherited,inheritedFrom,permissionType,role))'
        )
        for page_index in range(MAX_PERMISSION_PAGES):
            remaining = MAX_PERMISSION_RESULTS - len(permissions)
            kwargs: dict[str, Any] = {
                'fileId': normalized_id,
                'fields': fields,
                'pageSize': min(DRIVE_PERMISSION_PAGE_SIZE, remaining),
                'supportsAllDrives': True,
            }
            if page_token is not None:
                kwargs['pageToken'] = page_token
            value = self.drive.permissions().list(**kwargs).execute()
            if not isinstance(value, dict):
                raise RuntimeError('malformed Google Drive permissions response')
            raw_permissions = value.get('permissions', [])
            if not isinstance(raw_permissions, list):
                raise RuntimeError('malformed Google Drive permissions response')
            for raw_permission in raw_permissions[:remaining]:
                permissions.append(_permission_item(raw_permission))
            raw_next_token = value.get('nextPageToken')
            if raw_next_token is not None and not isinstance(raw_next_token, str):
                raise RuntimeError('malformed Google Drive permissions response')
            if len(raw_permissions) > remaining:
                truncated = True
                break
            if not raw_next_token:
                break
            if len(permissions) >= MAX_PERMISSION_RESULTS:
                truncated = True
                break
            if raw_next_token in seen_tokens:
                truncated = True
                break
            seen_tokens.add(raw_next_token)
            if page_index + 1 >= MAX_PERMISSION_PAGES:
                truncated = True
                break
            page_token = raw_next_token
        return PermissionsSummary(
            document_id=normalized_id,
            permissions=permissions,
            count=len(permissions),
            truncated=truncated,
        ).model_dump(exclude_none=True)

    def export(self, document_id: str, mime_type: str) -> bytes:
        """Stream one allowlisted document export through the shared boundary."""
        normalized_mime_type = validate_export_mime_type(mime_type)
        request = DriveMediaRequest.export(document_id, normalized_mime_type)
        return self._export_fetcher(request, _export_max_bytes())

    def get_thumbnail(
        self,
        document_id: str,
        *,
        max_size_bytes: int = THUMBNAIL_MAX_BYTES,
    ) -> dict[str, Any]:
        """Fetch a Drive-provided thumbnail through the protected HTTP boundary.

        The signed URL is validated before dependency injection and is never
        included in the returned metadata or any raised message.
        """
        metadata = self.get_file_metadata(document_id)
        thumbnail_link = metadata.get('thumbnailLink')
        if not isinstance(thumbnail_link, str) or not thumbnail_link:
            raise ValueError('thumbnail_unavailable:Drive has no thumbnail for this document')
        validate_thumbnail_url(thumbnail_link)
        content, media_type = self._thumbnail_fetcher(thumbnail_link, max_size_bytes)
        if len(content) > max_size_bytes:
            raise ValueError('thumbnail_unavailable:Drive thumbnail exceeds the allowed size')
        if media_type not in SAFE_THUMBNAIL_MEDIA_TYPES:
            raise ValueError('thumbnail_unavailable:Drive thumbnail media type is not accepted')
        return {
            'content': content,
            'media_type': media_type,
            'source_name': str(metadata.get('name') or ''),
            'source_mime_type': str(metadata.get('mimeType') or ''),
        }


def get_drive_client() -> DriveClient:
    """Create a Drive client per tool call so authorized transports are not global."""
    return DriveClient()
