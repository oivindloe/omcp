# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Bounded whole-workbook and named-tab exports for Google Sheets."""

import csv
import io
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from drive_media import (  # pylint: disable=import-error
    DriveMediaRequest,
    download_json,
    fetch_drive_media,
)

from .auth import get_auth_request, get_credentials
from .read_plan import qualified_range
from .sheets_client import DEFAULT_MAX_CELLS, SheetsClient

XLSX_MIME_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
ODS_MIME_TYPE = 'application/vnd.oasis.opendocument.spreadsheet'
TSV_MIME_TYPE = 'text/tab-separated-values'
DEFAULT_EXPORT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_EXPORT_ROWS = DEFAULT_MAX_CELLS
_RESULT_ENVELOPE_ALLOWANCE_BYTES = 16 * 1024


@dataclass(frozen=True)
class ExportFormat:
    """Describe one accepted Sheets export representation."""

    mime_type: str
    extension: str
    delimiter: str | None = None


_FORMATS = {
    'pdf': ExportFormat('application/pdf', '.pdf'),
    'xlsx': ExportFormat(XLSX_MIME_TYPE, '.xlsx'),
    'ods': ExportFormat(ODS_MIME_TYPE, '.ods'),
    'csv': ExportFormat('text/csv', '.csv', ','),
    'tsv': ExportFormat(TSV_MIME_TYPE, '.tsv', '\t'),
    'zip': ExportFormat('application/zip', '.zip'),
}
_FORMATS_BY_MIME = {export_format.mime_type: export_format for export_format in _FORMATS.values()}
_LEGACY_EXCEL_TYPES = frozenset({'xls', 'application/vnd.ms-excel'})


def export_max_bytes() -> int:
    """Return the configured raw-byte hard cap for one Sheets export."""
    raw = os.environ.get('GOOGLE_SHEETS_EXPORT_MAX_BYTES', '').strip()
    if not raw:
        return DEFAULT_EXPORT_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_EXPORT_MAX_BYTES must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'GOOGLE_SHEETS_EXPORT_MAX_BYTES must be >= 1, got {value}')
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
    if normalized in _LEGACY_EXCEL_TYPES:
        raise ValueError('invalid_input:xls is unsupported; use xlsx for an OpenXML whole-workbook export')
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
            environment_prefix='GOOGLE_SHEETS',
        ),
    )


def _safe_filename_part(value: str) -> str:
    """Replace path separators while retaining a recognizable sheet title."""
    return value.replace('/', '_').replace('\\', '_') or 'sheet'


class ExportClient:
    """Export workbooks through Drive or bounded named tabs through Sheets."""

    def __init__(
        self,
        sheets_client: SheetsClient,
        *,
        media_fetcher: Callable[[DriveMediaRequest, int], bytes] = _fetch_export_media,
    ) -> None:
        """Retain API boundaries, allowing the fixed-host fetcher to be tested."""
        self.sheets_client = sheets_client
        self._media_fetcher = media_fetcher

    def _named_sheet_bytes(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        export_format: ExportFormat,
        max_size_bytes: int,
    ) -> tuple[bytes, dict[str, Any]]:
        """Resolve, bound, fetch, and encode one named tab as CSV or TSV."""
        sheet_id, title = self.sheets_client.resolve_sheet(spreadsheet_id, sheet)
        response = (
            self.sheets_client.values.get(
                spreadsheetId=spreadsheet_id,
                range=qualified_range(title, None),
                valueRenderOption='FORMATTED_VALUE',
            ).execute()
            or {}
        )
        rows = response.get('values', [])
        if not isinstance(rows, list):
            raise RuntimeError('malformed Google Sheets values response')
        actual_cells = sum(len(row) for row in rows if isinstance(row, list))
        if len(rows) > DEFAULT_MAX_EXPORT_ROWS or actual_cells > DEFAULT_MAX_CELLS:
            raise ValueError('export_too_large:named sheet values exceed the row/cell export limits')

        output = io.StringIO(newline='')
        writer = csv.writer(output, delimiter=cast(str, export_format.delimiter))
        for row in rows:
            if not isinstance(row, list):
                raise RuntimeError('malformed Google Sheets values response')
            writer.writerow(row)
        content = output.getvalue().encode('utf-8')
        if len(content) > max_size_bytes:
            raise ValueError('export_too_large:Sheets export exceeds the configured hard size limit')
        return content, {'sheet_id': sheet_id, 'title': title}

    def export(
        self,
        spreadsheet_id: str,
        mime_type: str = 'application/pdf',
        sheet: str | int = '',
    ) -> str:
        """Export an entire workbook or one named tab under strict format bounds."""
        if not isinstance(spreadsheet_id, str) or not spreadsheet_id.strip():
            raise ValueError('invalid_input:spreadsheet_id must be a non-empty string')
        export_format = _normalize_format(mime_type)
        max_size_bytes = export_max_bytes()
        normalized_id = spreadsheet_id.strip()
        if sheet == '':
            content = self._media_fetcher(
                DriveMediaRequest.export(normalized_id, export_format.mime_type),
                max_size_bytes,
            )
            filename = f'{normalized_id}{export_format.extension}'
            sheet_field: str | dict[str, Any] = ''
        else:
            if export_format.delimiter is None:
                raise ValueError(
                    'invalid_input:named-sheet export supports only csv or tsv; '
                    'copy the tab to its own spreadsheet before exporting this format'
                )
            content, sheet_field = self._named_sheet_bytes(
                normalized_id,
                sheet,
                export_format,
                max_size_bytes,
            )
            filename = f'{normalized_id}-{_safe_filename_part(cast(dict[str, Any], sheet_field)["title"])}'
            filename += export_format.extension
        return download_json(
            file_id=normalized_id,
            filename=filename,
            mime_type=export_format.mime_type,
            content=content,
            kind='export',
            spreadsheet_id=normalized_id,
            sheet=sheet_field,
        )


_export_client: ExportClient | None = None


def get_export_client() -> ExportClient:
    """Return the process-global export client backed by the Sheets client."""
    global _export_client  # pylint: disable=global-statement
    if _export_client is None:
        from .sheets_client import (
            get_client,  # Import late to avoid widening startup work.
        )

        _export_client = ExportClient(get_client())
    return _export_client
