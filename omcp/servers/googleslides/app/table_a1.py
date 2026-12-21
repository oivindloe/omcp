# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Parse and format table A1 ranges (no sheet name) for Google Slides tables."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_CELL = re.compile(r'^([A-Za-z]+)(\d+)$')
_COLS = re.compile(r'^([A-Za-z]+)$')
_ROWS = re.compile(r'^(\d+)$')


@dataclass(frozen=True)
class TableSpan:
    """Exclusive 0-based table span; None means the dimension is open."""

    start_row: int | None
    end_row: int | None
    start_col: int | None
    end_col: int | None


def _invalid(a1: str) -> ValueError:
    """Build the standard invalid_input ValueError for a bad table A1."""
    return ValueError(f'invalid_input:range {a1!r}')


def _letters_to_col(letters: str) -> int:
    """Convert column letters to a 0-based index (A=0, Z=25, AA=26)."""
    value = 0
    for ch in letters.upper():
        if not 'A' <= ch <= 'Z':
            raise ValueError(f'invalid_input:column {letters!r}')
        value = value * 26 + (ord(ch) - ord('A') + 1)
    return value - 1


def _col_to_letters(index: int) -> str:
    """Convert a 0-based column index to A1 letters (0 → A)."""
    if index < 0:
        raise ValueError(f'invalid_input:column_index {index}')
    n = index + 1
    letters: list[str] = []
    while n:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord('A') + rem))
    return ''.join(reversed(letters))


def _parse_token(token: str) -> tuple[str, int, int]:
    """Parse one token as ``('cell', row, col)``, ``('row', start, end)``, or ``('col', start, end)``."""
    cell = _CELL.match(token)
    if cell:
        col = _letters_to_col(cell.group(1))
        row = int(cell.group(2)) - 1
        if row < 0:
            raise _invalid(token)
        return 'cell', row, col
    if _COLS.match(token):
        col = _letters_to_col(token)
        return 'col', col, col + 1
    if _ROWS.match(token):
        row = int(token) - 1
        if row < 0:
            raise _invalid(token)
        return 'row', row, row + 1
    raise _invalid(token)


def parse_table_a1(a1: str) -> TableSpan:
    """Parse table A1 (no sheet name) into an exclusive 0-based TableSpan.

    Accepts cells (``A1``, ``A1:B2``), rows (``2``, ``1:1``, ``2:4``), and
    columns (``B``, ``C:C``, ``B:D``). Open dimensions use ``None``.
    Rejects sheet-qualified ranges, ``$``, empty strings, and inverted spans.
    """
    raw = a1.strip() if isinstance(a1, str) else ''
    if not raw or '!' in raw or '$' in raw:
        raise _invalid(a1)
    parts = raw.split(':')
    if len(parts) > 2:
        raise _invalid(a1)
    try:
        kinds_starts = [_parse_token(part) for part in parts]
    except ValueError as exc:
        if str(exc).startswith('invalid_input:'):
            raise
        raise _invalid(a1) from exc

    if len(kinds_starts) == 1:
        kind, start, extra = kinds_starts[0]
        if kind == 'cell':
            return TableSpan(start_row=start, end_row=start + 1, start_col=extra, end_col=extra + 1)
        if kind == 'row':
            return TableSpan(start_row=start, end_row=extra, start_col=None, end_col=None)
        return TableSpan(start_row=None, end_row=None, start_col=start, end_col=extra)

    (k1, a, b), (k2, c, d) = kinds_starts[0], kinds_starts[1]
    if k1 == 'cell' and k2 == 'cell':
        start_row, start_col = a, b
        end_row, end_col = c, d
        if start_row > end_row or start_col > end_col:
            raise _invalid(a1)
        return TableSpan(start_row=start_row, end_row=end_row + 1, start_col=start_col, end_col=end_col + 1)
    if k1 == 'row' and k2 == 'row':
        if a > c:
            raise _invalid(a1)
        return TableSpan(start_row=a, end_row=d, start_col=None, end_col=None)
    if k1 == 'col' and k2 == 'col':
        if a > c:
            raise _invalid(a1)
        return TableSpan(start_row=None, end_row=None, start_col=a, end_col=d)
    raise _invalid(a1)


def format_table_a1(span: TableSpan) -> str:
    """Format a TableSpan as closed A1 for merge lists (``A1``, ``B2:E5``, ``1:1``, ``C:E``)."""
    row_open = span.start_row is None or span.end_row is None
    col_open = span.start_col is None or span.end_col is None
    if row_open and col_open:
        raise ValueError('invalid_input:span has no bounds')
    if row_open:
        if span.start_col is None or span.end_col is None:
            raise ValueError('invalid_input:span has no bounds')
        start = _col_to_letters(span.start_col)
        end = _col_to_letters(span.end_col - 1)
        return f'{start}:{end}'
    if col_open:
        if span.start_row is None or span.end_row is None:
            raise ValueError('invalid_input:span has no bounds')
        return f'{span.start_row + 1}:{span.end_row}'
    if span.start_row is None or span.end_row is None or span.start_col is None or span.end_col is None:
        raise ValueError('invalid_input:span has no bounds')
    start = f'{_col_to_letters(span.start_col)}{span.start_row + 1}'
    end = f'{_col_to_letters(span.end_col - 1)}{span.end_row}'
    return start if start == end else f'{start}:{end}'


def clip_span(span: TableSpan, rows: int, cols: int) -> TableSpan:
    """Fill open dimensions with 0 / ``rows`` / ``cols``; reject empty or out-of-bounds spans."""
    start_row = 0 if span.start_row is None else span.start_row
    end_row = rows if span.end_row is None else span.end_row
    start_col = 0 if span.start_col is None else span.start_col
    end_col = cols if span.end_col is None else span.end_col
    if start_row >= end_row or start_col >= end_col:
        raise ValueError('invalid_input:empty_span')
    if start_row < 0 or start_col < 0 or end_row > rows or end_col > cols:
        raise ValueError('invalid_input:span_out_of_bounds')
    return TableSpan(start_row=start_row, end_row=end_row, start_col=start_col, end_col=end_col)


def offset_values(
    span: TableSpan,
    values: Sequence[Sequence[Any]],
    rows: int,
    cols: int,
) -> list[tuple[int, int, Any]]:
    """Map a 2D values grid onto absolute cells from the span origin.

    Origin is ``start_row``/``start_col`` after clipping. A 1×1 span is a
    Sheets-style origin (values may extend to the table edge). Larger closed
    spans still reject values past the span end. Values past the table raise
    ``invalid_input``.
    """
    clipped = clip_span(span, rows, cols)
    if clipped.start_row is None or clipped.start_col is None or clipped.end_row is None or clipped.end_col is None:
        raise ValueError('invalid_input:span has no bounds')
    origin_row = clipped.start_row
    origin_col = clipped.start_col
    # A single cell (A1, B2) is a write origin like Sheets write_cells, not a 1×1 clip.
    single_cell = (clipped.end_row == origin_row + 1) and (clipped.end_col == origin_col + 1)
    limit_row = rows if single_cell else clipped.end_row
    limit_col = cols if single_cell else clipped.end_col
    out: list[tuple[int, int, Any]] = []
    for row_offset, row_vals in enumerate(values):
        abs_row = origin_row + row_offset
        if abs_row >= limit_row or abs_row >= rows:
            raise ValueError('invalid_input:values_out_of_bounds')
        for col_offset, cell in enumerate(row_vals):
            abs_col = origin_col + col_offset
            if abs_col >= limit_col or abs_col >= cols:
                raise ValueError('invalid_input:values_out_of_bounds')
            out.append((abs_row, abs_col, cell))
    return out
