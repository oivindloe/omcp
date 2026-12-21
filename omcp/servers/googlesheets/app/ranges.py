# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Sheet identity and A1 ↔ grid range helpers for Google Sheets MCP."""

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GridRange:
    """0-based exclusive grid range for the Sheets API."""

    sheet_id: int
    start_row: int
    end_row: int
    start_col: int
    end_col: int

    def to_api(self) -> dict[str, int]:
        """Return a Sheets API GridRange body."""
        return {
            'sheetId': self.sheet_id,
            'startRowIndex': self.start_row,
            'endRowIndex': self.end_row,
            'startColumnIndex': self.start_col,
            'endColumnIndex': self.end_col,
        }


@dataclass(frozen=True)
class DimensionRange:
    """0-based exclusive Sheets DimensionRange for ROWS or COLUMNS."""

    sheet_id: int
    dimension: str
    start_index: int
    end_index: int

    def to_api(self) -> dict[str, Any]:
        """Return a Sheets API DimensionRange body."""
        return {
            'sheetId': self.sheet_id,
            'dimension': self.dimension,
            'startIndex': self.start_index,
            'endIndex': self.end_index,
        }


_DIM_ROWS = re.compile(r'^(\d+):(\d+)$')
_DIM_COLS = re.compile(r'^([A-Za-z]+):([A-Za-z]+)$')


def _index_to_column_letters(index: int) -> str:
    """Convert a 0-based column index to A1 letters (0 -> A)."""
    if index < 0:
        raise ValueError(f'invalid_column_index:{index}')
    n = index + 1
    letters: list[str] = []
    while n:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord('A') + rem))
    return ''.join(reversed(letters))


def format_dimension_range_a1(dimension: str, start_index: int, end_index: int) -> str:
    """Format 0-based exclusive indices as an open A1 span for agents."""
    dim = dimension.upper()
    if dim == 'ROWS':
        return f'{start_index + 1}:{end_index}'
    if dim == 'COLUMNS':
        return f'{_index_to_column_letters(start_index)}:{_index_to_column_letters(end_index - 1)}'
    raise ValueError(f'invalid_dimension:{dimension}')


def parse_a1_dimension_range(a1: str, sheet_id: int, dimension: str) -> DimensionRange:
    """Parse an open A1 span into a DimensionRange.

    Assumes: `ROWS` uses `N:M` (1-based inclusive row numbers); `COLUMNS`
    uses `X:Y` (column letters). Rejects cell ranges like `A1:B2`.
    """
    dim = dimension.upper()
    if dim not in {'ROWS', 'COLUMNS'}:
        raise ValueError(f'invalid_dimension:{dimension}')
    _sheet, rest = strip_sheet_from_a1(a1)
    rest = rest.strip()
    if dim == 'ROWS':
        match = _DIM_ROWS.match(rest)
        if not match:
            raise ValueError(f'invalid_dimension_range:{a1}')
        start = int(match.group(1)) - 1
        end = int(match.group(2))
        if start < 0 or end <= start:
            raise ValueError(f'invalid_dimension_range:{a1}')
        return DimensionRange(sheet_id=sheet_id, dimension='ROWS', start_index=start, end_index=end)
    match = _DIM_COLS.match(rest)
    if not match:
        raise ValueError(f'invalid_dimension_range:{a1}')
    start = column_letters_to_index(match.group(1))
    end = column_letters_to_index(match.group(2)) + 1
    if start < 0 or end <= start:
        raise ValueError(f'invalid_dimension_range:{a1}')
    return DimensionRange(sheet_id=sheet_id, dimension='COLUMNS', start_index=start, end_index=end)


_A1_CELL = re.compile(r'^\$?([A-Za-z]+)\$?(\d+)$')
_A1_RANGE = re.compile(r'^(?:(?P<sheet>(?:\'[^\']+\')|(?:[^!]+))!)?' r'(?P<a1>.+)$')


def column_letters_to_index(letters: str) -> int:
    """Convert column letters (A, Z, AA) to a 0-based column index."""
    value = 0
    for ch in letters.upper():
        if not ('A' <= ch <= 'Z'):
            raise ValueError(f'invalid_column:{letters}')
        value = value * 26 + (ord(ch) - ord('A') + 1)
    return value - 1


def _parse_cell(token: str) -> tuple[int, int]:
    """Parse one A1 cell token into (row_index, col_index)."""
    match = _A1_CELL.match(token.strip())
    if not match:
        raise ValueError(f'invalid_a1:{token}')
    col = column_letters_to_index(match.group(1))
    row = int(match.group(2)) - 1
    if row < 0:
        raise ValueError(f'invalid_a1:{token}')
    return row, col


def strip_sheet_from_a1(a1: str) -> tuple[str | None, str]:
    """Split optional Sheet! prefix from an A1 string.

    Assumes: quoted sheet names use single quotes; unquoted names have no `!`.
    """
    match = _A1_RANGE.match(a1.strip())
    if not match:
        raise ValueError(f'invalid_a1:{a1}')
    sheet = match.group('sheet')
    rest = match.group('a1')
    if sheet and sheet.startswith("'") and sheet.endswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    return sheet, rest


def format_grid_range_a1(grid: GridRange) -> str:
    """Format a 0-based exclusive GridRange as closed A1 (e.g. A1:C10)."""
    start = f'{_index_to_column_letters(grid.start_col)}{grid.start_row + 1}'
    end = f'{_index_to_column_letters(grid.end_col - 1)}{grid.end_row}'
    return start if start == end else f'{start}:{end}'


def _clip_grid_range(grid: GridRange, *, row_count: int, column_count: int) -> GridRange:
    """Clip a GridRange to allocated sheet dimensions."""
    return GridRange(
        sheet_id=grid.sheet_id,
        start_row=max(0, min(grid.start_row, row_count)),
        end_row=max(0, min(grid.end_row, row_count)),
        start_col=max(0, min(grid.start_col, column_count)),
        end_col=max(0, min(grid.end_col, column_count)),
    )


def _is_whole_sheet_range(range_notation: str, sheet: str | None, rest: str) -> bool:
    """Return True when notation refers to an entire sheet rather than cells."""
    if sheet is not None and rest == '':
        return True
    if ':' in rest:
        return False
    if '!' not in range_notation:
        cell_match = _A1_CELL.match(rest)
        if cell_match and len(cell_match.group(1)) <= 3:
            return False
        return True
    try:
        _parse_cell(rest)
    except ValueError:
        return True
    return False


def normalize_values_range(range_notation: str, *, row_count: int, column_count: int) -> GridRange:
    """Normalize whole-sheet / open / closed A1 against allocated sheet size.

    Supports: sheet-only (`Sheet1`), open columns (`B:D`), open rows (`2:10`),
    closed cells (`A1` / `B2:D4`). Clips to ``row_count`` x ``column_count``.
    ``sheet_id`` on the returned GridRange may be 0 (caller already resolved sheet).
    """
    sheet, rest = strip_sheet_from_a1(range_notation)
    rest = rest.strip()
    if _is_whole_sheet_range(range_notation, sheet, rest):
        return GridRange(sheet_id=0, start_row=0, end_row=row_count, start_col=0, end_col=column_count)
    col_match = _DIM_COLS.match(rest)
    if col_match:
        start_col = column_letters_to_index(col_match.group(1))
        end_col = column_letters_to_index(col_match.group(2)) + 1
        return _clip_grid_range(
            GridRange(sheet_id=0, start_row=0, end_row=row_count, start_col=start_col, end_col=end_col),
            row_count=row_count,
            column_count=column_count,
        )
    row_match = _DIM_ROWS.match(rest)
    if row_match:
        start_row = int(row_match.group(1)) - 1
        end_row = int(row_match.group(2))
        return _clip_grid_range(
            GridRange(
                sheet_id=0,
                start_row=start_row,
                end_row=end_row,
                start_col=0,
                end_col=column_count,
            ),
            row_count=row_count,
            column_count=column_count,
        )
    return _clip_grid_range(
        parse_a1_grid_range(range_notation, sheet_id=0), row_count=row_count, column_count=column_count
    )


def bound_read_window(
    full: GridRange,
    *,
    max_cells: int,
    start_row: int,
    start_col: int,
) -> tuple[GridRange, bool, tuple[int, int] | None]:
    """Clamp ``full`` to a max_cells window from 1-based start.

    Returns (window, truncated, next_origin_1based_or_None).

    Paging is rows-first within the current column span. If one row's remaining
    columns exceed ``max_cells``, take one row with clamped columns and continue
    horizontally on the same row. When that row's columns are exhausted and more
    rows remain, the next origin resets to ``full.start_col`` (left edge of the
    requested range) on the following row — never resume mid-row on a new row.

    Raises ValueError invalid_max_cells / invalid_start.
    """
    if max_cells < 1:
        raise ValueError(f'invalid_max_cells:{max_cells}')
    if start_row < 1 or start_col < 1:
        raise ValueError(f'invalid_start:row={start_row},col={start_col}')

    origin_row = max(full.start_row, start_row - 1)
    origin_col = max(full.start_col, start_col - 1)
    if origin_row >= full.end_row or origin_col >= full.end_col:
        empty = GridRange(
            sheet_id=full.sheet_id,
            start_row=origin_row,
            end_row=origin_row,
            start_col=origin_col,
            end_col=origin_col,
        )
        return empty, False, None

    rem_rows = full.end_row - origin_row
    rem_cols = full.end_col - origin_col
    if rem_cols == 0:
        empty = GridRange(
            sheet_id=full.sheet_id,
            start_row=origin_row,
            end_row=origin_row,
            start_col=origin_col,
            end_col=origin_col,
        )
        return empty, False, None

    if rem_cols > max_cells:
        # One row, clamped columns; horizontal next, or next row at left edge.
        window = GridRange(
            sheet_id=full.sheet_id,
            start_row=origin_row,
            end_row=origin_row + 1,
            start_col=origin_col,
            end_col=origin_col + max_cells,
        )
        more_cols = origin_col + max_cells < full.end_col
        more_rows = origin_row + 1 < full.end_row
        if more_cols:
            next_origin = (origin_row + 1, origin_col + max_cells + 1)
        elif more_rows:
            next_origin = (origin_row + 2, full.start_col + 1)
        else:
            next_origin = None
        return window, next_origin is not None, next_origin

    # Remaining columns fit in the budget.
    # Mid-row resume (origin past the left edge): finish only this row's
    # remaining columns, then reset to full.start_col on the next page.
    # Otherwise take as many full-width rows as fit (rows-first).
    if origin_col > full.start_col:
        take_rows = 1
    else:
        rows_fit = max_cells // rem_cols
        take_rows = min(rows_fit, rem_rows)
    window = GridRange(
        sheet_id=full.sheet_id,
        start_row=origin_row,
        end_row=origin_row + take_rows,
        start_col=origin_col,
        end_col=origin_col + rem_cols,
    )
    more_rows = origin_row + take_rows < full.end_row
    if not more_rows:
        return window, False, None
    # Always resume the next row at the requested range's left edge.
    next_origin = (window.end_row + 1, full.start_col + 1)
    return window, True, next_origin


def a1_to_api_grid_range(a1: str, sheet_id: int) -> dict[str, int]:
    """Parse agent A1 into a Sheets API GridRange body (optional omitted ends).

    Empty / whitespace → ``{sheetId}`` only (whole sheet). Open column spans
    (``K:CJ``) and open row spans (``2:15``) omit the unbounded axis keys.
    Closed cells use ``parse_a1_grid_range(...).to_api()``. Sheet prefixes are
    stripped; ``sheet_id`` always wins. Raises ``invalid_input:`` on bad A1.
    """
    text = '' if a1 is None else str(a1).strip()
    if text == '':
        return {'sheetId': sheet_id}
    _sheet, rest = strip_sheet_from_a1(text)
    rest = rest.strip()
    try:
        if _DIM_COLS.match(rest):
            dim = parse_a1_dimension_range(rest, sheet_id, 'COLUMNS')
            return {
                'sheetId': sheet_id,
                'startColumnIndex': dim.start_index,
                'endColumnIndex': dim.end_index,
            }
        if _DIM_ROWS.match(rest):
            dim = parse_a1_dimension_range(rest, sheet_id, 'ROWS')
            return {
                'sheetId': sheet_id,
                'startRowIndex': dim.start_index,
                'endRowIndex': dim.end_index,
            }
        return parse_a1_grid_range(text, sheet_id).to_api()
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith('invalid_input:'):
            raise
        raise ValueError(f'invalid_input:range {a1!r}') from exc


def api_grid_range_to_a1(range_body: dict[str, Any]) -> str:
    """Format a Sheets API GridRange dict as sheet-scoped A1.

    Whole-sheet (no row/col indexes) → ``""``. Missing ``endRowIndex`` with
    column indexes → open columns. Missing ``endColumnIndex`` with row indexes
    → open rows. Both ends present → closed A1 via ``format_grid_range_a1``.
    """
    has_row_end = range_body.get('endRowIndex') is not None
    has_col_end = range_body.get('endColumnIndex') is not None
    if not has_row_end and not has_col_end:
        return ''
    if not has_row_end:
        start = int(range_body.get('startColumnIndex') or 0)
        end = int(range_body['endColumnIndex'])
        return format_dimension_range_a1('COLUMNS', start, end)
    if not has_col_end:
        start = int(range_body.get('startRowIndex') or 0)
        end = int(range_body['endRowIndex'])
        return format_dimension_range_a1('ROWS', start, end)
    grid = GridRange(
        sheet_id=int(range_body.get('sheetId') or 0),
        start_row=int(range_body.get('startRowIndex') or 0),
        end_row=int(range_body['endRowIndex']),
        start_col=int(range_body.get('startColumnIndex') or 0),
        end_col=int(range_body['endColumnIndex']),
    )
    return format_grid_range_a1(grid)


def parse_a1_grid_range(a1: str, sheet_id: int) -> GridRange:
    """Parse A1 (optionally with sheet prefix ignored) into a GridRange.

    Supports `A1` and `A1:B2` only (no open-ended `A:A` / `1:1` in v1).
    """
    _sheet, rest = strip_sheet_from_a1(a1)
    if ':' in rest:
        start_tok, end_tok = rest.split(':', 1)
    else:
        start_tok, end_tok = rest, rest
    start_row, start_col = _parse_cell(start_tok)
    end_row, end_col = _parse_cell(end_tok)
    return GridRange(
        sheet_id=sheet_id,
        start_row=min(start_row, end_row),
        end_row=max(start_row, end_row) + 1,
        start_col=min(start_col, end_col),
        end_col=max(start_col, end_col) + 1,
    )


_BARE_COL = re.compile(r'^[A-Za-z]+$')
_BARE_ROW = re.compile(r'^\d+$')


def classify_move_source(a1: str, sheet_id: int) -> tuple[str, DimensionRange | GridRange]:
    """Classify an A1 move source as columns, rows, or cells.

    Open column spans (`B:D`) → columns; open row spans (`5:10`) → rows;
    closed cells (`B2` / `B2:D10`) → cells. Sheet prefixes are stripped.
    """
    _sheet, rest = strip_sheet_from_a1(a1)
    rest = rest.strip()
    if _DIM_COLS.match(rest):
        return 'columns', parse_a1_dimension_range(rest, sheet_id, 'COLUMNS')
    if _DIM_ROWS.match(rest):
        return 'rows', parse_a1_dimension_range(rest, sheet_id, 'ROWS')
    return 'cells', parse_a1_grid_range(a1, sheet_id)


def resolve_move_destination(
    mode: str,
    *,
    destination: str | None,
    destination_index: int | None,
) -> int | tuple[int, int]:
    """Resolve move destination to insert-before index or (row, col) cell coord.

    Exactly one of destination / destination_index is required. Cell mode
    rejects destination_index and requires a single-cell A1. Dimension modes
    accept a non-negative index or A1 anchors (`C`/`C:C`/`C1` for columns;
    `10`/`10:10`/`A10` for rows).
    """
    has_dest = destination is not None and str(destination).strip() != ''
    has_idx = destination_index is not None
    if has_dest == has_idx:
        raise ValueError('invalid_move_destination:need_exactly_one')
    if mode not in {'cells', 'rows', 'columns'}:
        raise ValueError(f'invalid_move_mode:{mode}')
    if has_idx:
        if mode == 'cells':
            raise ValueError('invalid_move_destination:cells_need_a1')
        idx = int(destination_index)
        if idx < 0:
            raise ValueError(f'invalid_move_destination:{destination_index}')
        return idx

    dest = str(destination)
    _sheet, rest = strip_sheet_from_a1(dest)
    rest = rest.strip()

    if mode == 'cells':
        if not _A1_CELL.match(rest):
            raise ValueError(f'invalid_move_destination:{destination}')
        return _parse_cell(rest)

    if mode == 'columns':
        if _BARE_COL.match(rest):
            return column_letters_to_index(rest)
        if _DIM_COLS.match(rest):
            dim = parse_a1_dimension_range(rest, sheet_id=0, dimension='COLUMNS')
            if dim.end_index - dim.start_index != 1:
                raise ValueError(f'invalid_move_destination:{destination}')
            return dim.start_index
        if _A1_CELL.match(rest):
            _row, col = _parse_cell(rest)
            return col
        raise ValueError(f'invalid_move_destination:{destination}')

    # rows
    if _BARE_ROW.match(rest):
        row = int(rest) - 1
        if row < 0:
            raise ValueError(f'invalid_move_destination:{destination}')
        return row
    if _DIM_ROWS.match(rest):
        dim = parse_a1_dimension_range(rest, sheet_id=0, dimension='ROWS')
        if dim.end_index - dim.start_index != 1:
            raise ValueError(f'invalid_move_destination:{destination}')
        return dim.start_index
    if _A1_CELL.match(rest):
        row, _col = _parse_cell(rest)
        return row
    raise ValueError(f'invalid_move_destination:{destination}')


def resolve_sheet_id(sheets: list[dict[str, Any]], sheet: str | int) -> int:
    """Resolve a sheet title or numeric id against list_sheets-style dicts.

    Raises ValueError with message containing `sheet_not_found` when missing.
    """
    if isinstance(sheet, int) or (isinstance(sheet, str) and sheet.isdigit()):
        wanted = int(sheet)
        for item in sheets:
            if int(item['sheet_id']) == wanted:
                return wanted
        raise ValueError(f'sheet_not_found:{sheet}')
    title = str(sheet)
    for item in sheets:
        if item['title'] == title:
            return int(item['sheet_id'])
    raise ValueError(f'sheet_not_found:{sheet}')


def sheet_title_for_id(sheets: list[dict[str, Any]], sheet_id: int) -> str:
    """Return the title for a sheet_id or raise sheet_not_found."""
    for item in sheets:
        if int(item['sheet_id']) == sheet_id:
            return str(item['title'])
    raise ValueError(f'sheet_not_found:{sheet_id}')
