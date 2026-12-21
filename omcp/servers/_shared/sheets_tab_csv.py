# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Resolve one Google Sheets tab and encode its formatted rows as bounded CSV."""

import csv
import io
from dataclasses import dataclass
from typing import Any

_SHEETS_FIELDS = 'sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))'
# Keep each values response near Google's recommended low-single-digit MiB
# payload while avoiding dozens of serial round trips for ordinary large tabs.
# At roughly 20 bytes of JSON per populated cell, 100k cells is about 2 MiB.
PAGE_CELL_BOUND = 100_000
# Sparse allocated grids stop once a run of empty rows spans this many rows. The
# stop condition counts rows, not pages: a very wide tab pages only one row at a
# time, so a page-based streak would mistake two blank rows inside real data for
# the end of the tab.
MIN_EMPTY_STREAK_ROWS = 100
# Hard backstop on values.get calls. Sized so the caller's byte cap (50 MiB for
# Drive-backed reads) binds first at realistic page sizes: 500 pages of
# PAGE_CELL_BOUND cells is ~5M cells, which only fits 50 MiB of CSV when cells
# average about ten bytes. A dense tab therefore fails on bytes with a useful
# size message rather than on an arbitrary request count.
MAX_VALUES_GET_CALLS = 500


@dataclass(frozen=True)
class SheetIdentity:
    """Canonical identity of one tab, resolved without reading any cells."""

    sheet_id: int
    title: str


@dataclass(frozen=True)
class SheetCsv:
    """Canonical tab identity and bounded UTF-8 CSV bytes."""

    sheet_id: int
    title: str
    data: bytes


@dataclass(frozen=True)
class _SheetProperties:
    """Canonical identity and allocated grid dimensions for one tab."""

    sheet_id: int
    title: str
    row_count: int
    column_count: int


class _BoundedUtf8Sink:
    """Collect UTF-8 writes while enforcing a hard byte cap."""

    def __init__(self, max_bytes: int) -> None:
        """Initialize an empty bounded byte sink."""
        self._max_bytes = max_bytes
        self._buffer = io.BytesIO()

    def write(self, value: str) -> int:
        """Encode one csv.writer emission and reject overflow immediately."""
        encoded = value.encode('utf-8')
        if self._buffer.tell() + len(encoded) > self._max_bytes:
            raise ValueError('download_too_large:Sheet CSV exceeds the configured hard size limit')
        self._buffer.write(encoded)
        return len(value)

    def getvalue(self) -> bytes:
        """Return the bytes collected within the cap."""
        return self._buffer.getvalue()


def _selector(sheet: str | int) -> tuple[int | None, str | None]:
    """Normalize a selector into either a nonnegative id or trimmed exact title."""
    if isinstance(sheet, bool):
        raise ValueError('invalid_input:sheet must be an exact title or numeric sheet_id')
    if isinstance(sheet, int):
        if sheet < 0:
            raise ValueError('invalid_input:sheet must be an exact title or numeric sheet_id')
        return sheet, None
    if not isinstance(sheet, str) or not sheet.strip():
        raise ValueError('invalid_input:sheet must be an exact title or numeric sheet_id')
    stripped = sheet.strip()
    if stripped.isdecimal():
        sheet_id = int(stripped)
        if sheet_id < 0:
            raise ValueError('invalid_input:sheet must be an exact title or numeric sheet_id')
        return sheet_id, None
    return None, stripped


def _sheet_properties(value: Any) -> list[_SheetProperties]:
    """Normalize spreadsheet metadata into identity and allocated grid bounds."""
    if not isinstance(value, dict) or not isinstance(value.get('sheets'), list):
        raise RuntimeError('malformed Google Sheets metadata response')
    result: list[_SheetProperties] = []
    for item in value['sheets']:
        properties = item.get('properties') if isinstance(item, dict) else None
        if not isinstance(properties, dict):
            raise RuntimeError('malformed Google Sheets metadata response')
        sheet_id = properties.get('sheetId')
        title = properties.get('title')
        grid = properties.get('gridProperties')
        if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0:
            raise RuntimeError('malformed Google Sheets metadata response')
        if not isinstance(title, str) or not title:
            raise RuntimeError('malformed Google Sheets metadata response')
        if not isinstance(grid, dict):
            raise RuntimeError('malformed Google Sheets metadata response')
        row_count = grid.get('rowCount')
        column_count = grid.get('columnCount')
        if (
            isinstance(row_count, bool)
            or not isinstance(row_count, int)
            or row_count < 1
            or isinstance(column_count, bool)
            or not isinstance(column_count, int)
            or column_count < 1
        ):
            raise RuntimeError('malformed Google Sheets metadata response')
        result.append(
            _SheetProperties(
                sheet_id=sheet_id,
                title=title,
                row_count=row_count,
                column_count=column_count,
            )
        )
    return result


def _resolve_sheet(
    properties: list[_SheetProperties],
    selector: tuple[int | None, str | None],
) -> _SheetProperties:
    """Resolve one normalized exact title or numeric id against metadata."""
    wanted_id, wanted_title = selector
    for item in properties:
        if wanted_id is not None and item.sheet_id == wanted_id:
            return item
        if wanted_title is not None and item.title == wanted_title:
            return item
    raise ValueError('invalid_input:sheet does not identify a spreadsheet tab')


def _rows(value: Any) -> list[list[Any]]:
    """Validate the row-major values response without padding ragged rows."""
    if not isinstance(value, dict):
        raise RuntimeError('malformed Google Sheets values response')
    raw_rows = value.get('values', [])
    if not isinstance(raw_rows, list):
        raise RuntimeError('malformed Google Sheets values response')
    for row in raw_rows:
        if not isinstance(row, list):
            raise RuntimeError('malformed Google Sheets values response')
        if any(isinstance(cell, (dict, list, tuple)) for cell in row):
            raise RuntimeError('malformed Google Sheets values response')
    return raw_rows


def _column_name(column: int) -> str:
    """Convert a one-based column number to canonical A1 letters."""
    result = ''
    remaining = column
    while remaining:
        remaining, remainder = divmod(remaining - 1, 26)
        result = chr(ord('A') + remainder) + result
    return result


def _quoted_page_range(title: str, start_row: int, end_row: int, start_column: int, end_column: int) -> str:
    """Return a canonical quoted A1 range for one bounded grid page."""
    safe_title = title.replace("'", "''")
    return f"'{safe_title}'!" f'{_column_name(start_column)}{start_row}:{_column_name(end_column)}{end_row}'


def _page_rows(
    sheets: Any,
    spreadsheet_id: str,
    properties: _SheetProperties,
    start_row: int,
    end_row: int,
    rpc_count: int,
) -> tuple[list[list[Any]], int]:
    """Fetch one row page's column tiles without exceeding the RPC hard cap."""
    page_row_count = end_row - start_row + 1
    merged: list[list[Any]] = [[] for _unused in range(page_row_count)]
    columns_per_page = min(properties.column_count, PAGE_CELL_BOUND)
    for start_column in range(1, properties.column_count + 1, columns_per_page):
        if rpc_count >= MAX_VALUES_GET_CALLS:
            raise ValueError('download_too_large:Sheet CSV requires too many Google API requests')
        rpc_count += 1
        end_column = min(start_column + columns_per_page - 1, properties.column_count)
        value = (
            sheets.spreadsheets()
            .values()
            .get(
                spreadsheetId=spreadsheet_id,
                range=_quoted_page_range(
                    properties.title,
                    start_row,
                    end_row,
                    start_column,
                    end_column,
                ),
                valueRenderOption='FORMATTED_VALUE',
                dateTimeRenderOption='FORMATTED_STRING',
                majorDimension='ROWS',
            )
            .execute()
        )
        tile_rows = _rows(value)
        if len(tile_rows) > page_row_count:
            raise RuntimeError('malformed Google Sheets values response')
        for index, cells in enumerate(tile_rows):
            if not cells:
                continue
            row = merged[index]
            offset = start_column - 1
            if len(row) < offset:
                row.extend([''] * (offset - len(row)))
            row.extend(cells)
    return merged, rpc_count


def _lookup_properties(sheets: Any, spreadsheet_id: str, sheet: str | int) -> _SheetProperties:
    """Read spreadsheet metadata and resolve one selector to its tab properties.

    This is the only Google call needed to learn a tab's canonical id and title;
    it never touches cell values.
    """
    selector = _selector(sheet)
    metadata = sheets.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=_SHEETS_FIELDS).execute()
    return _resolve_sheet(_sheet_properties(metadata), selector)


def resolve_sheet_identity(sheets: Any, spreadsheet_id: str, sheet: str | int) -> SheetIdentity:
    """Return one tab's canonical id and title without reading its cells.

    Callers that key a cache on the numeric tab id use this instead of
    :func:`fetch_sheet_csv`, so identifying a tab never costs a values read.
    """
    properties = _lookup_properties(sheets, spreadsheet_id, sheet)
    return SheetIdentity(sheet_id=properties.sheet_id, title=properties.title)


def fetch_sheet_csv(
    sheets: Any,
    spreadsheet_id: str,
    sheet: str | int,
    *,
    max_bytes: int,
) -> SheetCsv:
    """Resolve one tab and encode formatted values as bounded UTF-8 CSV."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError('invalid_input:max_bytes must be a positive integer')
    properties = _lookup_properties(sheets, spreadsheet_id, sheet)
    sink = _BoundedUtf8Sink(max_bytes)
    writer = csv.writer(sink, lineterminator='\r\n')
    rows_per_page = max(1, PAGE_CELL_BOUND // min(properties.column_count, PAGE_CELL_BOUND))
    pending_empty_rows = 0
    empty_streak_rows = 0
    rpc_count = 0
    for start_row in range(1, properties.row_count + 1, rows_per_page):
        end_row = min(start_row + rows_per_page - 1, properties.row_count)
        page_rows, rpc_count = _page_rows(
            sheets,
            spreadsheet_id,
            properties,
            start_row,
            end_row,
            rpc_count,
        )
        page_is_empty = not any(row and any(cell not in ('', None) for cell in row) for row in page_rows)
        if page_is_empty:
            empty_streak_rows += len(page_rows)
            pending_empty_rows += len(page_rows)
            # Only a long unused region ends the scan; shorter gaps stay pending
            # so blank separator rows inside real data are preserved.
            if empty_streak_rows >= MIN_EMPTY_STREAK_ROWS:
                break
            continue
        empty_streak_rows = 0
        for row in page_rows:
            if not row or not any(cell not in ('', None) for cell in row):
                pending_empty_rows += 1
                continue
            for _unused in range(pending_empty_rows):
                writer.writerow([])
            pending_empty_rows = 0
            writer.writerow(row)
    return SheetCsv(
        sheet_id=properties.sheet_id,
        title=properties.title,
        data=sink.getvalue(),
    )
