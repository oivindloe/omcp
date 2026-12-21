# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Sheets API Client Wrapper."""

import copy
from collections.abc import Callable
from typing import Any

from googleapiclient.discovery import Resource

from . import charts as chart_helpers
from . import deadline
from . import pivots as pivot_helpers
from . import workbook_gate
from .auth import get_drive_service, get_sheets_service
from .cf_coverage import (
    build_rules_catalog,
    covering_indexes_grid,
    filter_intersecting_rules,
)
from .format_regions import compact_formats, present_format_regions
from .ops import (
    build_add_dimension_group_request,
    build_auto_resize_request,
    build_basic_filter_request,
    build_clear_dimension_group_requests,
    build_conditional_format_replace_requests,
    build_copy_paste_request,
    build_cut_paste_request,
    build_data_validation_request,
    build_delete_dimension_group_request,
    build_format_requests,
    build_freeze_request,
    build_hide_sheet_request,
    build_move_dimension_request,
    build_move_sheet_request,
    build_named_range_requests,
    build_note_request,
    build_protect_sheet_requests,
    build_row_height_request,
    build_update_dimension_group_request,
    rewrite_colors_in_obj,
    rewrite_grid_ranges_in_obj,
)
from .ranges import (
    DimensionRange,
    GridRange,
    api_grid_range_to_a1,
    classify_move_source,
    format_dimension_range_a1,
    format_grid_range_a1,
    parse_a1_dimension_range,
    parse_a1_grid_range,
    resolve_move_destination,
    resolve_sheet_id,
    strip_sheet_from_a1,
)
from .read_plan import (
    RangePlan,
    WorkbookSnapshot,
    build_reply,
    first_cell_range,
    plan_windows,
    qualified_range,
)
from .region_compact import compact_validations, shift_region_a1s

# Sheets API valueRenderOption values accepted by read_cells / batch_read.
VALUE_RENDER_OPTIONS = frozenset({'FORMATTED_VALUE', 'UNFORMATTED_VALUE', 'FORMULA'})

# Sheets API valueInputOption values accepted by write_cells / batch_write /
# append_rows. INPUT_VALUE_OPTION_UNSPECIFIED is deliberately excluded: the API
# rejects it, so accepting it here would only trade a local failure for a 400.
VALUE_INPUT_OPTIONS = frozenset({'USER_ENTERED', 'RAW'})

# Soft cap on cells returned per read_cells/batch_read window (see
# docs/specs/2026-07-25-googlesheets-mcp-large-sheet-reads). Large/open
# ranges are bounded to this many cells and paged via start_row/start_col.
DEFAULT_MAX_CELLS = 250_000

# Sheets caps batchGet by URL length; 100 ranges per call stays well inside it
# while keeping a large batch to a couple of requests.
BATCHGET_MAX_RANGES = 100

_PIVOT_GRID_FIELDS = 'sheets.data(startRow,startColumn,rowData.values(pivotTable))'


# Entry-key spellings mirroring the tool-parameter aliases in schema_types.py:
# canonical entry key first, then the names the focused tools advertise.
_SHEET_KEYS = ('sheet', 'sheet_id', 'sheet_name')
_RANGE_KEYS = ('range', 'range_a1', 'range_notation')
_SOURCE_KEYS = ('source', 'source_range')
_DESTINATION_KEYS = ('destination', 'destination_range')


def _lookup_entry_field(entry: dict, context: str, names: tuple[str, ...]) -> tuple[str, Any] | None:
    """Find the one accepted spelling of a batch-entry field, or None if absent.

    Batch entries (`batch_format` entries, `batch_requests` ops) are plain
    dicts, so unlike tool parameters — where Pydantic `validation_alias`
    handles alternative names — the accepted spellings are resolved here. The
    focused tool's parameter name is accepted alongside the entry key, because
    the tool docstrings send callers to that tool for an op's fields.

    Supplying two spellings at once is rejected rather than resolved, matching
    the tool surface (where a name plus its alias is an unexpected keyword
    argument): a caller who retried with the other name would otherwise get a
    range they did not ask for, with no failure.
    """
    present = [name for name in names if name in entry]
    if len(present) > 1:
        raise ValueError(f'invalid_input:{context} ambiguous field: pass only one of {", ".join(present)}')
    if not present:
        return None
    return present[0], entry[present[0]]


def _entry_field(entry: dict, context: str, *names: str) -> Any:
    """Return a required batch-entry field under any of its accepted spellings.

    A missing field raises `invalid_input:` so it reaches the caller as the
    usual `{success, code, message}` payload; a bare KeyError would surface as
    an unstructured `{"error": "'source'"}`.
    """
    found = _lookup_entry_field(entry, context, names)
    if found is not None:
        return found[1]
    canonical, *alternates = names
    spellings = canonical if not alternates else f'{canonical} (or {", ".join(alternates)})'
    raise ValueError(f'invalid_input:{context} missing required field: {spellings}')


def _optional_entry_field(entry: dict, context: str, *names: str) -> Any:
    """Return an optional batch-entry field, or None when no spelling is present."""
    found = _lookup_entry_field(entry, context, names)
    return None if found is None else found[1]


def _normalize_dimension_groups(
    row_groups: list[dict], column_groups: list[dict], dimension: str | None = None
) -> list[dict]:
    """Flatten Sheets rowGroups/columnGroups into stable group dicts."""
    wanted = dimension.upper() if dimension else None
    if wanted is not None and wanted not in {'ROWS', 'COLUMNS'}:
        raise ValueError(f'invalid_dimension:{dimension}')
    out: list[dict] = []
    for raw in list(row_groups) + list(column_groups):
        rng = raw.get('range', {})
        dim = rng.get('dimension', 'ROWS')
        if wanted and dim != wanted:
            continue
        start = int(rng.get('startIndex', 0))
        end = int(rng.get('endIndex', 0))
        out.append(
            {
                'dimension': dim,
                'start_index': start,
                'end_index': end,
                'range_a1': format_dimension_range_a1(dim, start, end),
                'depth': int(raw.get('depth', 0)),
                'collapsed': bool(raw.get('collapsed', False)),
            }
        )
    return out


class SheetsClient:
    """Wrapper class for Google Sheets API operations."""

    def __init__(self) -> None:
        """Create a client that lazy-loads Sheets credentials on first use."""
        self._service: Resource | None = None

    @property
    def service(self) -> Resource:
        """Lazy-load the Sheets API service."""
        if self._service is None:
            self._service = get_sheets_service()
        return self._service

    @property
    def spreadsheets(self):
        """Access the spreadsheets resource."""
        return self.service.spreadsheets()

    @property
    def values(self):
        """Access the spreadsheets.values resource."""
        return self.service.spreadsheets().values()

    # =========================================================================
    # Spreadsheet Management
    # =========================================================================

    def get_spreadsheet_info(self, spreadsheet_id: str) -> dict:
        """Get metadata about a spreadsheet.

        Args:
            spreadsheet_id: The ID of the spreadsheet.

        Returns:
            Spreadsheet metadata including title, sheets, and URL.
        """
        result = self.spreadsheets.get(spreadsheetId=spreadsheet_id).execute()
        sheets_info = []
        for sheet in result.get('sheets', []):
            props = sheet['properties']
            sheets_info.append(
                {
                    'sheet_id': props['sheetId'],
                    'title': props['title'],
                    'index': props['index'],
                    'row_count': props.get('gridProperties', {}).get('rowCount', 0),
                    'column_count': props.get('gridProperties', {}).get('columnCount', 0),
                }
            )

        return {
            'spreadsheet_id': result['spreadsheetId'],
            'title': result['properties']['title'],
            'url': result['spreadsheetUrl'],
            'locale': result['properties'].get('locale', ''),
            'sheets': sheets_info,
        }

    # =========================================================================
    # Sheet Management
    # =========================================================================

    def list_sheets(self, spreadsheet_id: str) -> list[dict]:
        """List all sheets in a spreadsheet.

        Args:
            spreadsheet_id: The ID of the spreadsheet.

        Returns:
            List of sheet information dictionaries.
        """
        info = self.get_spreadsheet_info(spreadsheet_id)
        return info['sheets']

    def create_sheet(self, spreadsheet_id: str, title: str, index: int | None = None) -> dict:
        """Create a new sheet in a spreadsheet.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            title: The title for the new sheet.
            index: Optional position index for the new sheet.

        Returns:
            New sheet properties.
        """
        properties: dict[str, Any] = {'title': title}
        if index is not None:
            properties['index'] = index

        request = {'requests': [{'addSheet': {'properties': properties}}]}

        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()

        new_sheet = result['replies'][0]['addSheet']['properties']
        return {
            'sheet_id': new_sheet['sheetId'],
            'title': new_sheet['title'],
            'index': new_sheet['index'],
        }

    def delete_sheet(self, spreadsheet_id: str, sheet: str | int) -> dict:
        """Delete a sheet identified by title or numeric id.

        Returns:
            {'success': True, 'sheet_id', 'title'}
        """
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {'requests': [{'deleteSheet': {'sheetId': sheet_id}}]}
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def rename_sheet(self, spreadsheet_id: str, sheet: str | int, new_title: str) -> dict:
        """Rename a sheet identified by title or numeric id.

        Returns:
            {'success': True, 'sheet_id', 'title'} with the new title.
        """
        sheet_id, _old_title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'updateSheetProperties': {
                        'properties': {'sheetId': sheet_id, 'title': new_title},
                        'fields': 'title',
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': new_title}

    def duplicate_sheet(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        new_title: str,
        insert_index: int | None = None,
    ) -> dict:
        """Duplicate a sheet identified by title or numeric id.

        Returns:
            New sheet properties (sheet_id, title, index).
        """
        sheet_id, _title = self.resolve_sheet(spreadsheet_id, sheet)
        request_body: dict[str, Any] = {
            'sourceSheetId': sheet_id,
            'newSheetName': new_title,
        }
        if insert_index is not None:
            request_body['insertSheetIndex'] = insert_index

        request = {'requests': [{'duplicateSheet': request_body}]}
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        new_sheet = result['replies'][0]['duplicateSheet']['properties']
        return {
            'sheet_id': new_sheet['sheetId'],
            'title': new_sheet['title'],
            'index': new_sheet['index'],
        }

    def copy_sheet(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        destination_spreadsheet_id: str,
    ) -> dict:
        """Copy one tab into another existing spreadsheet via sheets.copyTo.

        Destination must already exist (Drive create_file). Same-id copies are
        refused so callers use duplicate_sheet. copyTo's HTTP path names the
        source; the new tab is written on the destination, so this waits for
        source writes and holds a destination write slot around the request.
        """
        source_id = spreadsheet_id.strip()
        dest_id = destination_spreadsheet_id.strip()
        if not dest_id:
            raise ValueError('invalid_input:destination_spreadsheet_id is required')
        if not source_id:
            raise ValueError('invalid_input:spreadsheet_id is required')
        if source_id == dest_id:
            raise ValueError(
                'invalid_input:destination_spreadsheet_id must differ from '
                'spreadsheet_id; use duplicate_sheet for a same-file copy'
            )
        sheet_id, _title = self.resolve_sheet(source_id, sheet)
        write_wait = workbook_gate.read_gate_wait_sec()
        left = deadline.remaining()
        if left is not None:
            write_wait = min(write_wait, max(0.0, left))
        workbook_gate.wait_for_writes(source_id, write_wait)
        body = {'destinationSpreadsheetId': dest_id}
        with workbook_gate.writing(dest_id, write_wait):
            copied = self.spreadsheets.sheets().copyTo(spreadsheetId=source_id, sheetId=sheet_id, body=body).execute()
        return {
            'success': True,
            'spreadsheet_id': source_id,
            'destination_spreadsheet_id': dest_id,
            'sheet_id': copied.get('sheetId'),
            'title': copied.get('title', ''),
            'index': copied.get('index'),
        }

    def _get_sheet_id_by_name(self, spreadsheet_id: str, sheet_name: str) -> int:
        """Get sheet ID from sheet name.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            sheet_name: The name/title of the sheet.

        Returns:
            The numeric sheet ID.
        """
        sheets = self.list_sheets(spreadsheet_id)
        for sheet in sheets:
            if sheet['title'] == sheet_name:
                return sheet['sheet_id']
        raise ValueError(f"Sheet '{sheet_name}' not found in spreadsheet")

    def _validate_value_render(self, value_render: str) -> None:
        """Raise ValueError('invalid_value_render:...') for unsupported render options."""
        if value_render not in VALUE_RENDER_OPTIONS:
            raise ValueError(f'invalid_value_render:{value_render}')

    def _validate_value_input_option(self, value_input_option: str) -> None:
        """Raise ValueError('invalid_value_input_option:...') for unsupported write options.

        Checked locally so a guessed spelling fails with the same stable
        `{success, code, message}` payload as every other bad argument,
        instead of an opaque Google 400 after the request goes out.
        """
        if value_input_option not in VALUE_INPUT_OPTIONS:
            raise ValueError(f'invalid_value_input_option:{value_input_option}')

    def _get_sheet_snapshot(self, spreadsheet_id: str, sheet: str | int, fields: str) -> dict:
        """Fetch one sheet's raw API entry (properties + requested extra fields).

        Resolves `sheet` (title or numeric id) against the `properties` in
        the same response, so callers needing more than the bare
        sheet_id/title (protections, conditional formats, basic filter, ...)
        only issue a single `spreadsheets.get` call. `fields` must include
        at least `sheets.properties` (or a narrower `sheets.properties.*`)
        so resolution can succeed.
        """
        result = self.spreadsheets.get(spreadsheetId=spreadsheet_id, fields=fields).execute()
        sheets_meta = [
            {'sheet_id': s.get('properties', {}).get('sheetId'), 'title': s.get('properties', {}).get('title')}
            for s in result.get('sheets', [])
        ]
        sheet_id = resolve_sheet_id(sheets_meta, sheet)
        for s in result.get('sheets', []):
            if s.get('properties', {}).get('sheetId') == sheet_id:
                return s
        raise ValueError(f'sheet_not_found:{sheet}')

    def _workbook_snapshot(self, spreadsheet_id: str) -> WorkbookSnapshot:
        """Fetch every sheet's properties and groups in one metadata call.

        One snapshot serves all ranges in a read. It is deliberately scoped to
        that call because a structural write could invalidate cross-call cache.
        """
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id, fields='sheets(properties,rowGroups,columnGroups)'
        ).execute()
        return WorkbookSnapshot(entries=tuple(result.get('sheets', [])))

    def _fetch_windows(self, spreadsheet_id: str, plans: list[RangePlan], value_render: str) -> dict[str, list[list]]:
        """Fetch all non-empty windows in ordered values.batchGet chunks.

        Sheets returns valueRanges in request order and omits `values` for
        ranges with no data; an omitted key therefore maps to the legacy [].
        A reply with a *different number* of valueRanges is a protocol failure,
        not an empty range: pairing it up positionally would report trailing
        ranges as empty, which no caller could tell apart from empty sheets.
        """
        fetchable = [plan for plan in plans if not plan.empty]
        out: dict[str, list[list]] = {}
        for start in range(0, len(fetchable), BATCHGET_MAX_RANGES):
            chunk = fetchable[start : start + BATCHGET_MAX_RANGES]
            result = self.values.batchGet(
                spreadsheetId=spreadsheet_id,
                ranges=[plan.qualified for plan in chunk],
                valueRenderOption=value_render,
            ).execute()
            value_ranges = result.get('valueRanges', [])
            if len(value_ranges) != len(chunk):
                raise ValueError(f'values_batch_get_mismatch:requested={len(chunk)},returned={len(value_ranges)}')
            for plan, value_range in zip(chunk, value_ranges, strict=True):
                out[plan.qualified] = value_range.get('values', [])
        return out

    def _fetch_notes(self, spreadsheet_id: str, plans: list[RangePlan]) -> dict[str, list[list]]:
        """Fetch notes for every non-empty window in as few grid calls as possible.

        Sheets groups includeGridData `data` blocks under one `sheets` entry per
        sheet, in the order the ranges for that sheet were requested — so blocks
        are mapped back by (sheet title, position within that sheet) rather than
        by a flat index. Chunked by cumulative window cells so one call cannot
        pull an unbounded payload.
        """
        fetchable = [plan for plan in plans if not plan.empty]
        out: dict[str, list[list]] = {}
        chunk: list[RangePlan] = []
        chunk_cells = 0
        for plan in fetchable:
            cells = (plan.window.end_row - plan.window.start_row) * (plan.window.end_col - plan.window.start_col)
            if chunk and chunk_cells + cells > DEFAULT_MAX_CELLS:
                out.update(self._fetch_notes_chunk(spreadsheet_id, chunk))
                chunk, chunk_cells = [], 0
            chunk.append(plan)
            chunk_cells += cells
        if chunk:
            out.update(self._fetch_notes_chunk(spreadsheet_id, chunk))
        return out

    def _fetch_notes_chunk(self, spreadsheet_id: str, plans: list[RangePlan]) -> dict[str, list[list]]:
        """Fetch one grid call's worth of notes and map sparse blocks back to plans."""
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            ranges=[plan.qualified for plan in plans],
            includeGridData=True,
            fields='sheets(properties.title,data.rowData.values.note)',
        ).execute()
        blocks_by_title: dict[str, list[dict]] = {}
        for sheet in result.get('sheets', []):
            title = sheet.get('properties', {}).get('title')
            blocks_by_title[title] = sheet.get('data', [])
        seen: dict[str, int] = {}
        out: dict[str, list[list]] = {}
        for plan in plans:
            position = seen.get(plan.title, 0)
            seen[plan.title] = position + 1
            blocks = blocks_by_title.get(plan.title, [])
            block = blocks[position] if position < len(blocks) else {}
            # Sheets omits empty rows, cells, and grid-data keys; preserving
            # those sparse lists matches the existing note-read representation.
            out[plan.qualified] = [
                [cell.get('note') for cell in row.get('values', [])] for row in block.get('rowData', [])
            ]
        return out

    def _read_ranges(
        self,
        spreadsheet_id: str,
        ranges: list[str],
        *,
        value_render: str,
        include_notes: bool,
        max_cells: int,
        start_row: int,
        start_col: int,
        probe_calculated: bool = False,
    ) -> dict[str, Any]:
        """Read ranges through one snapshot and chunked value and note fetches.

        When ``probe_calculated`` is set, one cell is read before the caller's
        batch. A failure there means the workbook cannot serve calculated
        values yet, so the larger batch is not sent.
        """
        self._validate_value_render(value_render)
        if max_cells < 1:
            raise ValueError(f'invalid_max_cells:{max_cells}')
        if start_row < 1 or start_col < 1:
            raise ValueError(f'invalid_start:row={start_row},col={start_col}')

        deadline.check('snapshot')
        snapshot = self._workbook_snapshot(spreadsheet_id)
        plans = plan_windows(snapshot, ranges, max_cells=max_cells, start_row=start_row, start_col=start_col)
        if probe_calculated:
            self._probe_calculated_cell(spreadsheet_id, plans, value_render)
        deadline.check('values_batch_get')
        values_by_range = self._fetch_windows(spreadsheet_id, plans, value_render)
        notes_by_range: dict[str, list[list[Any]]] = {}
        if include_notes:
            deadline.check('notes_grid')
            notes_by_range = self._fetch_notes(spreadsheet_id, plans)

        out: dict[str, Any] = {}
        for plan in plans:
            values = [] if plan.empty else values_by_range.get(plan.qualified, [])
            notes = None
            if include_notes:
                notes = [] if plan.empty else notes_by_range.get(plan.qualified, [])
            out[plan.requested] = build_reply(
                plan,
                values,
                notes=notes,
                sheet_meta=None if plan.legacy_shape else self._compact_sheet_meta_from_entry(plan.entry),
            )
        return out

    def _probe_calculated_cell(self, spreadsheet_id: str, plans: list[RangePlan], value_render: str) -> None:
        """Read the first cell of the first window before a calculated batch.

        The cell stands in for the workbook cache. When this request fails, the
        caller's ranges are not fetched on this attempt.
        """
        plan = next((item for item in plans if not item.empty), None)
        if plan is None:
            return
        deadline.check('values_probe')
        self.values.get(
            spreadsheetId=spreadsheet_id,
            range=first_cell_range(plan.qualified),
            valueRenderOption=value_render,
        ).execute()

    def resolve_sheet(self, spreadsheet_id: str, sheet: str | int) -> tuple[int, str]:
        """Resolve a sheet title or numeric id to (sheet_id, title) with one API call."""
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets.properties')
        props = entry.get('properties', {})
        return props.get('sheetId'), props.get('title')

    def _grid_for(self, sheet_id: int, range_a1: str) -> GridRange:
        """Parse an A1 range into a GridRange scoped to the resolved sheet id."""
        return parse_a1_grid_range(range_a1, sheet_id)

    def _extract_row_data(self, result: dict, cell_fn: Callable[[dict], Any]) -> list[list]:
        """Convert a spreadsheets.get includeGridData response into a 2D list via cell_fn.

        Assumes the caller requested a single-range response (one `sheets`
        entry, one `data` block), matching the single-range `ranges=[...]`
        calls made by `_read_grid_field`.
        """
        sheets = result.get('sheets', [])
        if not sheets:
            return []
        data_blocks = sheets[0].get('data', [])
        if not data_blocks:
            return []
        rows = data_blocks[0].get('rowData', [])
        return [[cell_fn(cell) for cell in row.get('values', [])] for row in rows]

    def _read_grid_field(self, spreadsheet_id: str, range_notation: str, field: str | tuple[str, ...]) -> list[list]:
        """Fetch one or more per-cell fields via spreadsheets.get includeGridData.

        `field` is a single field name (e.g. "note") or a tuple of names
        (e.g. ("userEnteredFormat", "effectiveFormat")); returns a 2D list
        matching the range's row/col shape — a bare value per cell for a
        single field, or a dict of the requested fields for a tuple.
        """
        fields = field if isinstance(field, tuple) else (field,)
        mask = ','.join(f'sheets.data.rowData.values.{name}' for name in fields)
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            ranges=[range_notation],
            includeGridData=True,
            fields=mask,
        ).execute()

        def _cell_value(cell: dict) -> Any:
            """Pick out the requested field(s) for one cell."""
            if isinstance(field, tuple):
                return {name: cell.get(name) for name in fields}
            return cell.get(field)

        return self._extract_row_data(result, _cell_value)

    # =========================================================================
    # Cell Operations
    # =========================================================================

    def read_cells(
        self,
        spreadsheet_id: str,
        range_notation: str,
        value_render: str = 'UNFORMATTED_VALUE',
        include_notes: bool = False,
        max_cells: int = DEFAULT_MAX_CELLS,
        start_row: int = 1,
        start_col: int = 1,
    ) -> list[list] | dict[str, Any]:
        """Read values and optionally notes from a range, soft-capped to max_cells.

        This is the single-range entry into the same two-request pipeline used
        by `batch_read`: one per-call metadata snapshot and one values.batchGet.
        Only the bounded window is fetched, so large sheets never pull more
        than one window per call.

        Formats are not available here: use `get_format_regions(sheet,
        range_a1=…)`, which returns compact base + exception regions instead of
        a dense per-cell grid.

        Continuation: when the reply is `truncated`, repeat the call with
        `start_row`/`start_col` taken from `next` (same `range_notation` /
        `max_cells`) to fetch the following window. Paging goes rows-first
        within the current column span; when a single row already exceeds
        `max_cells`, the window clamps columns instead and `next` advances
        `start_col` (horizontal paging). A short values page (fewer rows
        than the requested window, i.e. used data ended) clears `truncated`
        and omits `next` even though the allocated range extends further.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            range_notation: A1 notation range (e.g., "Sheet1!A1:D10"), or an
                open/whole-sheet range (e.g. "Sheet1", "Sheet1!B:D", "2:10").
            value_render: One of UNFORMATTED_VALUE (default; dates/times are
                serial numbers), FORMATTED_VALUE (display strings), FORMULA.
            include_notes: When True, also fetch cell notes for the bounded window.
            max_cells: Soft cap on cells fetched in this reply (default `DEFAULT_MAX_CELLS`).
            start_row: 1-based row origin for the read window (for continuation).
            start_col: 1-based column origin for the read window (for continuation).

        Returns:
            A bare 2D list when the full normalized range fits under
            `max_cells`, `start_row`/`start_col` are both 1, and
            `include_notes` is not set (unchanged legacy shape). When notes are
            requested on that same under-budget, non-paging read, returns the
            legacy `{'values', 'notes'}` object.
            Otherwise returns the truncation envelope:
            `{'values', 'range', 'truncated', 'max_cells', 'cells_returned',
            'next' (present iff truncated), 'sheet', 'notes' (iff requested)}`.
            `range` and `next.hint_range` are sheet-scoped A1 (no title prefix);
            `sheet` is the compact snapshot from `_compact_sheet_meta_from_entry`.

        Raises:
            ValueError: `invalid_value_render:...`, `invalid_max_cells:...`,
                or `invalid_start:...` for bad arguments.
        """
        return self._read_ranges(
            spreadsheet_id,
            [range_notation],
            value_render=value_render,
            include_notes=include_notes,
            max_cells=max_cells,
            start_row=start_row,
            start_col=start_col,
        )[range_notation]

    def write_cells(
        self,
        spreadsheet_id: str,
        range_notation: str,
        values: list[list],
        value_input_option: str = 'USER_ENTERED',
    ) -> dict:
        """Write values to a range.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            range_notation: A1 notation range (e.g., "Sheet1!A1").
            values: 2D list of values to write. Use formulas like "=SUM(A1:A10)".
            value_input_option: USER_ENTERED parses input as if typed by a
                person; RAW stores it verbatim.

        Returns:
            Update result with number of updated cells.

        Raises:
            ValueError: `invalid_value_input_option:...` for an unsupported option.
        """
        self._validate_value_input_option(value_input_option)
        result = self.values.update(
            spreadsheetId=spreadsheet_id,
            range=range_notation,
            valueInputOption=value_input_option,
            body={'values': values},
        ).execute()

        return {
            'updated_range': result.get('updatedRange', ''),
            'updated_rows': result.get('updatedRows', 0),
            'updated_columns': result.get('updatedColumns', 0),
            'updated_cells': result.get('updatedCells', 0),
        }

    def batch_read(
        self,
        spreadsheet_id: str,
        ranges: list[str],
        value_render: str = 'UNFORMATTED_VALUE',
        include_notes: bool = False,
        max_cells: int = DEFAULT_MAX_CELLS,
        start_row: int = 1,
        start_col: int = 1,
    ) -> dict[str, Any]:
        """Read values from multiple ranges, soft-capped per range to max_cells.

        The whole call shares one metadata snapshot and uses chunked
        values.batchGet requests. Each range still has its own bounded window,
        reply shape, and continuation metadata.

        Formats are not available here: use `get_format_regions(sheet,
        range_a1=…)`, which returns compact base + exception regions instead of
        a dense per-cell grid.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            ranges: List of A1 notation ranges.
            value_render: One of UNFORMATTED_VALUE (default; dates/times are
                serial numbers), FORMATTED_VALUE (display strings), FORMULA.
            include_notes: When True, also fetch cell notes per range.
            max_cells: Soft cap on cells fetched per range (default `DEFAULT_MAX_CELLS`).
            start_row: 1-based row origin applied to every range (for continuation).
            start_col: 1-based column origin applied to every range (for continuation).

        Returns:
            Dictionary mapping each input range string to that range's
            `read_cells` reply: a bare 2D list (or, with notes, the legacy
            `{'values', 'notes'}` object) for ranges that fit under `max_cells`,
            or the truncation envelope
            (`{'values', 'range', 'truncated', 'max_cells', 'cells_returned',
            'next'?, 'sheet', 'notes'?}`) for ranges that don't.
            The reply shape is decided independently per range, so a mixed
            batch can return legacy lists for small ranges alongside
            envelopes for large/open ones.

        Raises:
            ValueError: `invalid_value_render:...`, `invalid_max_cells:...`,
                or `invalid_start:...` for bad arguments.
        """
        return self._read_ranges(
            spreadsheet_id,
            ranges,
            value_render=value_render,
            include_notes=include_notes,
            max_cells=max_cells,
            start_row=start_row,
            start_col=start_col,
            probe_calculated=value_render != 'FORMULA',
        )

    def batch_write(
        self,
        spreadsheet_id: str,
        data: list[dict],
        value_input_option: str = 'USER_ENTERED',
    ) -> dict:
        """Write values to multiple ranges.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            data: List of {"range": "A1:B2", "values": [[1, 2], [3, 4]]} dicts.
            value_input_option: USER_ENTERED parses input as if typed by a
                person; RAW stores it verbatim. Applies to every entry.

        Returns:
            Batch update result.

        Raises:
            ValueError: `invalid_value_input_option:...` for an unsupported option.
        """
        self._validate_value_input_option(value_input_option)
        result = self.values.batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={'valueInputOption': value_input_option, 'data': data},
        ).execute()

        return {
            'total_updated_cells': result.get('totalUpdatedCells', 0),
            'total_updated_rows': result.get('totalUpdatedRows', 0),
            'total_updated_columns': result.get('totalUpdatedColumns', 0),
        }

    def clear_cells(self, spreadsheet_id: str, range_notation: str) -> bool:
        """Clear values in a range.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            range_notation: A1 notation range to clear.

        Returns:
            True if successful.
        """
        self.values.clear(spreadsheetId=spreadsheet_id, range=range_notation).execute()
        return True

    def append_rows(
        self,
        spreadsheet_id: str,
        range_notation: str,
        values: list[list],
        value_input_option: str = 'USER_ENTERED',
    ) -> dict:
        """Append rows to a sheet.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            range_notation: A1 notation (e.g., "Sheet1!A:A" to append to column A).
            values: 2D list of values to append.
            value_input_option: USER_ENTERED parses input as if typed by a
                person; RAW stores it verbatim.

        Returns:
            Append result with updated range.

        Raises:
            ValueError: `invalid_value_input_option:...` for an unsupported option.
        """
        self._validate_value_input_option(value_input_option)
        result = self.values.append(
            spreadsheetId=spreadsheet_id,
            range=range_notation,
            valueInputOption=value_input_option,
            insertDataOption='INSERT_ROWS',
            body={'values': values},
        ).execute()

        updates = result.get('updates', {})
        return {
            'updated_range': updates.get('updatedRange', ''),
            'updated_rows': updates.get('updatedRows', 0),
            'updated_cells': updates.get('updatedCells', 0),
        }

    # =========================================================================
    # Row/Column Operations
    # =========================================================================

    def insert_rows(self, spreadsheet_id: str, sheet: str | int, start_index: int, num_rows: int) -> dict:
        """Insert empty rows on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'insertDimension': {
                        'range': {
                            'sheetId': sheet_id,
                            'dimension': 'ROWS',
                            'startIndex': start_index,
                            'endIndex': start_index + num_rows,
                        },
                        'inheritFromBefore': start_index > 0,
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def insert_columns(self, spreadsheet_id: str, sheet: str | int, start_index: int, num_columns: int) -> dict:
        """Insert empty columns on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'insertDimension': {
                        'range': {
                            'sheetId': sheet_id,
                            'dimension': 'COLUMNS',
                            'startIndex': start_index,
                            'endIndex': start_index + num_columns,
                        },
                        'inheritFromBefore': start_index > 0,
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def delete_rows(self, spreadsheet_id: str, sheet: str | int, start_index: int, num_rows: int) -> dict:
        """Delete rows on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'deleteDimension': {
                        'range': {
                            'sheetId': sheet_id,
                            'dimension': 'ROWS',
                            'startIndex': start_index,
                            'endIndex': start_index + num_rows,
                        }
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def delete_columns(self, spreadsheet_id: str, sheet: str | int, start_index: int, num_columns: int) -> dict:
        """Delete columns on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'deleteDimension': {
                        'range': {
                            'sheetId': sheet_id,
                            'dimension': 'COLUMNS',
                            'startIndex': start_index,
                            'endIndex': start_index + num_columns,
                        }
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    # =========================================================================
    # Formatting
    # =========================================================================
    #
    # `format_cells` (fill/font/align only, raw row/col indices) was removed
    # in favor of `batch_format`, which composes `ops.build_format_requests`
    # over resolved sheet/A1 ranges and supports numberFormat/borders too.

    def batch_update(self, spreadsheet_id: str, requests: list[dict]) -> dict:
        """Send pre-built request dicts in a single spreadsheets.batchUpdate call.

        Thin passthrough for callers (and `batch_requests`) that already
        have Sheets API `Request` dicts, e.g. from `ops.py` builders.
        """
        if not requests:
            return {'success': True, 'replies': []}
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'replies': result.get('replies', [])}

    def batch_format(self, spreadsheet_id: str, entries: list[dict]) -> dict:
        """Apply CellFormat-like formatting to one or more ranges in one batchUpdate.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            entries: List of {"sheet": title|id, "range": "A1:B2", "format": {...}}
                (see `ops.build_format_requests` for supported format keys).
                An empty `format` clears the range's formatting; `format` is
                required, so a typo cannot be read as "clear this range".

        Returns:
            {'success': True, 'entries': [{'sheet_id', 'title', 'range'}, ...]}

        Raises:
            ValueError: `invalid_input:` when an entry omits sheet/range/format.
        """
        requests: list[dict] = []
        resolved: list[dict] = []
        for index, entry in enumerate(entries):
            context = f'batch_format entries[{index}]'
            sheet_id, title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            range_a1 = _entry_field(entry, context, *_RANGE_KEYS)
            grid = self._grid_for(sheet_id, range_a1)
            requests.extend(build_format_requests(grid, _entry_field(entry, context, 'format')))
            resolved.append({'sheet_id': sheet_id, 'title': title, 'range': range_a1})
        if requests:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'entries': resolved}

    def get_cell_formats(self, spreadsheet_id: str, sheet: str | int, range_a1: str) -> dict:
        """Return userEntered/effective cell formats for a range.

        Returns:
            {'sheet_id', 'title', 'range', 'formats': [[{'userEnteredFormat', 'effectiveFormat'}, ...], ...]}
        """
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        range_notation = qualified_range(title, range_a1)
        formats = self._read_grid_field(spreadsheet_id, range_notation, ('userEnteredFormat', 'effectiveFormat'))
        return {'sheet_id': sheet_id, 'title': title, 'range': range_a1, 'formats': formats}

    def get_format_regions(
        self, spreadsheet_id: str, sheet: str | int, max_ranges: int = 200, *, range_a1: str | None = None
    ) -> dict:
        """Analyze formats in a requested window or a sheet's effective used extent.

        An explicit closed A1 range is clipped to the allocated sheet size and
        remains the analyzed window even when blank. Without ``range_a1``, the
        analyzed window is the used extent: cells with a value or non-empty
        entered format. Both paths fetch only the needed ranges in row pages,
        then attach intersecting conditional-format coverage to compact regions.

        Returns:
            `{'sheet_id', 'title', **compact_formats(...)}` — see
            `format_regions.compact_formats` for the `analyzed_range`/
            `base`/`sections`/`range_count`/`truncated` shape, plus `rules`.

        Raises:
            ValueError: `invalid_max_ranges:...` for `max_ranges < 1`, or
                `sheet_not_found:<sheet>` when `sheet` does not resolve.
        """
        if max_ranges < 1:
            raise ValueError(f'invalid_max_ranges:{max_ranges}')

        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,conditionalFormats)')
        props = entry.get('properties', {})
        sheet_id, title = props.get('sheetId'), props.get('title')
        rules = entry.get('conditionalFormats', [])
        grid_props = props.get('gridProperties', {})
        row_count = int(grid_props.get('rowCount') or 0)
        column_count = int(grid_props.get('columnCount') or 0)
        if row_count < 1 or column_count < 1:
            empty = present_format_regions(compact_formats([], max_ranges=max_ranges))
            return {'sheet_id': sheet_id, 'title': title, **empty, 'rules': []}

        requested: GridRange | None = None
        if range_a1 is not None:
            parsed = self._grid_for(sheet_id, range_a1)
            requested = GridRange(
                sheet_id=sheet_id,
                start_row=max(0, min(parsed.start_row, row_count)),
                end_row=max(0, min(parsed.end_row, row_count)),
                start_col=max(0, min(parsed.start_col, column_count)),
                end_col=max(0, min(parsed.end_col, column_count)),
            )
            if requested.start_row >= requested.end_row or requested.start_col >= requested.end_col:
                empty = present_format_regions(compact_formats([], max_ranges=max_ranges))
                return {'sheet_id': sheet_id, 'title': title, **empty, 'rules': []}

        window_start_row = requested.start_row if requested else 0
        window_end_row = requested.end_row if requested else row_count
        window_start_col = requested.start_col if requested else 0
        window_end_col = requested.end_col if requested else column_count
        page_rows = max(1, DEFAULT_MAX_CELLS // (window_end_col - window_start_col))
        fields = 'sheets.data(startRow,startColumn,rowData.values(userEnteredFormat,effectiveFormat,userEnteredValue,effectiveValue))'
        raw_by_row: dict[int, list[dict]] = {}
        max_r = max_c = -1
        min_r = min_c = None

        def _has_value(cell: dict) -> bool:
            """True when the cell has an entered or effective value."""
            return bool(cell.get('userEnteredValue') or cell.get('effectiveValue'))

        def _has_user_format(cell: dict) -> bool:
            """True when userEnteredFormat is a non-empty object."""
            fmt = cell.get('userEnteredFormat')
            return isinstance(fmt, dict) and bool(fmt)

        for start in range(window_start_row, window_end_row, page_rows):
            end = min(start + page_rows, window_end_row)
            if requested is None:
                # Preserve the historical whole-width page notation.
                page_range_a1 = f'{start + 1}:{end}'
            else:
                page_range_a1 = format_grid_range_a1(
                    GridRange(
                        sheet_id=sheet_id,
                        start_row=start,
                        end_row=end,
                        start_col=window_start_col,
                        end_col=window_end_col,
                    )
                )
            qualified = qualified_range(title, page_range_a1)
            result = self.spreadsheets.get(
                spreadsheetId=spreadsheet_id,
                ranges=[qualified],
                includeGridData=True,
                fields=fields,
            ).execute()
            sheets = result.get('sheets', [])
            data_blocks = sheets[0].get('data', []) if sheets else []
            if not data_blocks:
                continue
            block = data_blocks[0]
            block_start_row = int(block.get('startRow') or start)
            block_start_col = int(block.get('startColumn') or 0)
            page_had_content = False
            for r_offset, row in enumerate(block.get('rowData', [])):
                abs_r = block_start_row + r_offset
                values = row.get('values', [])
                out_row = raw_by_row.setdefault(abs_r, [])
                for c_offset, cell in enumerate(values):
                    abs_c = block_start_col + c_offset
                    while len(out_row) <= abs_c:
                        out_row.append({'userEnteredFormat': None, 'effectiveFormat': None})
                    out_row[abs_c] = {
                        'userEnteredFormat': cell.get('userEnteredFormat'),
                        'effectiveFormat': cell.get('effectiveFormat'),
                    }
                    if _has_value(cell) or _has_user_format(cell):
                        page_had_content = True
                        max_r = max(max_r, abs_r)
                        max_c = max(max_c, abs_c)
                        min_r = abs_r if min_r is None else min(min_r, abs_r)
                        min_c = abs_c if min_c is None else min(min_c, abs_c)
            # Stop only after a fully empty page past known content (never
            # skip leading blank pages — content may start later).
            if requested is None and not page_had_content and max_r >= 0 and start > max_r:
                break

        if requested is None and (max_r < 0 or min_r is None or min_c is None):
            empty = present_format_regions(compact_formats([], max_ranges=max_ranges))
            return {'sheet_id': sheet_id, 'title': title, **empty, 'rules': []}

        if requested is not None:
            min_r, max_r = requested.start_row, requested.end_row - 1
            min_c, max_c = requested.start_col, requested.end_col - 1

        if min_r is None or min_c is None:
            empty = present_format_regions(compact_formats([], max_ranges=max_ranges))
            return {'sheet_id': sheet_id, 'title': title, **empty, 'rules': []}

        trimmed: list[list[dict]] = []
        for r in range(min_r, max_r + 1):
            src = raw_by_row.get(r, [])
            row: list[dict] = []
            for c in range(min_c, max_c + 1):
                if c < len(src):
                    row.append(src[c])
                else:
                    row.append({'userEnteredFormat': None, 'effectiveFormat': None})
            trimmed.append(row)

        analyzed = (min_r, min_c, max_r + 1, max_c + 1)
        filtered = filter_intersecting_rules(rules, analyzed)
        covering = covering_indexes_grid(
            n_rows=len(trimmed),
            n_cols=max_c - min_c + 1,
            filtered_rules=filtered,
            analyzed_origin=(min_r, min_c),
        )
        compressed = compact_formats(trimmed, max_ranges=max_ranges, covering_rule_indexes=covering)
        # Shift A1 ranges from the trimmed origin back to sheet coordinates.
        if min_r or min_c:
            compressed = shift_region_a1s(compressed, row_offset=min_r, col_offset=min_c)
        compressed = present_format_regions(compressed)
        return {
            'sheet_id': sheet_id,
            'title': title,
            **compressed,
            'rules': build_rules_catalog(filtered, analyzed=analyzed, sheet_id=sheet_id),
        }

    # =========================================================================
    # Named Ranges
    # =========================================================================

    def _find_named_range(self, spreadsheet_id: str, name: str) -> dict | None:
        """Look up an existing named range by name, or return None."""
        result = self.spreadsheets.get(spreadsheetId=spreadsheet_id, fields='namedRanges').execute()
        for named_range in result.get('namedRanges', []):
            if named_range.get('name') == name:
                return named_range
        return None

    def set_named_range(self, spreadsheet_id: str, name: str, sheet: str | int, range_a1: str) -> dict:
        """Create a named range, or update it in place when `name` already exists."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        grid = self._grid_for(sheet_id, range_a1)
        existing = self._find_named_range(spreadsheet_id, name)
        if existing is None:
            requests = build_named_range_requests('add', name=name, grid=grid)
        else:
            requests = build_named_range_requests(
                'update', name=name, grid=grid, named_range_id=existing['namedRangeId']
            )
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        if existing is None:
            reply = result.get('replies', [{}])[0]
            named_range_id = reply.get('addNamedRange', {}).get('namedRange', {}).get('namedRangeId')
        else:
            named_range_id = existing['namedRangeId']
        return {
            'success': True,
            'name': name,
            'named_range_id': named_range_id,
            'sheet_id': sheet_id,
            'title': title,
            'range': range_a1,
        }

    def delete_named_range(self, spreadsheet_id: str, name: str) -> dict:
        """Delete a named range by name.

        Raises:
            ValueError: with `named_range_not_found:<name>` when no named range matches.
        """
        existing = self._find_named_range(spreadsheet_id, name)
        if existing is None:
            raise ValueError(f'named_range_not_found:{name}')
        requests = build_named_range_requests('delete', named_range_id=existing['namedRangeId'])
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'name': name}

    def list_named_ranges(self, spreadsheet_id: str) -> dict:
        """List all named ranges in a spreadsheet.

        Each entry's ``range`` is a fully-qualified A1 string (``'Sheet'!A1:B2``),
        including sheet title for whole-sheet named ranges.
        """
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            fields='namedRanges,sheets(properties(sheetId,title))',
        ).execute()
        titles = {
            s.get('properties', {}).get('sheetId'): s.get('properties', {}).get('title')
            for s in result.get('sheets', [])
            if s.get('properties', {}).get('sheetId') is not None
        }
        named_ranges = []
        for nr in result.get('namedRanges', []):
            range_body = nr.get('range') or {}
            bare = api_grid_range_to_a1(range_body) if isinstance(range_body, dict) else ''
            sid = range_body.get('sheetId') if isinstance(range_body, dict) else None
            title = titles.get(sid) if sid is not None else None
            range_out = qualified_range(title, bare) if title else bare
            named_ranges.append({'name': nr.get('name'), 'named_range_id': nr.get('namedRangeId'), 'range': range_out})
        return {'named_ranges': named_ranges}

    # =========================================================================
    # Data Validation
    # =========================================================================

    def set_data_validation(self, spreadsheet_id: str, sheet: str | int, range_a1: str, rule: dict | None) -> dict:
        """Set (or, with `rule=None` or `{}`, clear) a data validation rule on a range."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        grid = self._grid_for(sheet_id, range_a1)
        request = build_data_validation_request(grid, rule)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'range': range_a1,
            'cleared': 'rule' not in request['setDataValidation'],
        }

    def list_data_validations(self, spreadsheet_id: str, sheet: str | int, max_ranges: int = 200) -> dict:
        """Return sparse data-validation regions grouped by identical rules.

        Pages `includeGridData` in row blocks of at most `DEFAULT_MAX_CELLS`
        cells (same page sizing as `get_format_regions`). Unlike formats,
        validations are sparse — an empty page does **not** prove later pages
        have no rules — so every allocated row block is scanned. The bounding
        box of non-empty `dataValidation` cells is compacted via
        `compact_validations` and A1 ranges are shifted back to sheet coords.

        Returns:
            `{'sheet_id', 'title', **compact_validations(...)}`.

        Raises:
            ValueError: `invalid_max_ranges:...` when `max_ranges < 1`, or
                `sheet_not_found:<sheet>` when `sheet` does not resolve.
        """
        if max_ranges < 1:
            raise ValueError(f'invalid_max_ranges:{max_ranges}')

        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets.properties')
        props = entry.get('properties', {})
        sheet_id, title = props.get('sheetId'), props.get('title')
        grid_props = props.get('gridProperties', {})
        row_count = int(grid_props.get('rowCount') or 0)
        column_count = int(grid_props.get('columnCount') or 0)
        if row_count < 1 or column_count < 1:
            return {'sheet_id': sheet_id, 'title': title, **compact_validations([], max_ranges=max_ranges)}

        page_rows = max(1, DEFAULT_MAX_CELLS // column_count)
        fields = 'sheets.data(startRow,startColumn,rowData.values(dataValidation))'
        raw_by_row: dict[int, list[dict[str, Any] | None]] = {}
        max_r = max_c = -1
        min_r = min_c = None
        # Scan every page: validations can appear after arbitrarily large gaps.
        for start in range(0, row_count, page_rows):
            end = min(start + page_rows, row_count)
            result = self.spreadsheets.get(
                spreadsheetId=spreadsheet_id,
                ranges=[qualified_range(title, f'{start + 1}:{end}')],
                includeGridData=True,
                fields=fields,
            ).execute()
            sheets = result.get('sheets', [])
            data_blocks = sheets[0].get('data', []) if sheets else []
            if not data_blocks:
                continue
            block = data_blocks[0]
            block_start_row = int(block.get('startRow') or start)
            block_start_col = int(block.get('startColumn') or 0)
            for r_offset, row in enumerate(block.get('rowData', [])):
                abs_r = block_start_row + r_offset
                out_row = raw_by_row.setdefault(abs_r, [])
                for c_offset, cell in enumerate(row.get('values', [])):
                    abs_c = block_start_col + c_offset
                    while len(out_row) <= abs_c:
                        out_row.append(None)
                    rule = cell.get('dataValidation')
                    out_row[abs_c] = rule if isinstance(rule, dict) and rule else None
                    if isinstance(rule, dict) and rule:
                        max_r = max(max_r, abs_r)
                        max_c = max(max_c, abs_c)
                        min_r = abs_r if min_r is None else min(min_r, abs_r)
                        min_c = abs_c if min_c is None else min(min_c, abs_c)

        if max_r < 0 or min_r is None or min_c is None:
            return {'sheet_id': sheet_id, 'title': title, **compact_validations([], max_ranges=max_ranges)}

        trimmed = [
            [raw_by_row.get(r, [])[c] if c < len(raw_by_row.get(r, [])) else None for c in range(min_c, max_c + 1)]
            for r in range(min_r, max_r + 1)
        ]
        compressed = compact_validations(trimmed, max_ranges=max_ranges)
        if min_r or min_c:
            compressed = shift_region_a1s(compressed, row_offset=min_r, col_offset=min_c)
        return {'sheet_id': sheet_id, 'title': title, **compressed}

    # =========================================================================
    # Conditional Formatting
    # =========================================================================

    def set_conditional_formats(self, spreadsheet_id: str, sheet: str | int, rules: list[dict]) -> dict:
        """Replace all conditional format rules on a sheet; `rules=[]` clears them.

        Rule ``ranges`` may be A1 strings or GridRange dicts. Colors may be hex
        (``"#RRGGBB"``) or raw {red, green, blue} floats, and a ``themeColor``
        may use the ``"theme:NAME"`` form — the shapes
        ``list_conditional_formats`` returns are accepted back verbatim.
        """
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,conditionalFormats)')
        props = entry.get('properties', {})
        sheet_id, title = props.get('sheetId'), props.get('title')
        existing = entry.get('conditionalFormats', [])
        requests = build_conditional_format_replace_requests(sheet_id, rules, existing_rule_count=len(existing))
        if requests:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'rule_count': len(rules)}

    def list_conditional_formats(self, spreadsheet_id: str, sheet: str | int) -> dict:
        """List conditional format rules currently applied to a sheet.

        Rule format colors (e.g. `booleanRule.format.backgroundColor`) are
        rewritten to hex/theme tokens, matching `get_format_regions`. Nested
        GridRange dicts under ``ranges`` are emitted as A1 strings.
        """
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,conditionalFormats)')
        props = entry.get('properties', {})
        return {
            'sheet_id': props.get('sheetId'),
            'title': props.get('title'),
            'rules': rewrite_grid_ranges_in_obj(rewrite_colors_in_obj(entry.get('conditionalFormats', []))),
        }

    # =========================================================================
    # Protection
    # =========================================================================

    def protect_sheet(
        self, spreadsheet_id: str, sheet: str | int, protected: bool, editable_ranges: list[str] | None = None
    ) -> dict:
        """Protect (or, with `protected=False`, unprotect) a whole sheet.

        `editable_ranges` (A1 strings) stay editable when `protected=True`.
        `protected=False` clears any existing protections on the sheet
        (set-with-empty convention) regardless of `editable_ranges`.
        """
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,protectedRanges)')
        props = entry.get('properties', {})
        sheet_id, title = props.get('sheetId'), props.get('title')
        existing_ids = [pr['protectedRangeId'] for pr in entry.get('protectedRanges', [])]
        grids = [self._grid_for(sheet_id, range_a1) for range_a1 in (editable_ranges or [])]
        requests = build_protect_sheet_requests(sheet_id, protected, grids, existing_ids)
        if requests:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'protected': protected}

    def list_protections(self, spreadsheet_id: str, sheet: str | int) -> dict:
        """List protected ranges on a sheet.

        Nested GridRange dicts under ``range`` and ``unprotectedRanges`` are
        emitted as A1 strings.
        """
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,protectedRanges)')
        props = entry.get('properties', {})
        return {
            'sheet_id': props.get('sheetId'),
            'title': props.get('title'),
            'protections': rewrite_grid_ranges_in_obj(entry.get('protectedRanges', [])),
        }

    # =========================================================================
    # Tabs (move / hide)
    # =========================================================================

    def move_sheet(self, spreadsheet_id: str, sheet: str | int, index: int) -> dict:
        """Move a sheet tab to a new zero-based index."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = build_move_sheet_request(sheet_id, index)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'index': index}

    def set_sheet_hidden(self, spreadsheet_id: str, sheet: str | int, hidden: bool) -> dict:
        """Hide or show a sheet tab."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = build_hide_sheet_request(sheet_id, hidden)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'hidden': hidden}

    # =========================================================================
    # Row Height / Auto-Resize
    # =========================================================================

    def set_row_height(
        self, spreadsheet_id: str, sheet: str | int, start_row: int, end_row: int, height_px: int
    ) -> dict:
        """Set pixel row height for rows `[start_row, end_row)`."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = build_row_height_request(sheet_id, start_row, end_row, height_px)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def auto_resize_dimensions(
        self, spreadsheet_id: str, sheet: str | int, dimension: str, start_index: int, end_index: int
    ) -> dict:
        """Auto-resize `ROWS` or `COLUMNS` in `[start_index, end_index)` to fit content."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = build_auto_resize_request(sheet_id, dimension, start_index, end_index)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    # =========================================================================
    # Freeze Panes
    # =========================================================================

    def freeze_panes(self, spreadsheet_id: str, sheet: str | int, rows: int = 0, cols: int = 0) -> dict:
        """Set frozen row/column counts for a sheet; `rows=cols=0` clears freeze."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = build_freeze_request(sheet_id, rows, cols)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'frozen_rows': rows, 'frozen_columns': cols}

    def get_freeze_panes(self, spreadsheet_id: str, sheet: str | int) -> dict:
        """Return the current frozen row/column counts for a sheet."""
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets.properties')
        props = entry.get('properties', {})
        grid_props = props.get('gridProperties', {})
        return {
            'sheet_id': props.get('sheetId'),
            'title': props.get('title'),
            'frozen_rows': grid_props.get('frozenRowCount', 0),
            'frozen_columns': grid_props.get('frozenColumnCount', 0),
        }

    # =========================================================================
    # Dimension Groups
    # =========================================================================

    def _raw_dimension_groups_for_sheet(
        self, spreadsheet_id: str, sheet: str | int
    ) -> tuple[int, str, list[dict], list[dict]]:
        """Fetch sheet properties plus rowGroups/columnGroups for one sheet."""
        entry = self._get_sheet_snapshot(spreadsheet_id, sheet, fields='sheets(properties,rowGroups,columnGroups)')
        props = entry.get('properties', {})
        return (
            props.get('sheetId'),
            props.get('title'),
            entry.get('rowGroups', []),
            entry.get('columnGroups', []),
        )

    def list_dimension_groups(self, spreadsheet_id: str, sheet: str | int, dimension: str | None = None) -> dict:
        """List normalized dimension groups for a sheet (optional ROWS/COLUMNS filter)."""
        sheet_id, title, rows, cols = self._raw_dimension_groups_for_sheet(spreadsheet_id, sheet)
        return {
            'sheet_id': sheet_id,
            'title': title,
            'groups': _normalize_dimension_groups(rows, cols, dimension),
        }

    def group_dimensions(self, spreadsheet_id: str, sheet: str | int, dimension: str, range_a1: str) -> dict:
        """Create a dimension group over an open A1 span."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        dim_range = parse_a1_dimension_range(range_a1, sheet_id, dimension)
        req = build_add_dimension_group_request(dim_range)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [req]}).execute()
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'dimension': dim_range.dimension,
            'range_a1': range_a1,
        }

    def ungroup_dimensions(self, spreadsheet_id: str, sheet: str | int, dimension: str, range_a1: str) -> dict:
        """Delete a dimension group over an open A1 span (decrements depth in range)."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        dim_range = parse_a1_dimension_range(range_a1, sheet_id, dimension)
        req = build_delete_dimension_group_request(dim_range)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [req]}).execute()
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'dimension': dim_range.dimension,
            'range_a1': range_a1,
        }

    def set_dimension_group_collapsed(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        dimension: str,
        range_a1: str,
        depth: int,
        collapsed: bool,
    ) -> dict:
        """Collapse or expand a group identified by dimension, range, and depth."""
        sheet_id, title, rows, cols = self._raw_dimension_groups_for_sheet(spreadsheet_id, sheet)
        dim_range = parse_a1_dimension_range(range_a1, sheet_id, dimension)
        raw = rows if dim_range.dimension == 'ROWS' else cols
        match = None
        for g in raw:
            rng = g.get('range', {})
            if (
                int(rng.get('startIndex', -1)) == dim_range.start_index
                and int(rng.get('endIndex', -1)) == dim_range.end_index
                and int(g.get('depth', -1)) == depth
            ):
                match = g
                break
        if match is None:
            raise ValueError(f'group_not_found:{dimension}:{range_a1}:depth={depth}')
        req = build_update_dimension_group_request(dim_range, depth, collapsed)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [req]}).execute()
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'dimension': dim_range.dimension,
            'range_a1': range_a1,
            'depth': depth,
            'collapsed': collapsed,
        }

    def clear_dimension_groups(self, spreadsheet_id: str, sheet: str | int, dimension: str | None = None) -> dict:
        """Delete all groups on a sheet; optional dimension limits to ROWS or COLUMNS."""
        sheet_id, title, rows, cols = self._raw_dimension_groups_for_sheet(spreadsheet_id, sheet)
        wanted = dimension.upper() if dimension else None
        if wanted is not None and wanted not in {'ROWS', 'COLUMNS'}:
            raise ValueError(f'invalid_dimension:{dimension}')
        raw: list[dict] = []
        if wanted in (None, 'ROWS'):
            raw.extend(rows)
        if wanted in (None, 'COLUMNS'):
            raw.extend(cols)
        reqs = build_clear_dimension_group_requests(raw)
        if reqs:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': reqs}).execute()
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'cleared': len(reqs),
            'dimension': wanted,
        }

    # =========================================================================
    # Notes
    # =========================================================================

    def set_note(self, spreadsheet_id: str, sheet: str | int, range_a1: str, note: str) -> dict:
        """Set a cell note over a range; an empty string clears it (set-with-empty)."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        grid = self._grid_for(sheet_id, range_a1)
        request = build_note_request(grid, note)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'range': range_a1, 'cleared': note == ''}

    def read_notes(self, spreadsheet_id: str, sheet: str | int, range_a1: str | None = None) -> dict:
        """Read notes for a range (or the whole sheet) as a 2D grid aligned to rows/cols."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        range_notation = qualified_range(title, range_a1)
        notes = self._read_grid_field(spreadsheet_id, range_notation, 'note')
        return {'sheet_id': sheet_id, 'title': title, 'range': range_a1, 'notes': notes}

    # =========================================================================
    # Filters
    # =========================================================================

    def set_basic_filter(self, spreadsheet_id: str, sheet: str | int, range_a1: str | None) -> dict:
        """Set (or, with `range_a1=None`, clear) the basic filter on a sheet."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        grid = self._grid_for(sheet_id, range_a1) if range_a1 else None
        request = build_basic_filter_request(sheet_id, grid)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'cleared': range_a1 is None}

    def set_filter_view(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        view_title: str,
        range_a1: str,
        filter_view_id: int | None = None,
    ) -> dict:
        """Create a filter view, or update it in place when `filter_view_id` is given."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        grid = self._grid_for(sheet_id, range_a1)
        filter_view: dict[str, Any] = {'title': view_title, 'range': grid.to_api()}
        if filter_view_id is not None:
            filter_view['filterViewId'] = filter_view_id
            request = {'updateFilterView': {'filter': filter_view, 'fields': 'title,range'}}
        else:
            request = {'addFilterView': {'filter': filter_view}}
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        reply = result.get('replies', [{}])[0]
        new_id = reply.get('addFilterView', {}).get('filter', {}).get('filterViewId', filter_view_id)
        return {
            'success': True,
            'sheet_id': sheet_id,
            'title': title,
            'filter_view_id': new_id,
            'view_title': view_title,
        }

    def delete_filter_view(self, spreadsheet_id: str, filter_view_id: int) -> dict:
        """Delete a filter view by id."""
        request = {'deleteFilterView': {'filterId': filter_view_id}}
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'filter_view_id': filter_view_id}

    # =========================================================================
    # Copy / Paste
    # =========================================================================

    def copy_paste(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        source_range: str,
        destination_range: str,
        paste_type: str = 'PASTE_FORMAT',
    ) -> dict:
        """Copy formatting (or full `paste_type`) from one range to another on the same sheet."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        source = self._grid_for(sheet_id, source_range)
        destination = self._grid_for(sheet_id, destination_range)
        request = build_copy_paste_request(source, destination, paste_type)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'paste_type': paste_type}

    def _build_move_range_request(
        self,
        sheet_id: int,
        source: str,
        destination: str | None,
        destination_index: int | None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Classify/resolve a move and return (mode, request, reply fields).

        Reply fields include `source` plus either `destination_index` (rows/cols)
        or normalized `destination` A1 (cells).
        """
        mode, payload = classify_move_source(source, sheet_id)
        resolved = resolve_move_destination(mode, destination=destination, destination_index=destination_index)
        if mode in {'columns', 'rows'}:
            if not isinstance(resolved, int) or not isinstance(payload, DimensionRange):
                raise ValueError('invalid_move_destination:internal')
            request = build_move_dimension_request(payload, resolved)
            return mode, request, {'source': source, 'destination_index': resolved}
        if not isinstance(resolved, tuple) or not isinstance(payload, GridRange):
            raise ValueError('invalid_move_destination:internal')
        row_index, column_index = resolved
        request = build_cut_paste_request(payload, row_index=row_index, column_index=column_index)
        dest_a1 = format_grid_range_a1(GridRange(sheet_id, row_index, row_index + 1, column_index, column_index + 1))
        return 'cells', request, {'source': source, 'destination': dest_a1}

    def move_range(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        source: str,
        destination: str | None = None,
        destination_index: int | None = None,
    ) -> dict:
        """Move a same-sheet range via cutPaste (cells) or moveDimension (rows/cols).

        Open A1 spans (`B:D`, `5:10`) relocate whole columns/rows. Closed ranges
        (`B2:D10`) are full-cut to a top-left cell. Exactly one of `destination`
        or `destination_index` is required (see `resolve_move_destination`).
        Cell cuts use PASTE_NORMAL (values/formulas/formats/merges); whole
        row/column moves preserve structural content via moveDimension.
        """
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        mode, request, fields = self._build_move_range_request(sheet_id, source, destination, destination_index)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'mode': mode, **fields}

    # =========================================================================
    # Sheet Snapshot + Multi-Op Batching
    # =========================================================================

    def _compact_sheet_meta_from_entry(self, entry: dict) -> dict:
        """Build compact sheet snapshot for read envelopes (size, freeze, groups).

        Extracts id, title, allocated dimensions, freeze counts, and normalized
        dimension groups from one Sheets API sheet entry (properties + rowGroups/
        columnGroups). Used by soft-cap reads to attach sheet context without a
        separate metadata fetch.
        """
        props = entry.get('properties', {})
        grid_props = props.get('gridProperties', {})
        return {
            'sheet_id': props.get('sheetId'),
            'title': props.get('title'),
            'row_count': grid_props.get('rowCount', 0),
            'column_count': grid_props.get('columnCount', 0),
            'frozen_rows': grid_props.get('frozenRowCount', 0),
            'frozen_columns': grid_props.get('frozenColumnCount', 0),
            'groups': _normalize_dimension_groups(entry.get('rowGroups', []), entry.get('columnGroups', [])),
        }

    def get_sheet_state(self, spreadsheet_id: str, sheet: str | int, include: list[str] | None = None) -> dict:
        """Return a snapshot of one sheet's state, selected by `include` flags.

        `include` may contain any of: freeze, hidden, filter, protections,
        conditional_formats, named_ranges, groups, validations. Defaults to all
        except `validations`, which needs an extra `includeGridData` call.

        Allocated ``row_count`` / ``column_count`` from ``gridProperties`` are
        always included regardless of ``include``.
        """
        wanted = (
            set(include)
            if include
            else {'freeze', 'hidden', 'filter', 'protections', 'conditional_formats', 'named_ranges', 'groups'}
        )
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            fields='sheets(properties,protectedRanges,conditionalFormats,basicFilter,rowGroups,columnGroups),namedRanges',
        ).execute()
        sheets_meta = [
            {'sheet_id': s.get('properties', {}).get('sheetId'), 'title': s.get('properties', {}).get('title')}
            for s in result.get('sheets', [])
        ]
        sheet_id = resolve_sheet_id(sheets_meta, sheet)
        entry = next(s for s in result.get('sheets', []) if s.get('properties', {}).get('sheetId') == sheet_id)
        props = entry.get('properties', {})
        grid_props = props.get('gridProperties', {})
        state: dict[str, Any] = {'sheet_id': sheet_id, 'title': props.get('title')}
        state['row_count'] = grid_props.get('rowCount', 0)
        state['column_count'] = grid_props.get('columnCount', 0)
        if 'freeze' in wanted:
            state['frozen_rows'] = grid_props.get('frozenRowCount', 0)
            state['frozen_columns'] = grid_props.get('frozenColumnCount', 0)
        if 'hidden' in wanted:
            state['hidden'] = props.get('hidden', False)
        if 'filter' in wanted:
            basic_filter = entry.get('basicFilter')
            state['basic_filter'] = rewrite_grid_ranges_in_obj(basic_filter) if basic_filter else basic_filter
        if 'protections' in wanted:
            state['protections'] = rewrite_grid_ranges_in_obj(entry.get('protectedRanges', []))
        if 'conditional_formats' in wanted:
            state['conditional_formats'] = rewrite_grid_ranges_in_obj(
                rewrite_colors_in_obj(entry.get('conditionalFormats', []))
            )
        if 'named_ranges' in wanted:
            filtered = [nr for nr in result.get('namedRanges', []) if nr.get('range', {}).get('sheetId') == sheet_id]
            state['named_ranges'] = rewrite_grid_ranges_in_obj(filtered)
        if 'groups' in wanted:
            state['groups'] = _normalize_dimension_groups(entry.get('rowGroups', []), entry.get('columnGroups', []))
        if 'validations' in wanted:
            compacted = self.list_data_validations(spreadsheet_id, sheet_id)
            state['validations'] = {
                key: compacted[key]
                for key in ('sections', 'range_count', 'truncated', 'ranges_omitted')
                if key in compacted
            }
        return state

    def _build_op_requests(self, spreadsheet_id: str, entry: dict, index: int | None = None) -> list[dict]:
        """Dispatch one typed op dict (`batch_requests` element) to the matching ops.py builder(s).

        The selector key is `op`; `type` is accepted as an alias because that is
        the word the Sheets API vocabulary suggests for a request kind. Required
        fields are read through `_entry_field`, so each op also answers to the
        parameter names of the focused tool it mirrors (`source_range` for
        `source`, `range_a1` for `range`, …) and reports a missing field as
        `invalid_input` naming the op.

        Args:
            index: position in the `batch_requests` op list, used to point at
                the offending entry in failure messages.

        Raises:
            ValueError: with `unknown_op:<op>` for unrecognized op types,
                `unknown_op:missing "op" (or "type") key` when neither selector
                is set, and `invalid_input:` for a missing required field.
        """
        # `or` rather than a dict default so an explicit null/empty `op` still
        # falls back to `type` instead of failing as a missing selector.
        op = entry.get('op') or entry.get('type')
        if op is None:
            raise ValueError('unknown_op:missing "op" (or "type") key')
        context = f'op={op}' if index is None else f'ops[{index}] op={op}'
        if op == 'format':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            grid = self._grid_for(sheet_id, _entry_field(entry, context, *_RANGE_KEYS))
            return build_format_requests(grid, _entry_field(entry, context, 'format'))
        if op == 'validation':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            grid = self._grid_for(sheet_id, _entry_field(entry, context, *_RANGE_KEYS))
            return [build_data_validation_request(grid, entry.get('rule'))]
        if op == 'conditional_format':
            snapshot = self._get_sheet_snapshot(
                spreadsheet_id,
                _entry_field(entry, context, *_SHEET_KEYS),
                fields='sheets(properties,conditionalFormats)',
            )
            sheet_id = snapshot.get('properties', {}).get('sheetId')
            existing = snapshot.get('conditionalFormats', [])
            return build_conditional_format_replace_requests(sheet_id, entry.get('rules', []), len(existing))
        if op == 'protect':
            snapshot = self._get_sheet_snapshot(
                spreadsheet_id,
                _entry_field(entry, context, *_SHEET_KEYS),
                fields='sheets(properties,protectedRanges)',
            )
            sheet_id = snapshot.get('properties', {}).get('sheetId')
            existing_ids = [pr['protectedRangeId'] for pr in snapshot.get('protectedRanges', [])]
            grids = [self._grid_for(sheet_id, range_a1) for range_a1 in entry.get('editable_ranges', [])]
            return build_protect_sheet_requests(sheet_id, entry.get('protected', True), grids, existing_ids)
        if op == 'freeze':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            return [build_freeze_request(sheet_id, entry.get('rows', 0), entry.get('cols', 0))]
        if op == 'move_sheet':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            return [build_move_sheet_request(sheet_id, _entry_field(entry, context, 'index'))]
        if op == 'hide':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            return [build_hide_sheet_request(sheet_id, entry.get('hidden', True))]
        if op == 'row_height':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            return [
                build_row_height_request(
                    sheet_id,
                    _entry_field(entry, context, 'start_row'),
                    _entry_field(entry, context, 'end_row'),
                    _entry_field(entry, context, 'height_px'),
                )
            ]
        if op == 'auto_resize':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            return [
                build_auto_resize_request(
                    sheet_id,
                    _entry_field(entry, context, 'dimension'),
                    _entry_field(entry, context, 'start_index'),
                    _entry_field(entry, context, 'end_index'),
                )
            ]
        if op == 'named_range':
            action = entry.get('action', 'add')
            if action == 'delete':
                return build_named_range_requests('delete', named_range_id=entry.get('named_range_id'))
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            grid = self._grid_for(sheet_id, _entry_field(entry, context, *_RANGE_KEYS))
            return build_named_range_requests(
                action, name=entry.get('name'), grid=grid, named_range_id=entry.get('named_range_id')
            )
        if op == 'note':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            grid = self._grid_for(sheet_id, _entry_field(entry, context, *_RANGE_KEYS))
            return [build_note_request(grid, entry.get('note', ''))]
        if op == 'basic_filter':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            range_a1 = _optional_entry_field(entry, context, *_RANGE_KEYS)
            grid = self._grid_for(sheet_id, range_a1) if range_a1 else None
            return [build_basic_filter_request(sheet_id, grid)]
        if op == 'copy_paste':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            source = self._grid_for(sheet_id, _entry_field(entry, context, *_SOURCE_KEYS))
            destination = self._grid_for(sheet_id, _entry_field(entry, context, *_DESTINATION_KEYS))
            return [build_copy_paste_request(source, destination, entry.get('paste_type', 'PASTE_FORMAT'))]
        if op == 'move_range':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
            _mode, request, _fields = self._build_move_range_request(
                sheet_id,
                _entry_field(entry, context, *_SOURCE_KEYS),
                _optional_entry_field(entry, context, *_DESTINATION_KEYS),
                entry.get('destination_index'),
            )
            return [request]
        if op == 'dimension_group':
            action = entry.get('action')
            if action == 'add':
                sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
                dim_range = parse_a1_dimension_range(
                    _entry_field(entry, context, *_RANGE_KEYS), sheet_id, _entry_field(entry, context, 'dimension')
                )
                return [build_add_dimension_group_request(dim_range)]
            if action == 'delete':
                sheet_id, _title = self.resolve_sheet(spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS))
                dim_range = parse_a1_dimension_range(
                    _entry_field(entry, context, *_RANGE_KEYS), sheet_id, _entry_field(entry, context, 'dimension')
                )
                return [build_delete_dimension_group_request(dim_range)]
            if action == 'collapse':
                sheet_id, _title, rows, cols = self._raw_dimension_groups_for_sheet(
                    spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS)
                )
                range_a1 = _entry_field(entry, context, *_RANGE_KEYS)
                dimension = _entry_field(entry, context, 'dimension')
                dim_range = parse_a1_dimension_range(range_a1, sheet_id, dimension)
                depth = int(_entry_field(entry, context, 'depth'))
                collapsed = bool(entry.get('collapsed', True))
                raw = rows if dim_range.dimension == 'ROWS' else cols
                if not any(
                    int(g.get('range', {}).get('startIndex', -1)) == dim_range.start_index
                    and int(g.get('range', {}).get('endIndex', -1)) == dim_range.end_index
                    and int(g.get('depth', -1)) == depth
                    for g in raw
                ):
                    # Echo the caller's own strings, as set_dimension_group_collapsed does.
                    raise ValueError(f'group_not_found:{dimension}:{range_a1}:depth={depth}')
                return [build_update_dimension_group_request(dim_range, depth, collapsed)]
            if action == 'clear':
                _sheet_id, _title, rows, cols = self._raw_dimension_groups_for_sheet(
                    spreadsheet_id, _entry_field(entry, context, *_SHEET_KEYS)
                )
                wanted = entry.get('dimension')
                wanted_u = wanted.upper() if wanted else None
                # Match clear_dimension_groups: reject typos like "ROW" instead of
                # silently treating unknown values as "clear nothing".
                if wanted_u is not None and wanted_u not in {'ROWS', 'COLUMNS'}:
                    raise ValueError(f'invalid_dimension:{wanted}')
                raw: list[dict] = []
                if wanted_u in (None, 'ROWS'):
                    raw.extend(rows)
                if wanted_u in (None, 'COLUMNS'):
                    raw.extend(cols)
                return build_clear_dimension_group_requests(raw)
            raise ValueError(f'unknown_op:dimension_group:{action}')
        raise ValueError(f'unknown_op:{op}')

    def batch_requests(self, spreadsheet_id: str, ops: list[dict]) -> dict:
        """Run a list of typed workbook ops in a single spreadsheets.batchUpdate.

        Each op is a dict with an `op` key (or `type`) selecting a builder:
        `format`, `validation`, `conditional_format`, `protect`, `freeze`,
        `move_sheet`, `hide`, `row_height`, `auto_resize`, `named_range`,
        `note`, `basic_filter`, `copy_paste`, `move_range`, or `dimension_group`. Sheet
        references (`sheet`) accept a title or numeric id and are resolved
        per-op. Each op also accepts the parameter names of the tool it mirrors
        (see `_entry_field`).

        Raises:
            ValueError: with `unknown_op:<op>` for unrecognized op types, and
                `invalid_input:ops[i] op=… missing required field: …` for an
                entry that omits a field the op needs.
        """
        requests: list[dict] = []
        for index, op_entry in enumerate(ops):
            requests.extend(self._build_op_requests(spreadsheet_id, op_entry, index))
        if not requests:
            return {'success': True, 'request_count': 0}
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        return {'success': True, 'request_count': len(requests), 'replies': result.get('replies', [])}

    def set_column_width(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        start_col: int,
        end_col: int,
        width: int,
    ) -> dict:
        """Set column width on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'updateDimensionProperties': {
                        'range': {
                            'sheetId': sheet_id,
                            'dimension': 'COLUMNS',
                            'startIndex': start_col,
                            'endIndex': end_col,
                        },
                        'properties': {'pixelSize': width},
                        'fields': 'pixelSize',
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def merge_cells(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        start_row: int,
        end_row: int,
        start_col: int,
        end_col: int,
        merge_type: str = 'MERGE_ALL',
    ) -> dict:
        """Merge cells on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'mergeCells': {
                        'range': {
                            'sheetId': sheet_id,
                            'startRowIndex': start_row,
                            'endRowIndex': end_row,
                            'startColumnIndex': start_col,
                            'endColumnIndex': end_col,
                        },
                        'mergeType': merge_type,
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    # =========================================================================
    # Charts
    # =========================================================================

    def _parse_a1_range(self, a1_range: str) -> tuple[str | None, int, int, int, int]:
        """Parse A1 notation range into components.

        Args:
            a1_range: A1 notation like "Sheet1!A1:F10" or "A1:D5"

        Returns:
            Tuple of (sheet_name, start_row, end_row, start_col, end_col)
            All indices are 0-based.
        """
        import re

        # Remove sheet name if present
        sheet_name = None
        if '!' in a1_range:
            sheet_name, a1_range = a1_range.rsplit('!', 1)
            sheet_name = sheet_name.strip("'\"")

        # Parse range like A1:F10 or A:F or 1:10
        match = re.match(r'([A-Z]*)(\d*):?([A-Z]*)(\d*)', a1_range.upper())
        if not match:
            return sheet_name, 0, 100, 0, 1

        start_col_str, start_row_str, end_col_str, end_row_str = match.groups()

        def col_to_index(col: str) -> int:
            """Convert column letter to 0-based index (A=0, B=1, Z=25, AA=26)."""
            if not col:
                return 0
            result = 0
            for char in col:
                result = result * 26 + (ord(char) - ord('A') + 1)
            return result - 1

        start_col = col_to_index(start_col_str) if start_col_str else 0
        end_col = col_to_index(end_col_str) + 1 if end_col_str else start_col + 1
        start_row = int(start_row_str) - 1 if start_row_str else 0
        end_row = int(end_row_str) if end_row_str else start_row + 100

        return sheet_name, start_row, end_row, start_col, end_col

    @staticmethod
    def _require_named_pivot_sheet(sheet: str | int) -> None:
        """Reject blank sheet on single-pivot tools; list_pivots keeps scan-all semantics."""
        if sheet == '':
            raise ValueError('sheet_not_found:')

    def _load_pivot_sheets(
        self,
        spreadsheet_id: str,
        sheet: str | int | None,
    ) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """Fetch sheet properties for pivot list/get (no includeGridData).

        When ``sheet`` is omitted or ``""``, returns every tab in API order.
        Otherwise resolves one tab by title or numeric id.
        """
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            fields='sheets.properties',
        ).execute()
        sheets = list(result.get('sheets', []))
        titles_by_id: dict[int, str] = {}
        sheets_meta: list[dict[str, Any]] = []
        for entry in sheets:
            props = entry.get('properties', {})
            sheet_id = props.get('sheetId')
            title = props.get('title')
            if sheet_id is None or title is None:
                continue
            sid = int(sheet_id)
            titles_by_id[sid] = str(title)
            sheets_meta.append({'sheet_id': sid, 'title': str(title)})
        if sheet is None or sheet == '':
            return sheets, titles_by_id
        wanted_id = resolve_sheet_id(sheets_meta, sheet)
        filtered = [entry for entry in sheets if entry.get('properties', {}).get('sheetId') == wanted_id]
        return filtered, titles_by_id

    def _pivot_blocks(
        self,
        spreadsheet_id: str,
        title: str,
        start_row: int,
        end_row: int,
    ) -> list[dict[str, Any]]:
        """Fetch one allocated row page of grid data blocks for pivot scanning."""
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            ranges=[qualified_range(title, f'{start_row + 1}:{end_row}')],
            includeGridData=True,
            fields=_PIVOT_GRID_FIELDS,
        ).execute()
        sheets = result.get('sheets', [])
        if not sheets:
            return []
        return list(sheets[0].get('data', []) or [])

    def list_pivots(self, spreadsheet_id: str, sheet: str | int | None = None) -> list[dict]:
        """List pivot tables on one tab or on every non-empty tab."""
        sheets, titles_by_id = self._load_pivot_sheets(spreadsheet_id, sheet)
        entries: list[dict[str, Any]] = []
        for sheet_entry in sheets:
            props = sheet_entry.get('properties', {})
            sheet_id = int(props['sheetId'])
            title = str(props['title'])
            grid_props = props.get('gridProperties', {})
            row_count = int(grid_props.get('rowCount') or 0)
            column_count = int(grid_props.get('columnCount') or 0)
            if row_count < 1 or column_count < 1:
                continue
            page_rows = max(1, DEFAULT_MAX_CELLS // column_count)
            for start in range(0, row_count, page_rows):
                end = min(start + page_rows, row_count)
                for block in self._pivot_blocks(spreadsheet_id, title, start, end):
                    for row_index, column_index, pivot_table in pivot_helpers.iter_pivot_cells(block):
                        anchor = pivot_helpers.anchor_a1(row_index, column_index)
                        document = pivot_helpers.normalize_pivot(pivot_table, titles_by_id=titles_by_id)
                        entries.append(pivot_helpers.list_entry(sheet_id, title, anchor, document))
        return entries

    def _sheets_meta_list(self, titles_by_id: dict[int, str]) -> list[dict[str, Any]]:
        """Build list_sheets-style dicts for pivot source resolution."""
        return [{'sheet_id': sid, 'title': title} for sid, title in titles_by_id.items()]

    def _read_anchor_pivot_table(self, spreadsheet_id: str, title: str, canonical: str) -> dict[str, Any] | None:
        """Return the pivotTable at one anchor cell, or None when the cell is empty."""
        result = self.spreadsheets.get(
            spreadsheetId=spreadsheet_id,
            ranges=[qualified_range(title, canonical)],
            includeGridData=True,
            fields=_PIVOT_GRID_FIELDS,
        ).execute()
        for sheet_data in result.get('sheets', []):
            for block in sheet_data.get('data', []) or []:
                for _row, _col, found in pivot_helpers.iter_pivot_cells(block):
                    return found
        return None

    def _pivot_get_document(
        self,
        pivot_table: dict[str, Any],
        *,
        sheet_id: int,
        title: str,
        anchor: str,
        titles_by_id: dict[int, str],
    ) -> dict[str, Any]:
        """Normalize one pivotTable with sheet envelope and deep-copied raw."""
        document = pivot_helpers.normalize_pivot(pivot_table, titles_by_id=titles_by_id)
        return {
            **document,
            'sheet_id': sheet_id,
            'title': title,
            'anchor': anchor,
            'raw': copy.deepcopy(pivot_table),
        }

    def _pivot_body_from_get_document(self, document: dict[str, Any]) -> dict[str, Any]:
        """Strip get_pivot envelope keys, keeping a normalized grid body."""
        return {
            key: document[key]
            for key in (
                'source_kind',
                'source_range',
                'value_layout',
                'rows',
                'columns',
                'values',
                'filters',
                'data_source_id',
                'data_execution_status',
            )
            if key in document
        }

    def get_pivot(self, spreadsheet_id: str, sheet: str | int, anchor: str) -> dict:
        """Read one pivot anchor cell and return the normalized document plus raw."""
        self._require_named_pivot_sheet(sheet)
        _row_index, _column_index, canonical = pivot_helpers.parse_anchor(anchor)
        sheets, titles_by_id = self._load_pivot_sheets(spreadsheet_id, sheet)
        if not sheets:
            raise ValueError(f'sheet_not_found:{sheet}')
        props = sheets[0].get('properties', {})
        sheet_id = int(props['sheetId'])
        title = str(props['title'])
        pivot_table = self._read_anchor_pivot_table(spreadsheet_id, title, canonical)
        if pivot_table is None:
            raise ValueError(f'not_found:pivot {title}!{canonical}')
        return self._pivot_get_document(
            pivot_table,
            sheet_id=sheet_id,
            title=title,
            anchor=canonical,
            titles_by_id=titles_by_id,
        )

    def create_pivot(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        anchor: str,
        *,
        source_range: str,
        rows: list | None = None,
        columns: list | None = None,
        values: list | None = None,
        value_layout: str | None = None,
        filters: list | None = None,
    ) -> dict:
        """Create a grid pivot at one anchor cell."""
        self._require_named_pivot_sheet(sheet)
        _row_index, column_index, canonical = pivot_helpers.parse_anchor(anchor)
        row_index = _row_index
        document: dict[str, Any] = {'source_range': source_range}
        if rows is not None:
            document['rows'] = rows
        if columns is not None:
            document['columns'] = columns
        if values is not None:
            document['values'] = values
        if value_layout is not None:
            document['value_layout'] = value_layout
        if filters is not None:
            document['filters'] = filters
        pivot_helpers.validate_grid_document(document, creating=True)
        sheets, titles_by_id = self._load_pivot_sheets(spreadsheet_id, sheet)
        if not sheets:
            raise ValueError(f'sheet_not_found:{sheet}')
        props = sheets[0].get('properties', {})
        sheet_id = int(props['sheetId'])
        title = str(props['title'])
        sheets_meta = self._sheets_meta_list(titles_by_id)
        pivot_table = pivot_helpers.build_pivot_table(
            document,
            sheets=sheets_meta,
            anchor_sheet_id=sheet_id,
        )
        if self._read_anchor_pivot_table(spreadsheet_id, title, canonical) is not None:
            raise ValueError(f'anchor_occupied:{title}!{canonical}')
        request = pivot_helpers.pivot_write_request(sheet_id, row_index, column_index, pivot_table)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        reread = self._read_anchor_pivot_table(spreadsheet_id, title, canonical)
        if reread is None:
            raise deadline.ConfirmUnread('confirm_unread:stage=pivot_reread')
        return self._pivot_get_document(
            reread,
            sheet_id=sheet_id,
            title=title,
            anchor=canonical,
            titles_by_id=titles_by_id,
        )

    def update_pivot(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        anchor: str,
        *,
        source_range: str | None = None,
        rows: list | None = None,
        columns: list | None = None,
        values: list | None = None,
        value_layout: str | None = None,
        filter_patch: dict | str | None = None,
        destination_anchor: str | None = None,
        destination_sheet: str | int | None = None,
    ) -> dict:
        """Merge a patch into the current pivot and write it in one batch."""
        self._require_named_pivot_sheet(sheet)
        if destination_sheet is not None and destination_anchor is None:
            raise ValueError('invalid_input:destination_sheet')
        current = self.get_pivot(spreadsheet_id, sheet, anchor)
        if current.get('source_kind') == 'data_source':
            raise ValueError('unsupported_pivot:data_source')
        patch: dict[str, Any] = {}
        if source_range is not None:
            patch['source_range'] = source_range
        if rows is not None:
            patch['rows'] = rows
        if columns is not None:
            patch['columns'] = columns
        if values is not None:
            patch['values'] = values
        if value_layout is not None:
            patch['value_layout'] = value_layout
        if filter_patch is not None:
            patch['filter'] = filter_patch
        if not patch and destination_anchor is None:
            raise ValueError('invalid_input:update')
        body = self._pivot_body_from_get_document(current)
        if patch:
            cleaned = pivot_helpers.merge_pivot_update(body, patch)
        else:
            cleaned = pivot_helpers.validate_grid_document(body, creating=False)
        anchor_sheet_id = int(current['sheet_id'])
        title = str(current['title'])
        canonical = str(current['anchor'])
        _sheets, titles_by_id = self._load_pivot_sheets(spreadsheet_id, None)
        sheets_meta = self._sheets_meta_list(titles_by_id)
        if destination_sheet is None:
            dest_sheet_id: int | None = None
        else:
            dest_sheet_id = resolve_sheet_id(sheets_meta, destination_sheet)
        dest_anchor_text = destination_anchor if destination_anchor is not None else canonical
        _dest_row, _dest_col, dest_a1 = pivot_helpers.parse_anchor(dest_anchor_text)
        dest_title = titles_by_id.get(dest_sheet_id, title) if dest_sheet_id is not None else title
        effective_dest_sheet = anchor_sheet_id if dest_sheet_id is None else dest_sheet_id
        moving = effective_dest_sheet != anchor_sheet_id or dest_a1 != canonical
        if moving:
            if self._read_anchor_pivot_table(spreadsheet_id, dest_title, dest_a1) is not None:
                raise ValueError(f'anchor_occupied:{dest_title}!{dest_a1}')
        pivot_table = pivot_helpers.build_pivot_table(
            cleaned,
            sheets=sheets_meta,
            anchor_sheet_id=anchor_sheet_id,
        )
        requests = pivot_helpers.pivot_update_requests(
            pivot_table=pivot_table,
            anchor_sheet_id=anchor_sheet_id,
            anchor=canonical,
            destination_sheet_id=dest_sheet_id,
            destination_anchor=destination_anchor,
        )
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        reread_title = dest_title if moving else title
        reread_anchor = dest_a1 if moving else canonical
        reread_sheet_id = effective_dest_sheet
        reread = self._read_anchor_pivot_table(spreadsheet_id, reread_title, reread_anchor)
        if reread is None:
            raise deadline.ConfirmUnread('confirm_unread:stage=pivot_reread')
        return self._pivot_get_document(
            reread,
            sheet_id=reread_sheet_id,
            title=reread_title,
            anchor=reread_anchor,
            titles_by_id=titles_by_id,
        )

    def delete_pivot(self, spreadsheet_id: str, sheet: str | int, anchor: str) -> dict:
        """Clear the pivotTable at one anchor cell."""
        self._require_named_pivot_sheet(sheet)
        row_index, column_index, canonical = pivot_helpers.parse_anchor(anchor)
        sheets, _titles_by_id = self._load_pivot_sheets(spreadsheet_id, sheet)
        if not sheets:
            raise ValueError(f'sheet_not_found:{sheet}')
        props = sheets[0].get('properties', {})
        sheet_id = int(props['sheetId'])
        title = str(props['title'])
        pivot_table = self._read_anchor_pivot_table(spreadsheet_id, title, canonical)
        if pivot_table is None:
            raise ValueError(f'not_found:pivot {title}!{canonical}')
        if isinstance(pivot_table.get('dataSourceId'), str) and pivot_table.get('dataSourceId'):
            raise ValueError('unsupported_pivot:data_source')
        request = pivot_helpers.pivot_clear_request(sheet_id, row_index, column_index)
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title, 'anchor': canonical}

    def get_chart(self, spreadsheet_id: str, chart_id: int) -> dict:
        """Load one chart and return normalized agent JSON."""
        spreadsheet = self.spreadsheets.get(spreadsheetId=spreadsheet_id).execute()
        found = chart_helpers.find_chart_in_spreadsheet(spreadsheet, chart_id)
        return chart_helpers.normalize_embedded_chart(
            found['chart'],
            sheet_id=found['sheet_id'],
            sheet_title=found['sheet_title'],
        )

    def create_chart(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        chart_type: str,
        data_range: str,
        title: str = '',
        position_row: int = 0,
        position_col: int = 0,
        domain_column: int = 0,
        series_columns: list[int] | None = None,
        width_pixels: int = chart_helpers.DEFAULT_CHART_WIDTH,
        height_pixels: int = chart_helpers.DEFAULT_CHART_HEIGHT,
        orientation: str = chart_helpers.COLUMNS,
        hidden_dimension_strategy: str | None = None,
        style: dict | None = None,
    ) -> dict:
        """Create an embedded chart with multiple series support.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            sheet: Sheet title or numeric id where the chart will be placed.
            chart_type: Type of chart: "BAR", "LINE", "PIE", "AREA", "COLUMN", "SCATTER".
            data_range: A1 notation of data range (e.g., "Sheet1!A1:F10").
            title: Chart title.
            position_row: Row offset for chart position.
            position_col: Column offset for chart position.
            domain_column: Category-axis index relative to data_range (column for COLUMNS, row for ROWS).
            series_columns: Series indices along the category axis; None auto-detects non-domain entries.
            width_pixels: Overlay width in pixels.
            height_pixels: Overlay height in pixels.
            orientation: ``COLUMNS`` (vertical strips) or ``ROWS`` (horizontal strips).
            hidden_dimension_strategy: ChartSpec.hiddenDimensionStrategy (e.g. SHOW_ALL); None omits.
            style: Optional agent style object (omit-keeps on update; applied after build on create).

        Returns:
            Chart info including chart ID.
        """
        sheet_id, _title = self.resolve_sheet(spreadsheet_id, sheet)
        start_row, end_row, start_col, end_col = chart_helpers.parse_data_range_indices(data_range)
        chart_spec = chart_helpers.build_chart_spec(
            sheet_id=sheet_id,
            chart_type=chart_type,
            start_row=start_row,
            end_row=end_row,
            start_col=start_col,
            end_col=end_col,
            title=title,
            domain_column=domain_column,
            series_columns=series_columns,
            orientation=orientation,
            hidden_dimension_strategy=hidden_dimension_strategy,
        )
        if style:
            chart_spec = chart_helpers.apply_chart_style(chart_spec, style)

        chart_body: dict[str, Any] = {
            'spec': chart_spec,
            'position': {
                'overlayPosition': {
                    'anchorCell': {
                        'sheetId': sheet_id,
                        'rowIndex': position_row,
                        'columnIndex': position_col,
                    },
                    'offsetXPixels': 0,
                    'offsetYPixels': 0,
                    'widthPixels': width_pixels,
                    'heightPixels': height_pixels,
                }
            },
        }
        requests: list[dict[str, Any]] = [{'addChart': {'chart': chart_body}}]
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()
        chart = result['replies'][0]['addChart']['chart']
        chart_id = chart['chartId']

        followups: list[dict[str, Any]] = []
        if style and style.get('border') is not None:
            followups.append(chart_helpers.build_border_update_request(chart_id, style['border']))
        if style:
            followups.extend(chart_helpers.build_axis_number_format_requests(chart_spec, style))
        if followups:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': followups}).execute()

        return {'chart_id': chart_id, 'position': chart.get('position', {})}

    def update_chart(
        self,
        spreadsheet_id: str,
        chart_id: int,
        *,
        title: str | None = None,
        chart_type: str | None = None,
        data_range: str | None = None,
        domain_column: int | None = None,
        series_columns: list[int] | None = None,
        orientation: str | None = None,
        hidden_dimension_strategy: str | None = None,
        position_row: int | None = None,
        position_col: int | None = None,
        width_pixels: int | None = None,
        height_pixels: int | None = None,
        style: dict | None = None,
    ) -> dict:
        """Partial update; omitted fields keep current. Return normalized chart dict."""
        spreadsheet = self.spreadsheets.get(spreadsheetId=spreadsheet_id).execute()
        found = chart_helpers.find_chart_in_spreadsheet(spreadsheet, chart_id)
        chart = found['chart']
        sheet_id = found['sheet_id']
        sheet_title = found['sheet_title']
        normalized = chart_helpers.normalize_embedded_chart(chart, sheet_id, sheet_title)

        spec_kwargs = {
            'title': title,
            'chart_type': chart_type,
            'data_range': data_range,
            'domain_column': domain_column,
            'series_columns': series_columns,
            'orientation': orientation,
            'hidden_dimension_strategy': hidden_dimension_strategy,
            'style': style,
        }
        has_spec_update = any(value is not None for value in spec_kwargs.values())

        requests: list[dict[str, Any]] = []
        merged_spec: dict[str, Any] | None = None
        if has_spec_update:
            merge_args = {key: value for key, value in spec_kwargs.items() if value is not None}
            merged = chart_helpers.merge_chart_update(normalized, **merge_args)
            merged_spec = merged['spec']
            requests.append({'updateChartSpec': {'chartId': chart_id, 'spec': merged_spec}})
            if style and style.get('border') is not None:
                requests.append(chart_helpers.build_border_update_request(chart_id, style['border']))
            if style and merged_spec is not None:
                requests.extend(chart_helpers.build_axis_number_format_requests(merged_spec, style))

        position_req = chart_helpers.build_position_update_request(
            chart_id,
            chart.get('position', {}),
            position_row=position_row,
            position_col=position_col,
            width_pixels=width_pixels,
            height_pixels=height_pixels,
        )
        if position_req is not None:
            requests.append(position_req)

        if requests:
            self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': requests}).execute()

        updated_chart = dict(chart)
        if merged_spec is not None:
            updated_chart = {**updated_chart, 'spec': merged_spec}
        if position_req is not None:
            updated_chart = {
                **updated_chart,
                'position': position_req['updateEmbeddedObjectPosition']['newPosition'],
            }

        return chart_helpers.normalize_embedded_chart(updated_chart, sheet_id, sheet_title)

    def list_charts(self, spreadsheet_id: str) -> list[dict]:
        """List all charts in a spreadsheet.

        Args:
            spreadsheet_id: The ID of the spreadsheet.

        Returns:
            List of chart information.
        """
        result = self.spreadsheets.get(spreadsheetId=spreadsheet_id).execute()
        charts = []

        for sheet in result.get('sheets', []):
            sheet_title = sheet['properties']['title']
            for chart in sheet.get('charts', []):
                charts.append(
                    {
                        'chart_id': chart['chartId'],
                        'sheet': sheet_title,
                        'title': chart.get('spec', {}).get('title', ''),
                        'position': chart.get('position', {}),
                    }
                )

        return charts

    def delete_chart(self, spreadsheet_id: str, chart_id: int) -> bool:
        """Delete a chart.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            chart_id: The ID of the chart to delete.

        Returns:
            True if successful.
        """
        request = {'requests': [{'deleteEmbeddedObject': {'objectId': chart_id}}]}

        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return True

    # =========================================================================
    # Data Operations
    # =========================================================================

    def sort_range(
        self,
        spreadsheet_id: str,
        sheet: str | int,
        start_row: int,
        end_row: int,
        start_col: int,
        end_col: int,
        sort_column: int,
        ascending: bool = True,
    ) -> dict:
        """Sort data in a range on a sheet identified by title or numeric id."""
        sheet_id, title = self.resolve_sheet(spreadsheet_id, sheet)
        request = {
            'requests': [
                {
                    'sortRange': {
                        'range': {
                            'sheetId': sheet_id,
                            'startRowIndex': start_row,
                            'endRowIndex': end_row,
                            'startColumnIndex': start_col,
                            'endColumnIndex': end_col,
                        },
                        'sortSpecs': [
                            {
                                'dimensionIndex': sort_column,
                                'sortOrder': 'ASCENDING' if ascending else 'DESCENDING',
                            }
                        ],
                    }
                }
            ]
        }
        self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        return {'success': True, 'sheet_id': sheet_id, 'title': title}

    def find_replace(
        self,
        spreadsheet_id: str,
        find: str,
        replace: str,
        sheet: str | int | None = None,
        match_case: bool = False,
        match_entire_cell: bool = False,
        include_formulas: bool = False,
        range_a1: str = '',
    ) -> dict:
        """Find and replace text; optional formulas and bare A1 range scope.

        ``sheet`` None/empty means all sheets when ``range_a1`` is empty.
        When ``range_a1`` is set, ``sheet`` is required and must resolve; the API
        scope is a GridRange (not top-level sheetId/allSheets).
        """
        find_replace_request: dict[str, Any] = {
            'find': find,
            'replacement': replace,
            'matchCase': match_case,
            'matchEntireCell': match_entire_cell,
            'includeFormulas': include_formulas,
        }

        range_text = (range_a1 or '').strip()
        if range_text:
            if sheet is None or str(sheet).strip() == '':
                raise ValueError('invalid_input:find_replace range requires sheet')
            try:
                sheet_prefix, bare = strip_sheet_from_a1(range_text)
            except ValueError as exc:
                raise ValueError(f'invalid_input:find_replace range {exc}') from exc
            if sheet_prefix is not None:
                raise ValueError('invalid_input:find_replace range must be bare A1 (pass sheet separately)')
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, str(sheet).strip())
            try:
                find_replace_request['range'] = parse_a1_grid_range(bare, sheet_id).to_api()
            except ValueError as exc:
                raise ValueError(f'invalid_input:find_replace range {exc}') from exc
        elif sheet is not None and str(sheet).strip() != '':
            sheet_id, _title = self.resolve_sheet(spreadsheet_id, str(sheet).strip())
            find_replace_request['sheetId'] = sheet_id
        else:
            find_replace_request['allSheets'] = True

        request = {'requests': [{'findReplace': find_replace_request}]}
        result = self.spreadsheets.batchUpdate(spreadsheetId=spreadsheet_id, body=request).execute()
        fr_result = result['replies'][0]['findReplace']
        return {
            'occurrences_changed': fr_result.get('occurrencesChanged', 0),
            'rows_changed': fr_result.get('rowsChanged', 0),
            'sheets_changed': fr_result.get('sheetsChanged', 0),
            'values_changed': fr_result.get('valuesChanged', 0),
        }

    def get_last_row(self, spreadsheet_id: str, sheet: str | int, column: str = 'A') -> int:
        """Find the last row with data in a column, paging past `read_cells`' soft cap.

        A single-column read (`max_cells` = width 1) lets each page cover
        `DEFAULT_MAX_CELLS` rows, so `read_cells` almost never truncates in
        practice; this still pages via `next.start_row` for the rare sheet
        whose allocated row count exceeds that in a single column. Uses
        `len(values)` per page rather than trusting `truncated`/`next` on
        their own, so a short (non-full) page — which `read_cells` already
        treats as "used data ended" — naturally stops the loop.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            sheet: Sheet title or numeric sheet id. Resolution happens inside
                `read_cells`, which resolves the `<sheet>!` prefix built below
                (titles needing quotes and digit ids both work) and rebuilds the
                fetched range from the resolved title.
            column: Column letter to check (default "A").

        Returns:
            Last row number with data (1-based), or 0 if empty.
        """
        range_notation = f'{sheet}!{column}:{column}'
        last_row = 0
        start_row = 1
        while True:
            page = self.read_cells(spreadsheet_id, range_notation, max_cells=DEFAULT_MAX_CELLS, start_row=start_row)
            values = page['values'] if isinstance(page, dict) else page
            if values:
                last_row = start_row + len(values) - 1
            truncated = isinstance(page, dict) and page.get('truncated')
            next_info = page.get('next') if isinstance(page, dict) else None
            if not truncated or not next_info:
                break
            start_row = next_info['start_row']
        return last_row

    # =========================================================================
    # Sharing
    # =========================================================================

    def share_spreadsheet(
        self,
        spreadsheet_id: str,
        email: str | None = None,
        role: str = 'reader',
        make_public: bool = False,
    ) -> dict:
        """Share a spreadsheet with someone or make it public.

        Args:
            spreadsheet_id: The ID of the spreadsheet.
            email: Email address to share with (optional if make_public=True).
            role: Permission role - "reader", "writer", or "commenter".
            make_public: If True, makes the spreadsheet accessible to anyone with link.

        Returns:
            Result with permission details.
        """
        drive = get_drive_service()

        if make_public:
            permission = {'type': 'anyone', 'role': role}
        elif email:
            permission = {'type': 'user', 'role': role, 'emailAddress': email}
        else:
            raise ValueError('Either email or make_public=True must be provided')

        result = (
            drive.permissions()
            .create(
                fileId=spreadsheet_id,
                body=permission,
                sendNotificationEmail=bool(email),
            )
            .execute()
        )

        return {
            'permission_id': result.get('id', ''),
            'role': role,
            'type': 'public' if make_public else 'user',
            'email': email or 'anyone',
        }


# Global client instance
_client: SheetsClient | None = None


def get_client() -> SheetsClient:
    """Get the global SheetsClient instance."""
    global _client
    if _client is None:
        _client = SheetsClient()
    return _client
