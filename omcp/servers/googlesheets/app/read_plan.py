# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Plan and assemble Sheets value reads without touching the API.

Splitting planning from fetching is what lets a batch read cost a constant
number of Google requests: every range is resolved and bounded against a single
workbook metadata snapshot here, then the orchestrator fetches all windows in
one `values.batchGet`. Keeping this module free of API calls also makes the
window math and the historical reply shapes unit-testable.
"""

from dataclasses import dataclass
from typing import Any

from .ranges import (
    GridRange,
    bound_read_window,
    format_grid_range_a1,
    normalize_values_range,
    parse_a1_grid_range,
    resolve_sheet_id,
    strip_sheet_from_a1,
)


def first_cell_range(qualified: str) -> str:
    """Return a one-cell range at the start of a qualified A1 range.

    Open spans and whole-sheet ranges have no closed origin, so the probe
    uses A1 on that sheet. The calculated probe only needs one cell: the
    workbook calculation, not the caller's window, is what makes the read wait.
    """
    sheet, rest = strip_sheet_from_a1(qualified)
    try:
        grid = parse_a1_grid_range(rest or 'A1', 0)
        cell = format_grid_range_a1(
            GridRange(
                sheet_id=0,
                start_row=grid.start_row,
                end_row=grid.start_row + 1,
                start_col=grid.start_col,
                end_col=grid.start_col + 1,
            )
        )
    except ValueError:
        cell = 'A1'
    if not sheet:
        return cell
    return qualified_range(sheet, cell)


def qualified_range(title: str, range_a1: str | None) -> str:
    """Build a fully-qualified `'Title'!A1` range for the values APIs.

    Single quotes in a sheet title are doubled, matching Sheets A1 quoting.
    """
    safe_title = title.replace("'", "''")
    if range_a1:
        return f"'{safe_title}'!{range_a1}"
    return f"'{safe_title}'"


@dataclass(frozen=True)
class WorkbookSnapshot:
    """Every sheet entry from one `spreadsheets.get` metadata call.

    Entries carry `properties` plus `rowGroups`/`columnGroups`, i.e. the field
    mask `sheets(properties,rowGroups,columnGroups)`. Order is the API's, so
    `entries[0]` is the first sheet — what an unqualified A1 range targets.
    """

    entries: tuple[dict[str, Any], ...]

    def entry_for_range(self, range_notation: str) -> dict[str, Any]:
        """Resolve the sheet entry an A1 range refers to.

        An unqualified range (no `!`) resolves to the first sheet, matching the
        Sheets values API default. Raises ValueError('sheet_not_found:…') when a
        prefixed title or id is not in the snapshot.
        """
        if not self.entries:
            raise ValueError(f'sheet_not_found:{range_notation}')
        sheet_prefix, _rest = strip_sheet_from_a1(range_notation)
        if sheet_prefix is None:
            return self.entries[0]
        meta = [
            {'sheet_id': entry.get('properties', {}).get('sheetId'), 'title': entry.get('properties', {}).get('title')}
            for entry in self.entries
        ]
        sheet_id = resolve_sheet_id(meta, sheet_prefix)
        for entry in self.entries:
            if entry.get('properties', {}).get('sheetId') == sheet_id:
                return entry
        raise ValueError(f'sheet_not_found:{range_notation}')


@dataclass(frozen=True)
class RangePlan:
    """One requested range resolved to a single fetchable window.

    `requested` is the agent's original range string and stays the reply key.
    `legacy_shape` records the pre-envelope conditions (fits the budget, no
    paging origin), so `build_reply` can keep returning the historical bare
    list. `empty` marks a degenerate window (zero-size grid or paging past the
    allocated edge) that must not be fetched.
    """

    requested: str
    entry: dict[str, Any]
    title: str
    window: GridRange
    window_a1: str
    qualified: str
    truncated: bool
    next_origin: tuple[int, int] | None
    legacy_shape: bool
    empty: bool
    max_cells: int


def plan_windows(
    snapshot: WorkbookSnapshot,
    ranges: list[str],
    *,
    max_cells: int,
    start_row: int,
    start_col: int,
) -> list[RangePlan]:
    """Resolve and bound every requested range against one snapshot.

    Applies `normalize_values_range` (open/whole-sheet ranges against the
    allocated grid) then `bound_read_window` (soft cap from a 1-based origin) per
    range, so the per-range budget behavior is identical to the historical
    one-request-per-range path. Raises the same `sheet_not_found:` /
    `invalid_*` ValueErrors, before any caller issues a fetch.
    """
    plans: list[RangePlan] = []
    for range_notation in ranges:
        entry = snapshot.entry_for_range(range_notation)
        props = entry.get('properties', {})
        title = props.get('title')
        grid_props = props.get('gridProperties', {})
        row_count = grid_props.get('rowCount', 0)
        column_count = grid_props.get('columnCount', 0)
        sheet_id = props.get('sheetId', 0)

        full = normalize_values_range(range_notation, row_count=row_count, column_count=column_count)
        window, truncated, next_origin = bound_read_window(
            full, max_cells=max_cells, start_row=start_row, start_col=start_col
        )
        window = GridRange(sheet_id, window.start_row, window.end_row, window.start_col, window.end_col)
        empty = window.end_row <= window.start_row or window.end_col <= window.start_col
        if empty:
            # A degenerate window has no valid A1 form; name the origin cell so
            # the reply still carries a range, exactly as the old path did.
            window_a1 = format_grid_range_a1(
                GridRange(sheet_id, window.start_row, window.start_row + 1, window.start_col, window.start_col + 1)
            )
        else:
            window_a1 = format_grid_range_a1(window)
        plans.append(
            RangePlan(
                requested=range_notation,
                entry=entry,
                title=title,
                window=window,
                window_a1=window_a1,
                qualified=qualified_range(title, window_a1),
                truncated=truncated,
                next_origin=next_origin,
                legacy_shape=not truncated and start_row == 1 and start_col == 1,
                empty=empty,
                max_cells=max_cells,
            )
        )
    return plans


def build_reply(
    plan: RangePlan,
    values: list[list],
    *,
    notes: list[list] | None = None,
    sheet_meta: dict[str, Any] | None = None,
) -> list[list] | dict[str, Any]:
    """Assemble one range's reply in the shape that range has always returned.

    Bare 2D list for an under-budget, non-paging read without notes; the legacy
    `{'values', 'notes'}` object when notes were requested on that same read;
    otherwise the truncation envelope. `sheet_meta` is the caller's compact sheet
    snapshot and is only consulted for the envelope shape.
    """
    window_rows = plan.window.end_row - plan.window.start_row
    truncated = plan.truncated
    next_origin = plan.next_origin
    if truncated and len(values) < window_rows:
        # Short page: used data ended before the requested window edge even
        # though the allocated grid extends further.
        truncated = False
        next_origin = None

    if plan.legacy_shape:
        if notes is None:
            return values
        return {'values': values, 'notes': notes}

    envelope: dict[str, Any] = {
        'values': values,
        'range': plan.window_a1,
        'truncated': truncated,
        'max_cells': plan.max_cells,
        'cells_returned': window_rows * (plan.window.end_col - plan.window.start_col),
        'sheet': sheet_meta,
    }
    if truncated and next_origin is not None:
        next_row, next_col = next_origin
        props = plan.entry.get('properties', {})
        grid_props = props.get('gridProperties', {})
        full = normalize_values_range(
            plan.requested,
            row_count=grid_props.get('rowCount', 0),
            column_count=grid_props.get('columnCount', 0),
        )
        next_window, _truncated, _origin = bound_read_window(
            full, max_cells=plan.max_cells, start_row=next_row, start_col=next_col
        )
        envelope['next'] = {
            'start_row': next_row,
            'start_col': next_col,
            'hint_range': format_grid_range_a1(next_window),
        }
    if notes is not None:
        envelope['notes'] = notes
    return envelope
