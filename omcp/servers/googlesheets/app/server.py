# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Sheets MCP Server - FastMCP implementation with all tools."""

import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from async_jobs import (  # pylint: disable=import-error
    JobFailure,
    JobUnconfirmed,
    run_job,
    wait_job,
)
from call_log import CallStatus, log_tool_call  # pylint: disable=import-error
from fastmcp import FastMCP
from http_run import run_http  # pylint: disable=import-error
from tool_guard import ToolFailure, run_tool

from . import deadline, job_progress, mutation_guard, workbook_gate
from .appscript_client import get_appscript_client
from .call_summary import summary_cells_op, summary_structure
from .export_client import export_result_max_bytes, get_export_client
from .schema_types import (
    BatchDataArg,
    BatchOpsArg,
    DestinationRangeArg,
    EndColArg,
    JsonListArg,
    JsonObjectArg,
    NumColumnsArg,
    NumRowsArg,
    OptionalPivotSourceRangeArg,
    PivotSourceRangeArg,
    RangeA1Arg,
    RangeNotationArg,
    RangesArg,
    SheetArg,
    SourceRangeArg,
    StartColArg,
)
from .sheets_client import DEFAULT_MAX_CELLS, get_client


def _error_response(exc: ValueError) -> str:
    """Convert a resolver/builder ValueError into a stable JSON failure payload.

    Resolvers and builders (ranges.py/ops.py/sheets_client.py) raise
    ValueError with a "<code>:<detail>" message for expected failures
    (unknown sheet, bad A1, malformed JSON args, unknown op). Tools catch
    that here instead of letting it propagate as a transport-level error.

    A spent job deadline is the one failure this *raises* instead of returning:
    the agent must still receive exactly this payload, but a read that ran out
    of budget has to be recorded and logged as a failure rather than printing
    `mcp call ok`, which is the misleading signal the deadline exists to remove.
    `ToolFailure` carries the identical bytes through `tool_guard` (which logs
    `fail`) and `_call` (which records the job as `failed`).
    """
    if isinstance(exc, deadline.ConfirmUnread):
        raise exc
    if isinstance(exc, deadline.CalculationNotReadable):
        raise ToolFailure(json.dumps(exc.payload)) from exc
    message = str(exc)
    code = message.split(':', 1)[0] if message else 'invalid_input'
    payload = json.dumps({'success': False, 'code': code, 'message': message})
    if isinstance(exc, deadline.DeadlineExceeded):
        raise ToolFailure(payload) from exc
    return payload


def _parse_json_arg(raw: str, label: str) -> list:
    """Parse a JSON-string tool arg that must be a list; map failures to `invalid_input:...`.

    Apps Script file-list tools (upsert/delete) accept JSON-encoded list
    args. Syntax failures and non-list JSON (object, number, string) must
    fail like other builder ValueErrors (caller `except ValueError` →
    `_error_response`) with a stable `invalid_input` code — not AttributeError
    deep in the client.
    """
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{label} is not valid JSON: {exc}') from exc
    if not isinstance(parsed, list):
        raise ValueError(f'invalid_input:{label} must be a JSON list')
    return parsed


def _coerce_json_list(raw: str | list, label: str) -> list:
    """Accept a native list or a JSON-encoded list string for write/batch args.

    Agents often pass a native array; schema-typed ``str`` rejected that at
    validation. Strings still go through ``_parse_json_arg`` for stable
    ``invalid_input`` failures.
    """
    if isinstance(raw, list):
        return raw
    return _parse_json_arg(raw, label)


def _coerce_range_list(raw: str | list) -> list[str]:
    """Accept a native list, a JSON array string, or a comma-separated A1 string.

    `batch_read.ranges` predates the JSON convention and took only the
    comma-separated form, which made it the one list-shaped argument with its
    own rule. All three shapes now resolve to the same list. Every element must
    be a string, since a non-string would otherwise reach the Sheets API as a
    malformed A1 token.
    """
    if isinstance(raw, str) and raw.lstrip()[:1] in ('[', '{'):
        # JSON-looking input is parsed rather than comma-split, so an object
        # fails as `invalid_input` instead of becoming one literal A1 token.
        raw = _parse_json_arg(raw, 'ranges')
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(',') if part.strip()]
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError(f'invalid_input:ranges must contain A1 notation strings, got {entry!r}')
    return [entry.strip() for entry in raw if entry.strip()]


def _coerce_json_obj(raw: str | dict, label: str) -> dict | None:
    """Accept a native dict or a JSON-encoded object string for object-shaped args.

    The counterpart of `_coerce_json_list` for the one argument whose payload is
    a JSON object rather than an array (`set_data_validation.rule`).

    Empty input returns None, the set-with-empty clear signal. Both an empty
    string and an empty dict count as empty: `{}` is what a caller who learned
    "`rules=[]` clears" will reach for, and forwarding it verbatim would set an
    empty rule instead of clearing.
    """
    if isinstance(raw, dict):
        return raw or None
    if not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{label} is not valid JSON: {exc}') from exc
    if not isinstance(parsed, dict):
        raise ValueError(f'invalid_input:{label} must be a JSON object')
    return parsed or None


def _coerce_pivot_filter(raw: str | dict) -> dict | str:
    """Accept a native dict or JSON object string for update_pivot's filter patch.

    Unlike `_coerce_json_obj`, an empty dict is a real patch (not a clear signal),
    and an empty string is forwarded as-is for callers that pass the set-with-empty form.
    """
    if isinstance(raw, dict):
        return raw
    if raw == '':
        return ''
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:filter is not valid JSON: {exc}') from exc
    if not isinstance(parsed, dict):
        raise ValueError('invalid_input:filter must be a JSON object')
    return parsed


def _soft_timeout_sec() -> float:
    """Agent-facing soft timeout; distinct from GOOGLE_SHEETS_TIMEOUT_SEC (HTTP)."""
    raw = os.environ.get('GOOGLE_SHEETS_SOFT_TIMEOUT_SEC', '').strip()
    if not raw:
        return 45.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SHEETS_SOFT_TIMEOUT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_SHEETS_SOFT_TIMEOUT_SEC must be > 0, got {value}')
    return value


_PENDING_HINT = (
    'Still working: poll get_async_result with this job_id instead of re-invoking the tool — '
    're-invoking a mutating tool can apply it twice and adds load to a recalculating workbook. '
    'To verify formulas after a write, read with value_render="FORMULA": it does not wait for recalculation.'
)
_ASYNC_INLINE_MAX_BYTES = 1024 * 1024


def _large_encoded_json(result: Any) -> bool:
    """Return whether a serialized JSON result exceeds the inline response cap."""
    if not isinstance(result, str) or len(result.encode('utf-8')) <= _ASYNC_INLINE_MAX_BYTES:
        return False
    try:
        json.loads(result)
    except ValueError:
        return False
    return True


def _call(
    fn: Callable[..., str],
    *,
    tool: str,
    summary: str | Callable[[Any], str] | None = None,
    async_mode: bool = False,
    max_result_bytes: int | None = None,
) -> str:
    """Dispatch a bounded job, deferring explicit, slow, or large JSON results."""
    release = threading.Event()

    def guarded() -> str:
        """Run tool_guard inside the worker; failures become JobFailure."""
        if async_mode:
            # Hold until run_job has emitted pending so a fast export cannot race.
            release.wait()
        # Start in the worker so ContextVar state reaches socket, retry, and
        # pipeline layers; the 45-second soft timeout only tells the caller to
        # poll and deliberately does not stop the underlying job.
        deadline.start(deadline.job_deadline_sec())
        # Take the workbook gate ticket here rather than at the first Google
        # request: the soft timeout leaves several jobs in flight at once, so
        # only worker start order still reflects the order the agent invoked
        # the tools in.
        workbook_gate.attach_job()
        try:
            result = run_tool(fn, tool=tool, summary=summary)
        except deadline.ConfirmUnread as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else mutation_guard.confirm_payload(str(exc))
            raise JobUnconfirmed(json.dumps(payload)) from exc
        except deadline.CalculationNotReadable as exc:
            raise JobFailure(json.dumps(exc.payload)) from exc
        except ToolFailure as exc:
            # tool_guard already logged `fail`; record the job as failed too so a
            # later poll reports the same outcome, payload bytes untouched.
            raise JobFailure(exc.payload) from exc
        if isinstance(result, dict) and 'error' in result:
            # Raise rather than return so the job records `failed` and a later
            # poll can log `fail`; the payload bytes reach the agent unchanged.
            raise JobFailure(json.dumps(result))
        return result

    run_kwargs: dict[str, Any] = {
        'soft_timeout_sec': 0.0 if async_mode else _soft_timeout_sec(),
        'tool_name': tool,
        'hint': _PENDING_HINT,
        'defer_result': lambda result: async_mode or _large_encoded_json(result),
    }
    if max_result_bytes is not None:
        # Per-export retention follows the configured raw cap; aggregate
        # retention deliberately stays at async_jobs' shared process bound.
        run_kwargs['max_result_bytes'] = max_result_bytes
    try:
        out = run_job(guarded, **run_kwargs)
    finally:
        release.set()
    if isinstance(out, dict):
        return json.dumps(out)
    return out


# Instructions are prepended to tool lookups, so they are spent from an agent's
# context before any tool is chosen. Keep them to rules that span tools: anything
# about one tool belongs in that tool's docstring, which ships with the tool.
# `test_googlesheets_tool_aliases.py` enforces a character budget.
mcp = FastMCP(
    'Google Sheets',
    instructions="""
Google Sheets MCP - read, write, format, and structure spreadsheets.

`spreadsheet_id` is the URL segment in /spreadsheets/d/SPREADSHEET_ID/edit; call
list_sheets first for titles and numeric ids. Per-tool docstrings cover their own
arguments, so only cross-tool rules are below.

## Arguments
- `sheet` takes a tab title ("Sheet1") or a numeric sheet id (500217028, bare or
  quoted). Replies echo both `sheet_id` and `title`.
- Ranges are A1 notation, and `range` is accepted as the argument name on every
  tool that takes one. Only the value differs: value tools (read_cells,
  write_cells, clear_cells, append_rows) want a sheet-qualified range
  ("Sheet1!A1:B5", advertised as `range_notation`); sheet-scoped tools take
  `sheet` plus a bare range ("A1:B5", advertised as `range_a1`); entry objects
  inside batch tools use a bare `range` with `sheet` beside it.
- Every list- or object-shaped argument accepts a native JSON value or a
  JSON-encoded string, with no exceptions.
- Old argument names remain accepted as undocumented aliases (`sheet_id`,
  `sheet_name`, `range`, `updates`, `requests`, `count`, `start_column`), so
  existing calls keep working. Pass one name per argument — a name together with
  its alias is rejected as an unexpected keyword argument. Batch entries take
  the same aliases, plus the parameter names of the tool each op mirrors.
- **Index bases differ between tools.** Grid arguments are 0-based and
  end-exclusive: `start_index` on the insert/delete rows/columns tools, and
  `start_row`/`end_row`/`start_col`/`end_col` on set_row_height,
  set_column_width, merge_cells, copy_paste, sort_range. The identically named
  read-continuation arguments on read_cells and batch_read are 1-based A1, so
  column A is `start_col=0` when sizing it and `start_col=1` when paging a read.
- Reads default to `value_render="UNFORMATTED_VALUE"`: numbers arrive as numbers
  (50000, not "$50,000") and dates/times as serial numbers. Pass
  "FORMATTED_VALUE" for the strings a human sees, "FORMULA" for formulas.
  After a write, prefer value_render="FORMULA" when you only need formulas —
  it does not wait for the workbook to recalculate.
- Writes default to `value_input_option="USER_ENTERED"`: values parse as if typed,
  so "=SUM(A1:A2)" becomes a formula and "007" becomes 7. "RAW" stores text
  verbatim.

## Conventions
- An empty value clears, where clearing is unambiguous: an empty note,
  validation rule, rules list, filter range, or batch_format `format`;
  `protected=False`; `freeze_panes(rows=0, cols=0)`. Pass an empty value,
  never null.
- format_cells no longer exists. batch_format applies numberFormat, borders,
  textFormat, backgroundColor, and alignment. Format inspection uses
  get_format_regions only (compressed deltas; read colors as hex/theme tokens;
  writes still accept hex or RGB).
- list_data_validations returns sparse sections grouped by identical rule,
  rather than one entry per validated cell.
- Prefer batch_requests (heterogeneous typed ops in one batchUpdate) and
  get_sheet_state (one-call sheet snapshot) over many single-purpose calls.
  get_sheet_state is structure only: no cell values or formats — read those with
  read_cells / batch_read and get_format_regions.
- copy_sheet clones one tab into another spreadsheet; same-file copies use duplicate_sheet.
- Expected failures return {"success": false, "code", "message"} rather than a
  transport-level error.
- If a tool returns {"code":"job_pending","job_id":...}, call get_async_result
  with that job_id (it waits up to the soft timeout). Repeat until done; do not
  re-invoke the original mutating tool. Under load a recalculating workbook
  serves reads in issue order: pending means queued, not stuck.
- confirm_unread keeps that job_id: the write was accepted, so do not re-invoke.
- find_replace skips formula cells unless include_formulas=true; pass sheet plus
  bare range to limit replaces (avoid Sheet! in range).

## Charts
- list_charts is id/title only; get_chart returns full spec (type, ranges, size, orientation).
- update_chart: omit optional args to keep; partial updates safe.
- orientation COLUMNS|ROWS; width/height pixels on create/update_chart.
- Stacking is style={"stacked_type": NONE|STACKED|PERCENT_STACKED} on
  create/update_chart; AREA stacks by default.
- hidden_dimension_strategy SHOW_ALL keeps plotting collapsed/hidden cells.

### Data validation
`set_data_validation.rule` is a Sheets DataValidationRule
(`{"condition": {"type", "values"}, "strict", ...}`). A flat
`{"type", "values"}` BooleanCondition is accepted and wrapped; string
entries in `values` become `{userEnteredValue}`. Empty rule clears.

## Apps Script
Address a project by `script_id`, or by `spreadsheet_id` via a stored mapping;
`script_id` wins when both are given. Source edits are read-modify-write and
preserve untouched files including the `appsscript` manifest, so there is no
replace-all tool; scaffolding = create_script_project (or create_bound_script)
then upsert_script_files.

## Pivots
Address a pivot by `sheet` plus its anchor cell. `list_pivots` is the light scan; `get_pivot` returns the document. `update_pivot` omits a key to keep it; `rows`, `columns`, and `values` each replace that whole list. `filter` patches one source column, and empty criteria clears it. Data-source pivots are read-only. Field names live in the tool docstrings.
""",
)


@mcp.tool()
def get_spreadsheet_info(spreadsheet_id: str) -> str:
    """Get information about a spreadsheet including all sheets.

    Args:
        spreadsheet_id: The ID of the spreadsheet (from URL).

    Returns:
        JSON with spreadsheet metadata, sheets list, and URL.
    """

    def body() -> str:
        client = get_client()
        result = client.get_spreadsheet_info(spreadsheet_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_spreadsheet_info')


# =============================================================================
# Sheet Management Tools
# =============================================================================


@mcp.tool()
def list_sheets(spreadsheet_id: str) -> str:
    """List all sheets/tabs in a spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.

    Returns:
        JSON list of sheets with their IDs, titles, and dimensions.
    """

    def body() -> str:
        client = get_client()
        result = client.list_sheets(spreadsheet_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_sheets')


@mcp.tool()
def export(
    spreadsheet_id: str,
    mime_type: str = 'application/pdf',
    sheet: SheetArg = '',
    async_mode: bool = False,
) -> str:
    """Export a whole workbook or one named tab as bounded base64 content.

    Args:
        spreadsheet_id: The spreadsheet URL id.
        mime_type: Canonical MIME or pdf, xlsx, ods, csv, tsv, or zip.
        sheet: Empty for the whole workbook/first-tab delimited export, or a
            title/numeric id for a locally encoded csv/tsv tab.
        async_mode: Always return job_pending so large content is polled.

    Returns:
        A common download envelope, job_pending, or stable failure payload.
    """

    def body() -> str:
        """Run one export and map expected validation failures."""
        try:
            return get_export_client().export(spreadsheet_id, mime_type, sheet)
        except ValueError as exc:
            return _error_response(exc)

    return _call(
        body,
        tool='export',
        async_mode=async_mode,
        max_result_bytes=export_result_max_bytes(),
    )


@mcp.tool()
def create_sheet(spreadsheet_id: str, title: str, index: int = -1) -> str:
    """Create a new sheet/tab in a spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        title: Name for the new sheet.
        index: Position for the new sheet (-1 for end).

    Returns:
        JSON with new sheet's ID, title, and index.
    """

    def body() -> str:
        client = get_client()
        idx = None if index < 0 else index
        result = client.create_sheet(spreadsheet_id, title, idx)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_sheet')


@mcp.tool()
def delete_sheet(spreadsheet_id: str, sheet: SheetArg) -> str:
    """Delete a sheet from a spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_sheet(spreadsheet_id, sheet)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_sheet')


@mcp.tool()
def rename_sheet(spreadsheet_id: str, sheet: SheetArg, new_title: str) -> str:
    """Rename a sheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        new_title: New name for the sheet.

    Returns:
        JSON {"success", "sheet_id", "title"} with the new title.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.rename_sheet(spreadsheet_id, sheet, new_title)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='rename_sheet')


@mcp.tool()
def duplicate_sheet(spreadsheet_id: str, sheet: SheetArg, new_title: str, insert_index: int = -1) -> str:
    """Duplicate/copy a sheet within the same spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id of the sheet to duplicate.
        new_title: Name for the duplicated sheet.
        insert_index: Position for the copy (-1 for end).

    Returns:
        JSON with new sheet's ID, title, and index.
    """

    def body() -> str:
        client = get_client()
        idx = None if insert_index < 0 else insert_index
        try:
            result = client.duplicate_sheet(spreadsheet_id, sheet, new_title, idx)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='duplicate_sheet')


@mcp.tool()
def copy_sheet(spreadsheet_id: str, sheet: SheetArg, destination_spreadsheet_id: str) -> str:
    """Copy one tab into another existing spreadsheet (sheets.copyTo).

    The destination file must already exist (Drive create_file). Same-file
    copies are refused; use duplicate_sheet. Does not delete dest Sheet1,
    export, or trash.

    Args:
        spreadsheet_id: Source spreadsheet id.
        sheet: Source tab title or numeric sheet_id.
        destination_spreadsheet_id: Existing destination spreadsheet id.

    Returns:
        JSON with source/dest ids and the copied tab's sheet_id, title, index.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.copy_sheet(spreadsheet_id, sheet, destination_spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='copy_sheet')


# =============================================================================
# Cell Operations Tools
# =============================================================================


@mcp.tool()
def read_cells(
    spreadsheet_id: str,
    range_notation: RangeNotationArg,
    value_render: str = 'UNFORMATTED_VALUE',
    include_notes: bool = False,
    max_cells: int = DEFAULT_MAX_CELLS,
    start_row: int = 1,
    start_col: int = 1,
) -> str:
    """Read cell values from a spreadsheet range.

    Large ranges are soft-capped to `max_cells` (default `DEFAULT_MAX_CELLS`). When the
    range exceeds the budget, the reply is a truncation envelope with
    `values`, `range`, `truncated`, `max_cells`, `cells_returned`, `sheet`,
    and optionally `next` (`start_row`, `start_col`, `hint_range`) for
    continuation. Repeat the same call with `start_row`/`start_col` from
    `next` to fetch the following window. Paging is rows-first within the
    current column span; when a single row exceeds the budget, columns are
    clamped and `next` advances horizontally.

    Formats are not returned here — call `get_format_regions` (optionally with
    `range_a1`) for compact format regions.

    Examples:
        - read_cells("abc123", "Sheet1!A1:D10") → Read 10 rows, 4 columns
        - read_cells("abc123", "Sheet1!A:A") → Read entire column A
        - read_cells("abc123", "A1:B5") → Read from first visible sheet
        - read_cells("abc123", "Sheet1!E1:E5", value_render="FORMULA") → Read formulas, not computed values
        - read_cells("abc123", "Sheet1", start_row=250001) → Continue after truncation

    Args:
        spreadsheet_id: The ID from the spreadsheet URL.
        range_notation: Sheet-qualified A1 range: "Sheet1!A1:B5", "Sheet1!A:A"
            (whole column), "Sheet1!1:5" (whole rows), "Sheet1" (whole sheet).
            Quote titles containing spaces: "'My Sheet'!A1". A bare "A1:B5"
            reads the first visible sheet.
        value_render: UNFORMATTED_VALUE (default) returns raw numbers you can
            compute on, but dates/times come back as serial numbers; use
            FORMATTED_VALUE for display strings ("$50,000", "2026-07-27"), or
            FORMULA to read formulas instead of computed values. To verify a
            write you just made, prefer value_render="FORMULA": it reads
            stored formulas and does not wait for the workbook to recalculate,
            which on a heavy workbook can take minutes.
        include_notes: When True, also fetch cell notes for the range.
        max_cells: Soft cap on cells fetched in this reply (default `DEFAULT_MAX_CELLS`).
        start_row: 1-based row origin for the read window (for continuation).
        start_col: 1-based column origin for the read window (for continuation).

    Returns:
        JSON 2D array of cell values (empty cells may be omitted) when the
        full range fits under `max_cells`, `start_row`/`start_col` are both
        1, and `include_notes` is False (legacy shape). With notes on an
        under-budget read, returns {"values", "notes"}. Otherwise returns the
        truncation envelope described above (plus notes when requested).
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.read_cells(
                spreadsheet_id,
                range_notation,
                value_render=value_render,
                include_notes=include_notes,
                max_cells=max_cells,
                start_row=start_row,
                start_col=start_col,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(
        body,
        tool='read_cells',
        summary=lambda result: summary_cells_op(
            range_notation=range_notation,
            result_json=result if isinstance(result, str) else json.dumps(result),
        ),
    )


@mcp.tool()
def write_cells(
    spreadsheet_id: str,
    range_notation: RangeNotationArg,
    values: JsonListArg,
    value_input_option: str = 'USER_ENTERED',
) -> str:
    """Write values to cells. Supports formulas (start with =).

    Examples:
        - write_cells("abc123", "Sheet1!A1", [["Name", "Age"], ["Alice", 30]])
        - write_cells("abc123", "Sheet1!E1", '[["=SUM(A1:D1)"], ["=SUM(A2:D2)"]]')
        - write_cells("abc123", "A1", '[["Header1", "Header2", "Header3"]]')
        - write_cells("abc123", "Sheet1!A1", [["007"]], value_input_option="RAW")

    Args:
        spreadsheet_id: The ID from the spreadsheet URL.
        range_notation: Starting cell in sheet-qualified A1 notation (e.g.,
                "Sheet1!A1"); quote titles with spaces: "'My Sheet'!A1".
        values: 2D array (native list or JSON string). Each inner array is a row.
                Under the default value_input_option, a value starting with "="
                becomes a formula, e.g. "=SUM(A1:A10)", "=AVERAGE(B:B)",
                "=VLOOKUP(A1,Sheet2!A:B,2,FALSE)"; under "RAW" it stays text.
        value_input_option: USER_ENTERED (default) parses each value as if a
                person typed it, so "=SUM(A1:A2)" becomes a formula, "50%"
                becomes 0.5, and "007" becomes 7. RAW stores values verbatim —
                use it for ids, codes, and text that only looks like a formula
                or a date.

    Returns:
        JSON with updated_cells count and updated_range.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_values = _coerce_json_list(values, 'values')
            result = client.write_cells(
                spreadsheet_id, range_notation, parsed_values, value_input_option=value_input_option
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(
        body,
        tool='write_cells',
        summary=lambda result: summary_cells_op(
            range_notation=range_notation,
            result_json=result if isinstance(result, str) else json.dumps(result),
        ),
    )


@mcp.tool()
def batch_read(
    spreadsheet_id: str,
    ranges: RangesArg,
    value_render: str = 'UNFORMATTED_VALUE',
    include_notes: bool = False,
    max_cells: int = DEFAULT_MAX_CELLS,
    start_row: int = 1,
    start_col: int = 1,
) -> str:
    """Read values from multiple ranges at once.

    Each range is soft-capped independently to `max_cells` (default `DEFAULT_MAX_CELLS`)
    using the same budget/continuation args as `read_cells`. Reply shape is
    decided per range: small ranges may return a legacy 2D list (or
    {"values", "notes"}), while large/open ranges return the
    truncation envelope (`truncated`, `next`, `sheet`, …). A single batch
    reply can therefore mix legacy lists and envelopes.

    Formats are not returned here — call `get_format_regions` (optionally with
    `range_a1`) for compact format regions.

    Examples:
        - batch_read("abc123", ["Sheet1!A1:B5", "Sheet1!D1:E5"])
        - batch_read("abc123", "Sheet1!A1:B5,Sheet1!D1:E5")
        - batch_read("abc123", "Sheet1!C1:C5", value_render="FORMULA")
        - batch_read("abc123", ["Sheet1", "Sheet1!A1:B5"], start_row=250001)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        ranges: A1 notation ranges as a native list, a JSON array string, or a
            comma-separated string (e.g., "Sheet1!A1:B5,Sheet1!D1:E5"). Pass a
            list when a sheet title contains a comma — the comma-separated form
            cannot express one.
        value_render: UNFORMATTED_VALUE (default; dates/times arrive as serial
            numbers), FORMATTED_VALUE for display strings, or FORMULA. To
            verify a write you just made, prefer value_render="FORMULA": it
            reads stored formulas and does not wait for the workbook to
            recalculate, which on a heavy workbook can take minutes.
        include_notes: When True, also fetch cell notes for the range.
        max_cells: Soft cap on cells fetched per range (default `DEFAULT_MAX_CELLS`).
        start_row: 1-based row origin applied to every range (for continuation).
        start_col: 1-based column origin applied to every range (for continuation).

    Returns:
        JSON object mapping each input range string to that range's `read_cells`
        reply: a legacy list, {"values", "notes"} when notes are requested, or
        a truncation envelope.
    """

    def body() -> str:
        client = get_client()
        try:
            range_list = _coerce_range_list(ranges)
            result = client.batch_read(
                spreadsheet_id,
                range_list,
                value_render=value_render,
                include_notes=include_notes,
                max_cells=max_cells,
                start_row=start_row,
                start_col=start_col,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='batch_read', summary=f'ranges={len(ranges) if isinstance(ranges, list) else "?"}')


@mcp.tool()
def batch_write(spreadsheet_id: str, data: BatchDataArg, value_input_option: str = 'USER_ENTERED') -> str:
    """Write values to multiple ranges at once.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        data: Array of objects with 'range' and 'values' keys (native list or
              JSON string). Example:
              [{"range": "A1:B2", "values": [[1,2],[3,4]]}, {"range": "D1", "values": [["Hello"]]}]
        value_input_option: USER_ENTERED (default) parses values as if typed by
              a person (formulas, percents, dates); RAW stores them verbatim.
              Applies to every entry in `data`.

    Returns:
        JSON with total cells, rows, columns updated.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_data = _coerce_json_list(data, 'data')
            result = client.batch_write(spreadsheet_id, parsed_data, value_input_option=value_input_option)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='batch_write', summary=f'ranges={len(data) if isinstance(data, list) else "?"}')


@mcp.tool()
def clear_cells(spreadsheet_id: str, range_notation: RangeNotationArg) -> str:
    """Clear all values in a range (keeps formatting).

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        range_notation: A1 notation range to clear.

    Returns:
        Success message.
    """

    def body() -> str:
        client = get_client()
        client.clear_cells(spreadsheet_id, range_notation)
        return json.dumps({'success': True, 'message': f"Cleared range: {range_notation}"})

    return _call(
        body,
        tool='clear_cells',
        summary=lambda result: summary_cells_op(
            range_notation=range_notation,
            result_json=result if isinstance(result, str) else json.dumps(result),
        ),
    )


@mcp.tool()
def append_rows(
    spreadsheet_id: str,
    range_notation: RangeNotationArg,
    values: JsonListArg,
    value_input_option: str = 'USER_ENTERED',
    idempotency_key: str = '',
) -> str:
    """Append rows to the end of data in a sheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        range_notation: A1 notation indicating which columns (e.g., "Sheet1!A:D").
        values: 2D array of rows to append (native list or JSON string).
        value_input_option: USER_ENTERED (default) parses values as if typed by
            a person (formulas, percents, dates); RAW stores them verbatim.
        idempotency_key: Optional caller key. A repeat after success or
            confirm_unread returns the stored outcome and does not append again.
            Empty means each call appends. The key is process-local for 15 minutes.

    Returns:
        JSON with updated range and cells appended.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_values = _coerce_json_list(values, 'values')
        except ValueError as exc:
            return _error_response(exc)
        return mutation_guard.run_idempotent(
            spreadsheet_id,
            idempotency_key,
            lambda: client.append_rows(
                spreadsheet_id, range_notation, parsed_values, value_input_option=value_input_option
            ),
            _error_response,
        )

    return _call(
        body,
        tool='append_rows',
        summary=lambda result: summary_cells_op(
            range_notation=range_notation,
            result_json=result if isinstance(result, str) else json.dumps(result),
        ),
    )


# =============================================================================
# Row/Column Operations Tools
# =============================================================================


@mcp.tool()
def insert_rows(
    spreadsheet_id: str,
    sheet: SheetArg,
    start_index: int,
    num_rows: NumRowsArg,
    idempotency_key: str = '',
) -> str:
    """Insert empty rows at a specific position.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_index: Row index to insert at (0-based, so row 1 = index 0).
        num_rows: Number of rows to insert.
        idempotency_key: Optional caller key. A repeat after success or
            confirm_unread returns the stored outcome and does not insert again.
            Empty means each call inserts. The key is process-local for 15 minutes.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        return mutation_guard.run_idempotent(
            spreadsheet_id,
            idempotency_key,
            lambda: client.insert_rows(spreadsheet_id, sheet, start_index, num_rows),
            _error_response,
        )

    return _call(body, tool='insert_rows', summary=summary_structure(sheet=str(sheet), rows=num_rows))


@mcp.tool()
def insert_columns(spreadsheet_id: str, sheet: SheetArg, start_index: int, num_columns: NumColumnsArg) -> str:
    """Insert empty columns at a specific position.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_index: Column index to insert at (0-based, so column A = index 0).
        num_columns: Number of columns to insert.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.insert_columns(spreadsheet_id, sheet, start_index, num_columns)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='insert_columns', summary=summary_structure(sheet=str(sheet), cols=num_columns))


@mcp.tool()
def delete_rows(spreadsheet_id: str, sheet: SheetArg, start_index: int, num_rows: NumRowsArg) -> str:
    """Delete rows from a sheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_index: Starting row index (0-based).
        num_rows: Number of rows to delete.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_rows(spreadsheet_id, sheet, start_index, num_rows)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_rows', summary=summary_structure(sheet=str(sheet), rows=num_rows))


@mcp.tool()
def delete_columns(spreadsheet_id: str, sheet: SheetArg, start_index: int, num_columns: NumColumnsArg) -> str:
    """Delete columns from a sheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_index: Starting column index (0-based).
        num_columns: Number of columns to delete.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_columns(spreadsheet_id, sheet, start_index, num_columns)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_columns', summary=summary_structure(sheet=str(sheet), cols=num_columns))


# =============================================================================
# Formatting Tools
# =============================================================================


@mcp.tool()
def batch_format(spreadsheet_id: str, entries: JsonListArg) -> str:
    """Apply CellFormat-like formatting to one or more ranges in one API call.

    Replaces the removed format_cells tool. Supports numberFormat, borders,
    wrap/overflow, vertical alignment, rotation, padding, text direction,
    hyperlink display, and theme colors in addition to font/fill/alignment.

    Example:
        batch_format("abc123", [
          {"sheet": "Sheet1", "range": "A1:E1", "format": {"bold": True, "backgroundColor": "#4285F4"}},
          {"sheet": "Sheet1", "range": "B2:B10", "format": {"numberFormat": {"type": "PERCENT", "pattern": "0.0%"}}},
          {"sheet": "Sheet1", "range": "C2:C10", "format": {"font_color": {"red": 0.8, "green": 0, "blue": 0}}}
        ])

    Args:
        spreadsheet_id: The ID from the spreadsheet URL.
        entries: List of {"sheet": title|id, "range": "A1:B2", "format": {...}}
            (native list or JSON string).
            format keys: numberFormat, borders, textFormat (Sheets keys such as
            bold/italic/fontSize/fontFamily/foregroundColor), or top-level
            shorthand bold/italic/fontSize/font_color; nested
            textFormat.font_color is also accepted and mapped to
            foregroundColor. Also backgroundColor (or background_color),
            horizontalAlignment (or alignment), wrapStrategy (alias wrap:
            string or bool, where wrap=false means OVERFLOW_CELL, not CLIP),
            verticalAlignment, textRotation, padding,
            textDirection, hyperlinkDisplayType.
            Every color field (backgroundColor, font_color,
            textFormat.foregroundColor, textFormat.font_color shorthand, and each
            border's color) takes a
            hex string ("#1F4E78" or "#RGB"), {red, green, blue} floats from
            0 to 1, or a "theme:NAME" token ("theme:ACCENT1"); hex is normalized
            server-side and a theme color is written as the matching
            *ColorStyle field (backgroundColorStyle, foregroundColorStyle,
            border colorStyle), so a theme color from get_format_regions can be
            written back unchanged.
            An empty format ({}) clears all formatting on that range; a format
            whose keys map to nothing fails with invalid_input rather than
            changing nothing.

    Returns:
        JSON {"success": true, "entries": [{"sheet_id", "title", "range"}, ...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_entries = _coerce_json_list(entries, 'entries')
            result = client.batch_format(spreadsheet_id, parsed_entries)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='batch_format')


@mcp.tool()
def get_format_regions(spreadsheet_id: str, sheet: SheetArg, range_a1: RangeA1Arg = '', max_ranges: int = 200) -> str:
    """Summarize a sheet's cell formatting as a base style plus exception regions.

    This compressed, highly effective output is OK on large ranges and whole
    sheets when cleaning styles. Omit the optional `range_a1` (or pass an empty
    value) to inspect the whole-sheet used extent; otherwise,
    it limits analysis to that sheet-scoped A1 range. Intersecting conditional
    formatting rules report coverage only, not whether they trigger; each
    region carries its applicable `rule_indexes`.

    Each region leads with the computed `format` (today's effective style,
    never returned as `effectiveFormat`); `base.format` is absolute, and
    every section's `format` is a deep delta against it, omitted entirely
    when the section only differs from base by `rule_indexes`. A section's
    `userEnteredFormat` (a manual-override delta against `base`'s) is
    likewise omitted when empty. Colors in `format` / `userEnteredFormat`
    are inline hex strings (`"#RRGGBB"`) or `"theme:NAME"` tokens, never raw
    `{red, green, blue}` floats.

    Example:
        get_format_regions("abc123", "Sheet1", "A1:Z100")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        range_a1: Optional A1 range scoped to `sheet`; empty or omitted uses
            the whole-sheet used extent.
        max_ranges: Cap on base + exception A1 ranges returned (default 200);
            excess exception ranges are dropped and counted in
            `ranges_omitted` when truncation happens.

    Returns:
        JSON {"sheet_id", "title", "analyzed_range", "base", "sections",
        "range_count", "truncated", "ranges_omitted"?}, where `base` is
        {"range", "format", "rule_indexes", "userEnteredFormat"?} and each
        section is {"ranges", "rule_indexes", "format"?, "userEnteredFormat"?}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_format_regions(spreadsheet_id, sheet, max_ranges, range_a1=range_a1 or None)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_format_regions')


@mcp.tool()
def set_column_width(
    spreadsheet_id: str, sheet: SheetArg, start_col: StartColArg, end_col: EndColArg, width: int
) -> str:
    """Set the width of columns.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_col: Starting column index (0-based, A=0).
        end_col: Ending column index (exclusive).
        width: Width in pixels.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_column_width(spreadsheet_id, sheet, start_col, end_col, width)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_column_width')


@mcp.tool()
def merge_cells(
    spreadsheet_id: str,
    sheet: SheetArg,
    start_row: int,
    end_row: int,
    start_col: StartColArg,
    end_col: EndColArg,
    merge_type: str = 'MERGE_ALL',
) -> str:
    """Merge cells in a range.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_row: Starting row index (0-based).
        end_row: Ending row index (exclusive).
        start_col: Starting column index (0-based).
        end_col: Ending column index (exclusive).
        merge_type: "MERGE_ALL", "MERGE_COLUMNS", or "MERGE_ROWS".

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.merge_cells(spreadsheet_id, sheet, start_row, end_row, start_col, end_col, merge_type)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='merge_cells')


# =============================================================================
# Named Range Tools
# =============================================================================


@mcp.tool()
def set_named_range(spreadsheet_id: str, name: str, sheet: SheetArg, range_a1: RangeA1Arg) -> str:
    """Create a named range, or update it in place when `name` already exists.

    Example:
        set_named_range("abc123", "TaxRate", "Assumptions", "B2")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        name: Named range name (create or update-by-name).
        sheet: Sheet title or numeric sheet_id the range lives on.
        range_a1: A1 notation range scoped to `sheet` (e.g., "B2:B10").

    Returns:
        JSON {"success", "name", "named_range_id", "sheet_id", "title", "range"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_named_range(spreadsheet_id, name, sheet, range_a1)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_named_range')


@mcp.tool()
def delete_named_range(spreadsheet_id: str, name: str) -> str:
    """Delete a named range by name.

    Example:
        delete_named_range("abc123", "TaxRate")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        name: Named range name to delete.

    Returns:
        JSON {"success", "name"}, or a failure payload if `name` is unknown.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_named_range(spreadsheet_id, name)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_named_range')


@mcp.tool()
def list_named_ranges(spreadsheet_id: str) -> str:
    """List all named ranges in a spreadsheet.

    Each `range` is qualified A1 (`Title!A1`, or `'Title'` for whole-sheet),
    not a Sheets GridRange dict.

    Example:
        list_named_ranges("abc123")

    Args:
        spreadsheet_id: The ID of the spreadsheet.

    Returns:
        JSON {"named_ranges": [{"name", "named_range_id", "range"}, ...]}.
    """

    def body() -> str:
        client = get_client()
        result = client.list_named_ranges(spreadsheet_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_named_ranges')


# =============================================================================
# Data Validation Tools
# =============================================================================


@mcp.tool()
def set_data_validation(spreadsheet_id: str, sheet: SheetArg, range_a1: RangeA1Arg, rule: JsonObjectArg = '') -> str:
    """Set (or, with an empty `rule`, clear) a data validation rule on a range.

    Examples:
        - Dropdown, reject invalid entries:
          set_data_validation("abc123", "Sheet1", "C2:C100",
            '{"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Pass"}, {"userEnteredValue": "Fail"}]}, "strict": true, "showCustomUi": true}')
        - Flat condition (server wraps into DataValidationRule):
          set_data_validation("abc123", "Sheet1", "C2:C100",
            '{"type": "ONE_OF_LIST", "values": ["Pass", "Fail"]}')
        - Clear validation: set_data_validation("abc123", "Sheet1", "C2:C100")
          or set_data_validation("abc123", "Sheet1", "C2:C100", rule="")
          or set_data_validation("abc123", "Sheet1", "C2:C100", rule="{}")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        range_a1: A1 notation range scoped to `sheet`.
        rule: Sheets **DataValidationRule** (native dict or JSON string):
            `{"condition": {"type", "values"}, "strict", "showCustomUi", ...}`.
            A flat `{"type", "values"}` BooleanCondition is accepted and
            wrapped; plain strings in `values` become `{userEnteredValue}`.
            An empty value (`""` or `{}`) clears validation (set-with-empty);
            JSON null is not accepted. `strict: true` rejects invalid input;
            `strict: false` only warns.

    Returns:
        JSON {"success", "sheet_id", "title", "range", "cleared"}.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_rule = _coerce_json_obj(rule, 'rule')
            result = client.set_data_validation(spreadsheet_id, sheet, range_a1, parsed_rule)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_data_validation')


@mcp.tool()
def list_data_validations(spreadsheet_id: str, sheet: SheetArg, max_ranges: int = 200) -> str:
    """List compressed data-validation regions currently set on a sheet.

    Example:
        list_data_validations("abc123", "Sheet1")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        max_ranges: Maximum A1 ranges returned across sections (default 200).

    Returns:
        JSON {"sheet_id", "title", "sections": [{"ranges", "rule"}],
        "range_count", "truncated", "ranges_omitted"?}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.list_data_validations(spreadsheet_id, sheet, max_ranges)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_data_validations')


# =============================================================================
# Conditional Formatting Tools
# =============================================================================


@mcp.tool()
def set_conditional_formats(spreadsheet_id: str, sheet: SheetArg, rules: JsonListArg) -> str:
    """Replace all conditional format rules on a sheet; an empty `rules` list clears them.

    Rule colors may be hex (`"#RRGGBB"`) or raw {red, green, blue} floats, and
    a `themeColor` may use the `"theme:NAME"` form, so rules from
    `list_conditional_formats` can be written back unchanged.

    Example:
        set_conditional_formats("abc123", "Sheet1", '[
          {"ranges": ["C2:C100"],
           "booleanRule": {"condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": "Pass"}]},
                            "format": {"backgroundColor": "#B7E1CD"}}}
        ]')

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        rules: List of Sheets ConditionalFormatRule dicts (native list or
            JSON string; see Sheets API docs for
            `ranges`/`booleanRule`/`gradientRule`). Each rule's `ranges` may
            be A1 strings or GridRange dicts; colors accept hex or
            `{red, green, blue}` floats and `theme:NAME` as on read. Rules from
            `list_conditional_formats` (A1 `ranges`) round-trip unchanged. An
            empty list clears all existing rules on the sheet (set-with-empty).

    Returns:
        JSON {"success", "sheet_id", "title", "rule_count"}.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_rules = _coerce_json_list(rules, 'rules')
            result = client.set_conditional_formats(spreadsheet_id, sheet, parsed_rules)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_conditional_formats')


@mcp.tool()
def list_conditional_formats(spreadsheet_id: str, sheet: SheetArg) -> str:
    """List conditional format rules currently applied to a sheet.

    Rule format colors (e.g. `booleanRule.format.backgroundColor`) are
    inline hex (`"#RRGGBB"`) or `"theme:NAME"` tokens, matching
    `get_format_regions`. Each rule's `ranges` are sheet-scoped A1 strings
    (closed, open column/row, or `""` for whole-sheet), not GridRange dicts.

    Example:
        list_conditional_formats("abc123", "Sheet1")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.

    Returns:
        JSON {"sheet_id", "title", "rules": [...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.list_conditional_formats(spreadsheet_id, sheet)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_conditional_formats')


# =============================================================================
# Protection Tools
# =============================================================================


@mcp.tool()
def protect_sheet(spreadsheet_id: str, sheet: SheetArg, protected: bool, editable_ranges: str = '') -> str:
    """Protect (or, with `protected=False`, unprotect) a whole sheet.

    Examples:
        - Lock a sheet but keep inputs editable:
          protect_sheet("abc123", "Model", True, editable_ranges="B2:B10,D2:D10")
        - Clear protection: protect_sheet("abc123", "Model", False)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        protected: True to protect the whole sheet; False clears protection
            (set-with-empty convention — ignores `editable_ranges`).
        editable_ranges: Comma-separated A1 ranges to leave editable when
            `protected=True` (e.g., "B2:B10,D2:D10").

    Returns:
        JSON {"success", "sheet_id", "title", "protected"}.
    """

    def body() -> str:
        client = get_client()
        ranges = [r.strip() for r in editable_ranges.split(',') if r.strip()]
        try:
            result = client.protect_sheet(spreadsheet_id, sheet, protected, editable_ranges=ranges)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='protect_sheet')


@mcp.tool()
def list_protections(spreadsheet_id: str, sheet: SheetArg) -> str:
    """List protected ranges on a sheet.

    Each protection's `range` and `unprotectedRanges` are sheet-scoped A1
    strings (`""` for whole-sheet), not GridRange dicts.

    Example:
        list_protections("abc123", "Model")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.

    Returns:
        JSON {"sheet_id", "title", "protections": [...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.list_protections(spreadsheet_id, sheet)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_protections')


# =============================================================================
# Tab Tools (move / hide)
# =============================================================================


@mcp.tool()
def move_sheet(spreadsheet_id: str, sheet: SheetArg, index: int) -> str:
    """Move a sheet tab to a new zero-based index.

    Example:
        move_sheet("abc123", "Summary", 0)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        index: Zero-based tab index to move the sheet to.

    Returns:
        JSON {"success", "sheet_id", "title", "index"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.move_sheet(spreadsheet_id, sheet, index)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='move_sheet')


@mcp.tool()
def set_sheet_hidden(spreadsheet_id: str, sheet: SheetArg, hidden: bool) -> str:
    """Hide or show a sheet tab.

    Example:
        set_sheet_hidden("abc123", "Scratch", True)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        hidden: True to hide the tab, False to show it.

    Returns:
        JSON {"success", "sheet_id", "title", "hidden"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_sheet_hidden(spreadsheet_id, sheet, hidden)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_sheet_hidden')


# =============================================================================
# Row Height / Auto-Resize Tools
# =============================================================================


@mcp.tool()
def set_row_height(spreadsheet_id: str, sheet: SheetArg, start_row: int, end_row: int, height_px: int) -> str:
    """Set pixel row height for rows `[start_row, end_row)`.

    Example:
        set_row_height("abc123", "Sheet1", 0, 1, 32)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_row: Starting row index (0-based).
        end_row: Ending row index (exclusive).
        height_px: Row height in pixels.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_row_height(spreadsheet_id, sheet, start_row, end_row, height_px)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_row_height')


@mcp.tool()
def auto_resize_dimensions(
    spreadsheet_id: str, sheet: SheetArg, dimension: str, start_index: int, end_index: int
) -> str:
    """Auto-resize `ROWS` or `COLUMNS` in `[start_index, end_index)` to fit content.

    Example:
        auto_resize_dimensions("abc123", "Sheet1", "COLUMNS", 0, 5)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS" or "COLUMNS".
        start_index: Starting index (0-based).
        end_index: Ending index (exclusive).

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.auto_resize_dimensions(spreadsheet_id, sheet, dimension, start_index, end_index)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='auto_resize_dimensions')


# =============================================================================
# Freeze Pane Tools
# =============================================================================


@mcp.tool()
def freeze_panes(spreadsheet_id: str, sheet: SheetArg, rows: int = 0, cols: int = 0) -> str:
    """Set frozen row/column counts for a sheet; `rows=0, cols=0` clears freeze.

    Example:
        freeze_panes("abc123", "Sheet1", rows=1, cols=0)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        rows: Number of frozen rows from the top (0 clears row freeze).
        cols: Number of frozen columns from the left (0 clears column freeze).

    Returns:
        JSON {"success", "sheet_id", "title", "frozen_rows", "frozen_columns"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.freeze_panes(spreadsheet_id, sheet, rows=rows, cols=cols)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='freeze_panes')


@mcp.tool()
def get_freeze_panes(spreadsheet_id: str, sheet: SheetArg) -> str:
    """Return the current frozen row/column counts for a sheet.

    Example:
        get_freeze_panes("abc123", "Sheet1")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.

    Returns:
        JSON {"sheet_id", "title", "frozen_rows", "frozen_columns"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_freeze_panes(spreadsheet_id, sheet)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_freeze_panes')


# =============================================================================
# Notes Tools
# =============================================================================


@mcp.tool()
def set_note(spreadsheet_id: str, sheet: SheetArg, range_a1: RangeA1Arg, note: str = '') -> str:
    """Set a cell note over a range; an empty `note` clears it (set-with-empty).

    Example:
        set_note("abc123", "Sheet1", "B2", "Pulled from Q3 close")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        range_a1: A1 notation range scoped to `sheet` (e.g., "B2" or "B2:B10").
        note: Note text, or "" to clear.

    Returns:
        JSON {"success", "sheet_id", "title", "range", "cleared"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_note(spreadsheet_id, sheet, range_a1, note)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_note')


@mcp.tool()
def read_notes(spreadsheet_id: str, sheet: SheetArg, range_a1: RangeA1Arg = '') -> str:
    """Read notes for a range (or the whole sheet) as a 2D grid aligned to rows/cols.

    Example:
        read_notes("abc123", "Sheet1", "A1:D10")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        range_a1: A1 notation range scoped to `sheet`, or "" for the whole sheet.

    Returns:
        JSON {"sheet_id", "title", "range", "notes": [[...], ...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.read_notes(spreadsheet_id, sheet, range_a1 or None)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='read_notes')


# =============================================================================
# Filter Tools
# =============================================================================


@mcp.tool()
def set_basic_filter(spreadsheet_id: str, sheet: SheetArg, range_a1: RangeA1Arg = '') -> str:
    """Set (or, with an empty `range_a1`, clear) the basic filter on a sheet.

    Example:
        set_basic_filter("abc123", "Sheet1", "A1:F100")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        range_a1: A1 notation range scoped to `sheet`, or "" to clear (set-with-empty).

    Returns:
        JSON {"success", "sheet_id", "title", "cleared"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_basic_filter(spreadsheet_id, sheet, range_a1 or None)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_basic_filter')


@mcp.tool()
def set_filter_view(
    spreadsheet_id: str, sheet: SheetArg, view_title: str, range_a1: RangeA1Arg, filter_view_id: int = -1
) -> str:
    """Create a filter view, or update it in place when `filter_view_id` is given.

    Example:
        set_filter_view("abc123", "Sheet1", "Pass rows", "A1:F100")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        view_title: Display name for the filter view.
        range_a1: A1 notation range scoped to `sheet`.
        filter_view_id: Existing filter view id to update, or -1 to create new.

    Returns:
        JSON {"success", "sheet_id", "title", "filter_view_id", "view_title"}.
    """

    def body() -> str:
        client = get_client()
        view_id = None if filter_view_id < 0 else filter_view_id
        try:
            result = client.set_filter_view(spreadsheet_id, sheet, view_title, range_a1, filter_view_id=view_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_filter_view')


@mcp.tool()
def delete_filter_view(spreadsheet_id: str, filter_view_id: int) -> str:
    """Delete a filter view by id.

    Example:
        delete_filter_view("abc123", 99)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        filter_view_id: The filter view id (from set_filter_view).

    Returns:
        JSON {"success", "filter_view_id"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_filter_view(spreadsheet_id, filter_view_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_filter_view')


# =============================================================================
# Copy / Paste Tools
# =============================================================================


@mcp.tool()
def copy_paste(
    spreadsheet_id: str,
    sheet: SheetArg,
    source_range: SourceRangeArg,
    destination_range: DestinationRangeArg,
    paste_type: str = 'PASTE_FORMAT',
) -> str:
    """Copy formatting (or full `paste_type`) from one range to another on the same sheet.

    Example:
        copy_paste("abc123", "Sheet1", "B2:D2", "B3:D3")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id (source and destination share it).
        source_range: A1 notation range to copy from.
        destination_range: A1 notation range to copy to.
        paste_type: Sheets PasteType, e.g. "PASTE_FORMAT" (default), "PASTE_NORMAL".

    Returns:
        JSON {"success", "sheet_id", "title", "paste_type"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.copy_paste(spreadsheet_id, sheet, source_range, destination_range, paste_type=paste_type)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='copy_paste')


@mcp.tool()
def move_range(
    spreadsheet_id: str,
    sheet: SheetArg,
    source: str,
    destination: str | None = None,
    destination_index: int | None = None,
) -> str:
    """Move a same-sheet range (full cut) — open rows/cols or closed cells.

    Open spans use Sheets moveDimension (`B:D`, `5:10`). Closed ranges use
    cutPaste PASTE_NORMAL (`B2:D10`: values/formulas/formats/merges). Exactly
    one of `destination` or `destination_index`. Unlike copy_paste, the source
    is vacated / structurally relocated.

    An open span moves the **whole** column or row across every row/column of
    the sheet, not just the block you are looking at — on a live tab, plan the
    before/after indices first. A closed range moves only those cells.

    Examples:
        move_range("abc123", "Sheet1", "B:D", destination_index=5)
        move_range("abc123", "Sheet1", "5:10", destination="A20")
        move_range("abc123", "Sheet1", "B2:D10", destination="F2")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        source: A1 source (open column/row span or closed cell range).
        destination: A1 destination anchor (required for cells; optional for dims).
            For dimension moves it is the span to insert before ("C"/"C:C"/"C1"
            for columns, "10"/"10:10"/"A10" for rows).
        destination_index: 0-based insert-before index for row/column moves
            (0 = before column A / row 1). Sheets counts it against the grid
            **before** the source is removed, so a rightward/downward move
            settles that many positions earlier: "B:D" with
            destination_index=5 ends up starting at column C, not F. Rejected
            for cell-range moves, which need a `destination` cell.

    Returns:
        JSON with success, sheet_id, title, mode, source, and destination fields.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.move_range(
                spreadsheet_id,
                sheet,
                source,
                destination=destination,
                destination_index=destination_index,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='move_range')


# =============================================================================
# Dimension Group Tools
# =============================================================================


@mcp.tool()
def group_dimensions(spreadsheet_id: str, sheet: SheetArg, dimension: str, range_a1: RangeA1Arg) -> str:
    """Create a row or column dimension group over an open A1 span.

    Examples:
        - Group rows 2–10: group_dimensions("abc123", "Sheet1", "ROWS", "2:10")
        - Group columns B–D: group_dimensions("abc123", "Sheet1", "COLUMNS", "B:D")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS" or "COLUMNS".
        range_a1: Open A1 span scoped to `sheet` (e.g., "2:10", "B:D").

    Returns:
        JSON {"success", "sheet_id", "title", "dimension", "range_a1"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.group_dimensions(spreadsheet_id, sheet, dimension, range_a1)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='group_dimensions')


@mcp.tool()
def ungroup_dimensions(spreadsheet_id: str, sheet: SheetArg, dimension: str, range_a1: RangeA1Arg) -> str:
    """Remove one depth level from a dimension group over an open A1 span.

    Examples:
        - Ungroup rows 2–10: ungroup_dimensions("abc123", "Sheet1", "ROWS", "2:10")
        - Ungroup columns B–D: ungroup_dimensions("abc123", "Sheet1", "COLUMNS", "B:D")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS" or "COLUMNS".
        range_a1: Open A1 span scoped to `sheet` (e.g., "2:10", "B:D").

    Returns:
        JSON {"success", "sheet_id", "title", "dimension", "range_a1"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.ungroup_dimensions(spreadsheet_id, sheet, dimension, range_a1)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='ungroup_dimensions')


@mcp.tool()
def set_dimension_group_collapsed(
    spreadsheet_id: str,
    sheet: SheetArg,
    dimension: str,
    range_a1: RangeA1Arg,
    depth: int,
    collapsed: bool = True,
) -> str:
    """Collapse or expand a dimension group identified by range and depth.

    Example:
        set_dimension_group_collapsed("abc123", "Sheet1", "ROWS", "2:10", depth=1, collapsed=True)

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS" or "COLUMNS".
        range_a1: Open A1 span scoped to `sheet` (e.g., "2:10", "B:D").
        depth: Group depth (1 = outermost group for that span).
        collapsed: True to collapse, False to expand.

    Returns:
        JSON {"success", "sheet_id", "title", "dimension", "range_a1", "depth", "collapsed"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_dimension_group_collapsed(spreadsheet_id, sheet, dimension, range_a1, depth, collapsed)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_dimension_group_collapsed')


@mcp.tool()
def clear_dimension_groups(spreadsheet_id: str, sheet: SheetArg, dimension: str = '') -> str:
    """Delete all dimension groups on a sheet; optional dimension limits scope.

    Examples:
        - Clear all groups: clear_dimension_groups("abc123", "Sheet1")
        - Clear row groups only: clear_dimension_groups("abc123", "Sheet1", dimension="ROWS")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS", "COLUMNS", or "" for both (set-with-empty → None).

    Returns:
        JSON {"success", "sheet_id", "title", "cleared", "dimension"}.
    """

    def body() -> str:
        client = get_client()
        dim = dimension.strip() or None
        try:
            result = client.clear_dimension_groups(spreadsheet_id, sheet, dimension=dim)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='clear_dimension_groups')


@mcp.tool()
def list_dimension_groups(spreadsheet_id: str, sheet: SheetArg, dimension: str = '') -> str:
    """List normalized dimension groups on a sheet.

    Example:
        list_dimension_groups("abc123", "Sheet1", dimension="ROWS")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        dimension: "ROWS", "COLUMNS", or "" for both (set-with-empty → None).

    Returns:
        JSON {"sheet_id", "title", "groups": [...]}.
    """

    def body() -> str:
        client = get_client()
        dim = dimension.strip() or None
        try:
            result = client.list_dimension_groups(spreadsheet_id, sheet, dimension=dim)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_dimension_groups')


# =============================================================================
# Sheet Snapshot + Multi-Op Batching Tools
# =============================================================================


@mcp.tool()
def get_sheet_state(spreadsheet_id: str, sheet: SheetArg, include: str = '') -> str:
    """Return a snapshot of one sheet's structure, selected by `include` flags.

    Structure only: this returns no cell values and no cell formats. Read
    values with read_cells (or batch_read) and formats with get_format_regions.
    Nested GridRange fields (filter, protections, conditional_formats,
    named_ranges) are rewritten to sheet-scoped A1 strings.

    Example:
        get_sheet_state("abc123", "Sheet1", "freeze,hidden,protections")

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        include: Comma-separated subset of freeze, hidden, filter, protections,
            conditional_formats, named_ranges, validations, groups. Empty
            defaults to all except validations (which needs an extra API call).
            Allocated row_count/column_count are always returned.

    Returns:
        JSON {"sheet_id", "title", "row_count", "column_count", ...selected keys...}.
        Allocated row/column counts from gridProperties are always included
        regardless of `include`.
    """

    def body() -> str:
        client = get_client()
        wanted = [i.strip() for i in include.split(',') if i.strip()] or None
        try:
            result = client.get_sheet_state(spreadsheet_id, sheet, include=wanted)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_sheet_state')


@mcp.tool()
def batch_requests(spreadsheet_id: str, ops: BatchOpsArg) -> str:
    """Run typed workbook ops in one spreadsheets.batchUpdate call.

    Example:
        batch_requests("abc123", '[
          {"op": "freeze", "sheet": "Sheet1", "rows": 1, "cols": 0},
          {"op": "format", "sheet": "Sheet1", "range": "A1:E1", "format": {"bold": true}}
        ]')

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        ops: List of typed op dicts (native list or JSON string). Each has an
            "op" key selecting a builder: format, validation,
            conditional_format, protect, freeze, dimension_group, move_sheet,
            hide, row_height, auto_resize, named_range, note, basic_filter,
            copy_paste, or move_range.
            Common copyable shapes:
            - {"op": "format", "sheet": "Sheet1", "range": "A1:E1",
              "format": {"bold": true}}
            - {"op": "copy_paste", "sheet": "Sheet1", "source": "A1:B2",
              "destination": "D1:E2", "paste_type": "PASTE_FORMAT"}
            - {"op": "move_range", "sheet": "Sheet1", "source": "B:D",
              "destination_index": 5}
            Focused-tool parameter names (`range_a1`, `source_range`,
            `destination_range`) are also accepted. See the corresponding
            focused tool for optional fields, and the other workbook tools for
            less-common op shapes. A missing field fails with invalid_input
            naming the op and field.

    Returns:
        JSON {"success", "request_count", "replies": [...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_ops = _coerce_json_list(ops, 'ops')
            result = client.batch_requests(spreadsheet_id, parsed_ops)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='batch_requests')


# =============================================================================
# Chart Tools
# =============================================================================


@mcp.tool()
def create_chart(
    spreadsheet_id: str,
    sheet: SheetArg,
    chart_type: str,
    data_range: str = '',
    title: str = '',
    position_row: int = 0,
    position_col: int = 5,
    domain_column: int = 0,
    series_columns: str = '',
    width_pixels: int = 600,
    height_pixels: int = 400,
    orientation: str = 'COLUMNS',
    hidden_dimension_strategy: str = '',
    style: JsonObjectArg = '',
) -> str:
    """Create an embedded chart with MULTIPLE SERIES support.

    Examples:
        - Multi-series line chart (auto-detect all columns B-F as series):
          create_chart("abc", "Sheet1", "LINE", "Sheet1!A1:F10", "Stock Prices")

        - Explicit series columns (B=1, C=2, D=3, E=4 as separate lines):
          create_chart("abc", "Sheet1", "LINE", "A1:E10", "Comparison", 0, 7, 0, "1,2,3,4")

        - Pie chart (single series from column B):
          create_chart("abc", "Sheet1", "PIE", "A1:B5", "Distribution")

        - House-style colors on create:
          create_chart("abc", "Sheet1", "LINE", "A1:C10", "Actuals", style={
            "font_name": "Arial", "background_color": "#FFFFFF",
            "three_dimensional": False,
            "series": [{"index": 0, "color": "#5B9BD5"}, {"index": 1, "color": "#70AD47"}]
          })

    Chart Types:
        - BAR: Horizontal bars (multiple series = grouped bars)
        - COLUMN: Vertical bars (multiple series = grouped columns)
        - LINE: Line graph (multiple series = multiple lines, great for trends)
        - PIE: Circular chart (single series only)
        - AREA: Area chart, stacked by default (pass style={"stacked_type": "NONE"} to overlap)
        - SCATTER: X-Y scatter plot

    Stacking:
        BAR/COLUMN/AREA stack via style: create_chart(..., "COLUMN", style={"stacked_type": "STACKED"}).
        Values: NONE (NOT_STACKED), STACKED, PERCENT_STACKED.

    Multi-Series Example:
        Data: | Date | ONGC | BPCL | IOCL | NTPC | CIL |
        Range: "Sheet1!A1:F30"
        domain_column: 0 (Date column as X-axis)
        series_columns: "1,2,3,4,5" (or leave empty to auto-detect)
        Result: 5 lines on one chart, each representing a company

    Series line styling:
        Each style.series item requires exactly one selector: index,
        source_column, or source_row. Source coordinates are absolute zero-based
        sheet coordinates; source_column also accepts A1 letters, while
        series_columns remains relative to data_range. line_style or lineStyle
        accepts a dash string or {type, width}; line_width is the sibling width
        form. Unknown keys, both aliases together, and conflicting widths are
        rejected. Source selectors match existing BasicChartSeries ChartData
        source ranges; they are not native region-style fields, may patch
        multiple matches, and cannot create absent series for any unmatched
        source.

    Args:
        spreadsheet_id: The ID from the spreadsheet URL.
        sheet: Sheet title or numeric sheet_id where the chart will be placed.
        chart_type: BAR, LINE, PIE, AREA, COLUMN, or SCATTER.
        data_range: A1 notation of data range (e.g., "Sheet1!A1:F30").
        title: Chart title displayed at top.
        position_row: Row offset for chart placement (0-based).
        position_col: Column offset for chart placement (0=A, 5=F, 7=H).
        domain_column: Column index for X-axis labels (0=first column of range).
        series_columns: Comma-separated indices for series data (e.g., "1,2,3,4,5").
                       Empty = auto-detect all columns after domain_column.
        width_pixels: Overlay width in pixels (default 600).
        height_pixels: Overlay height in pixels (default 400).
        orientation: COLUMNS (categories in a column) or ROWS (categories across a
            row, e.g. dates as columns). domain_column/series_columns are relative
            indices along that axis.
        hidden_dimension_strategy: How the chart treats hidden/collapsed rows and
            columns: SHOW_ALL, SKIP_HIDDEN_ROWS_AND_COLUMNS, SKIP_HIDDEN_ROWS, or
            SKIP_HIDDEN_COLUMNS. Empty omits (Sheets default, usually skip hidden).
            Use SHOW_ALL so collapsing dimension groups does not sparsify the plot.
        style: Optional nested style object (native dict or JSON string). Colors are
            hex (#RRGGBB), RGB floats, or theme:NAME. Series line styles and
            selectors follow the strict forms above. See README Charts section.

    Returns:
        JSON with chart_id for later reference.
    """

    def body() -> str:
        client = get_client()

        # Parse series_columns string to list
        series_list = None
        if series_columns.strip():
            try:
                series_list = [int(x.strip()) for x in series_columns.split(',') if x.strip()]
            except ValueError:
                return _error_response(ValueError(f'invalid_input:series_columns {series_columns}'))

        try:
            parsed_style = _coerce_json_obj(style, 'style') if style not in ('', None) else None
            result = client.create_chart(
                spreadsheet_id=spreadsheet_id,
                sheet=sheet,
                chart_type=chart_type,
                data_range=data_range,
                title=title,
                position_row=position_row,
                position_col=position_col,
                domain_column=domain_column,
                series_columns=series_list,
                width_pixels=width_pixels,
                height_pixels=height_pixels,
                orientation=orientation,
                hidden_dimension_strategy=hidden_dimension_strategy or None,
                style=parsed_style,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_chart')


@mcp.tool()
def get_chart(spreadsheet_id: str, chart_id: int) -> str:
    """Load one chart with full normalized detail.

    Use list_charts for a lightweight id/title list; get_chart returns type,
    ranges, size, orientation, and raw_spec for update_chart planning.
    Colors inside raw_spec are rewritten to hex / theme:NAME for round-trip.
    For basic charts, normalized series items include index, source_range,
    optional source_column/source_row, target_axis, color, line_style, and
    line_width when present. raw_spec remains the complete source of truth.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        chart_id: The chart ID (from list_charts).

    Returns:
        JSON with chart_id, chart_type, title, data_range, orientation,
        domain_column, series_columns, hidden_dimension_strategy (when set),
        position, width_pixels, height_pixels, normalized series, and raw_spec
        when present. Series carries absolute source selector metadata, while
        data-range-relative series_columns carries offsets within data_range.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_chart(spreadsheet_id, chart_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_chart')


@mcp.tool()
def update_chart(
    spreadsheet_id: str,
    chart_id: int,
    title: str | None = None,
    chart_type: str | None = None,
    data_range: str | None = None,
    domain_column: int | None = None,
    series_columns: str | None = None,
    orientation: str | None = None,
    hidden_dimension_strategy: str | None = None,
    position_row: int | None = None,
    position_col: int | None = None,
    width_pixels: int | None = None,
    height_pixels: int | None = None,
    style: JsonObjectArg | None = None,
) -> str:
    """Partial chart update; omit any optional arg to keep the current value.

    Examples:
        - Rename only: update_chart("abc", 42, title="Q4 Revenue")
        - Resize only: update_chart("abc", 42, width_pixels=900, height_pixels=500)
        - Switch to row-oriented data: update_chart("abc", 42, orientation="ROWS")
        - Style only: update_chart("abc", 42, style={"font_name": "Arial",
          "series": [{"index": 0, "color": "#5B9BD5"}]})
        - Stack an existing chart: update_chart("abc", 42, style={"stacked_type": "STACKED"})

    Series line styling:
        Each style.series item requires exactly one selector: index,
        source_column, or source_row. Source coordinates are absolute zero-based
        sheet coordinates; source_column also accepts A1 letters, while
        series_columns remains relative to data_range. line_style or lineStyle
        accepts a dash string or {type, width}; line_width is the sibling width
        form. Unknown keys, both aliases together, and conflicting widths are
        rejected. Source selectors match existing BasicChartSeries ChartData
        source ranges; they are not native region-style fields, may patch
        multiple matches, and cannot create absent series for any unmatched
        source.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        chart_id: The chart ID (from list_charts or get_chart).
        title: New chart title; omit to keep.
        chart_type: BAR, LINE, PIE, AREA, COLUMN, or SCATTER; omit to keep.
        data_range: A1 notation of data range; omit to keep.
        domain_column: Category-axis index relative to data_range; omit to keep.
        series_columns: Comma-separated series indices (same as create_chart); omit to keep.
        orientation: COLUMNS or ROWS; omit to keep.
        hidden_dimension_strategy: SHOW_ALL / SKIP_HIDDEN_*; omit to keep.
        position_row: Anchor row (0-based); omit to keep.
        position_col: Anchor column (0-based); omit to keep.
        width_pixels: Overlay width; omit to keep.
        height_pixels: Overlay height; omit to keep.
        style: Nested style object (native dict or JSON string); omit to keep all
            visual fields. Empty object is a no-op keep. Series line styles and
            selectors follow the strict forms above. See README Charts section.

    Returns:
        JSON normalized chart summary after the update (same shape as get_chart),
        including normalized series source/style metadata for basic charts.
    """

    def body() -> str:
        client = get_client()
        kwargs: dict[str, Any] = {}
        if title is not None:
            kwargs['title'] = title
        if chart_type is not None:
            kwargs['chart_type'] = chart_type
        if data_range is not None:
            kwargs['data_range'] = data_range
        if domain_column is not None:
            kwargs['domain_column'] = domain_column
        if series_columns is not None:
            series_list = None
            if series_columns.strip():
                try:
                    series_list = [int(x.strip()) for x in series_columns.split(',') if x.strip()]
                except ValueError:
                    return _error_response(ValueError(f'invalid_input:series_columns {series_columns}'))
            kwargs['series_columns'] = series_list
        if orientation is not None:
            kwargs['orientation'] = orientation
        if hidden_dimension_strategy is not None:
            kwargs['hidden_dimension_strategy'] = hidden_dimension_strategy
        if position_row is not None:
            kwargs['position_row'] = position_row
        if position_col is not None:
            kwargs['position_col'] = position_col
        if width_pixels is not None:
            kwargs['width_pixels'] = width_pixels
        if height_pixels is not None:
            kwargs['height_pixels'] = height_pixels
        if style is not None:
            try:
                # Empty dict is a no-op keep (same as omit), not a clear-all.
                parsed = _coerce_json_obj(style, 'style')
                kwargs['style'] = parsed or {}
            except ValueError as exc:
                return _error_response(exc)

        try:
            result = client.update_chart(spreadsheet_id, chart_id, **kwargs)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='update_chart')


@mcp.tool()
def list_charts(spreadsheet_id: str) -> str:
    """List all charts in a spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.

    Returns:
        JSON list of charts with IDs, titles, and positions.
    """

    def body() -> str:
        client = get_client()
        result = client.list_charts(spreadsheet_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_charts')


@mcp.tool()
def delete_chart(spreadsheet_id: str, chart_id: int) -> str:
    """Delete a chart from the spreadsheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        chart_id: The ID of the chart (from list_charts).

    Returns:
        Success message.
    """

    def body() -> str:
        client = get_client()
        client.delete_chart(spreadsheet_id, chart_id)
        return json.dumps({'success': True, 'message': f"Chart {chart_id} deleted"})

    return _call(body, tool='delete_chart')


# =============================================================================
# Pivot Tools
# =============================================================================


@mcp.tool()
def list_pivots(spreadsheet_id: str, sheet: SheetArg = '') -> str:
    """List pivots in a spreadsheet, optionally on one sheet.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id; empty string scans all sheets.

    Returns:
        JSON list of pivot summaries (sheet, anchor, source).
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.list_pivots(spreadsheet_id, sheet)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_pivots')


@mcp.tool()
def get_pivot(spreadsheet_id: str, sheet: SheetArg, anchor: str) -> str:
    """Return the full pivot document at one anchor cell.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id where the pivot lives.
        anchor: One bare cell in A1 notation, such as B12 (no sheet prefix).

    Returns:
        JSON pivot document (source, rows, columns, values, filters, layout).
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_pivot(spreadsheet_id, sheet, anchor)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_pivot')


@mcp.tool()
def create_pivot(
    spreadsheet_id: str,
    sheet: SheetArg,
    anchor: str,
    source_range: PivotSourceRangeArg,
    rows: JsonListArg | None = None,
    columns: JsonListArg | None = None,
    values: JsonListArg | None = None,
    value_layout: str | None = None,
    filters: JsonListArg | None = None,
) -> str:
    """Create a grid-source pivot at one anchor cell.

    Pivot field payloads use the same vocabulary as get_pivot: source_range,
    value_layout, rows, columns, values, column, formula, summarize,
    calculated_display, group_rule, date_time, histogram, manual, group_limit,
    value_bucket, value_metadata, and filters (each filter entry may include
    visible_values, visible_by_default, and condition). destination_anchor and
    destination_sheet belong to update_pivot only (moving the pivot). Omit
    optional lists to start empty. Data-source pivots cannot be created here.

    Cross-tool behavior (also in server instructions): omit a key on update to
    keep it; a passed rows, columns, or values list replaces that whole list;
    filter on update patches one column; data-source pivots are read-only.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id where the pivot will be placed.
        anchor: One bare cell such as B12 for the pivot table's top-left cell.
        source_range: A1 range on the source sheet (e.g. A1:H100 or Sheet!A:H).
        rows: Row field definitions (native list or JSON array string).
        columns: Column field definitions (native list or JSON array string).
        values: Value field definitions (native list or JSON array string).
        value_layout: HORIZONTAL or VERTICAL layout for multiple value fields.
        filters: Filter criteria per source column (native list or JSON array).

    Returns:
        JSON pivot document after creation.
    """

    def body() -> str:
        client = get_client()
        try:
            kwargs: dict[str, Any] = {'source_range': source_range}
            if rows is not None:
                kwargs['rows'] = _coerce_json_list(rows, 'rows')
            if columns is not None:
                kwargs['columns'] = _coerce_json_list(columns, 'columns')
            if values is not None:
                kwargs['values'] = _coerce_json_list(values, 'values')
            if value_layout is not None:
                kwargs['value_layout'] = value_layout
            if filters is not None:
                kwargs['filters'] = _coerce_json_list(filters, 'filters')
            result = client.create_pivot(spreadsheet_id, sheet, anchor, **kwargs)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_pivot')


@mcp.tool()
def update_pivot(
    spreadsheet_id: str,
    sheet: SheetArg,
    anchor: str,
    source_range: OptionalPivotSourceRangeArg = None,
    rows: JsonListArg | None = None,
    columns: JsonListArg | None = None,
    values: JsonListArg | None = None,
    value_layout: str | None = None,
    filter: JsonObjectArg | None = None,
    destination_anchor: str | None = None,
    destination_sheet: str | int | None = None,
) -> str:
    """Update an existing grid-source pivot, optionally moving it.

    Field names match create_pivot and get_pivot: source_range, value_layout,
    rows, columns, values, column, formula, summarize, calculated_display,
    group_rule, date_time, histogram, manual, group_limit, value_bucket,
    value_metadata, and filter (one object with column, visible_values,
    visible_by_default, condition). Omit a key to keep it; rows, columns, or
    values each replace that whole list when passed; filter patches one source
    column. Data-source pivots are read-only.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id where the pivot currently lives.
        anchor: One bare cell such as B12 locating the pivot today.
        source_range: New source A1 range; omit to keep the current source.
        rows: Replaces the entire rows list when passed (native list or JSON).
        columns: Replaces the entire columns list when passed.
        values: Replaces the entire values list when passed.
        value_layout: HORIZONTAL or VERTICAL; omit to keep.
        filter: One filter patch object (native dict or JSON string); not filters.
        destination_anchor: One bare cell such as D20 when moving the pivot.
        destination_sheet: Target sheet title or numeric sheet_id when moving.

    Returns:
        JSON pivot document after the update.
    """

    def body() -> str:
        client = get_client()
        try:
            kwargs: dict[str, Any] = {}
            if source_range is not None:
                kwargs['source_range'] = source_range
            if rows is not None:
                kwargs['rows'] = _coerce_json_list(rows, 'rows')
            if columns is not None:
                kwargs['columns'] = _coerce_json_list(columns, 'columns')
            if values is not None:
                kwargs['values'] = _coerce_json_list(values, 'values')
            if value_layout is not None:
                kwargs['value_layout'] = value_layout
            if filter is not None:
                kwargs['filter_patch'] = _coerce_pivot_filter(filter)
            if destination_anchor is not None:
                kwargs['destination_anchor'] = destination_anchor
            if destination_sheet is not None:
                kwargs['destination_sheet'] = destination_sheet
            result = client.update_pivot(spreadsheet_id, sheet, anchor, **kwargs)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='update_pivot')


@mcp.tool()
def delete_pivot(spreadsheet_id: str, sheet: SheetArg, anchor: str) -> str:
    """Delete a grid-source pivot by clearing its anchor cell.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id where the pivot lives.
        anchor: One bare cell such as B12.

    Returns:
        JSON success payload with sheet_id, title, and anchor.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_pivot(spreadsheet_id, sheet, anchor)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_pivot')


# =============================================================================
# Data Operation Tools
# =============================================================================


@mcp.tool()
def sort_range(
    spreadsheet_id: str,
    sheet: SheetArg,
    start_row: int,
    end_row: int,
    start_col: StartColArg,
    end_col: EndColArg,
    sort_column: int,
    ascending: bool = True,
) -> str:
    """Sort data in a range by a column.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        start_row: Starting row index (0-based).
        end_row: Ending row index (exclusive).
        start_col: Starting column index (0-based).
        end_col: Ending column index (exclusive).
        sort_column: Column index to sort by (0-based, relative to range).
        ascending: True for A-Z/0-9, False for Z-A/9-0.

    Returns:
        JSON {"success", "sheet_id", "title"}.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.sort_range(
                spreadsheet_id,
                sheet,
                start_row,
                end_row,
                start_col,
                end_col,
                sort_column,
                ascending,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='sort_range')


@mcp.tool()
def find_replace(
    spreadsheet_id: str,
    find: str,
    replace: str,
    sheet: SheetArg = '',
    match_case: bool = False,
    match_entire_cell: bool = False,
    include_formulas: bool = False,
    range_a1: RangeA1Arg = '',
) -> str:
    """Find and replace text across the spreadsheet, a sheet, or a bare A1 range.

    Formula cells are skipped unless ``include_formulas`` is true. When ``range``
    (bare A1) is set, ``sheet`` is required; do not put ``Sheet!`` in the range.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        find: Text to search for.
        replace: Text to replace with.
        sheet: Sheet title or numeric sheet_id; empty string means all sheets
            when range is empty. Note that sheet id 0 targets the first sheet —
            it is not "empty". Required when range is non-empty.
        match_case: Case-sensitive matching.
        match_entire_cell: Only match if cell equals find text exactly.
        include_formulas: When true, also search/replace inside formula cells.
        range_a1: Optional bare A1 window on ``sheet`` (e.g. "K2:CJ400"). Empty
            keeps sheet-wide or all-sheets scope.

    Returns:
        JSON with number of occurrences changed.
    """

    def body() -> str:
        client = get_client()
        try:
            # Pass `sheet` through untouched: the client distinguishes empty
            # (all sheets) from a falsy-but-valid id 0, which `or None` would
            # silently widen into an unrecoverable all-sheets replace.
            result = client.find_replace(
                spreadsheet_id,
                find,
                replace,
                sheet=sheet,
                match_case=match_case,
                match_entire_cell=match_entire_cell,
                include_formulas=include_formulas,
                range_a1=range_a1,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='find_replace')


@mcp.tool()
def get_last_row(spreadsheet_id: str, sheet: SheetArg, column: str = 'A') -> str:
    """Find the last row with data in a column.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        sheet: Sheet title or numeric sheet_id.
        column: Column letter to check (default "A").

    Returns:
        JSON with the last row number (1-based).
    """

    def body() -> str:
        client = get_client()
        try:
            last_row = client.get_last_row(spreadsheet_id, sheet, column)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps({'last_row': last_row, 'sheet': sheet, 'column': column})

    return _call(body, tool='get_last_row')


# =============================================================================
# Sharing Tools
# =============================================================================


@mcp.tool()
def share_spreadsheet(
    spreadsheet_id: str,
    email: str = '',
    role: str = 'reader',
    make_public: bool = False,
) -> str:
    """Share a spreadsheet with someone or make it publicly accessible.

    Args:
        spreadsheet_id: The ID of the spreadsheet.
        email: Email address to share with (optional if make_public=True).
        role: Permission level - "reader", "writer", or "commenter".
        make_public: If True, makes spreadsheet accessible to anyone with link.

    Returns:
        JSON with sharing result.
    """

    def body() -> str:
        client = get_client()
        result = client.share_spreadsheet(
            spreadsheet_id=spreadsheet_id,
            email=email if email else None,
            role=role,
            make_public=make_public,
        )
        return json.dumps(result, indent=2)

    return _call(body, tool='share_spreadsheet')


# =============================================================================
# Apps Script Tools
# =============================================================================


@mcp.tool()
def get_script_project(script_id: str = '', spreadsheet_id: str = '') -> str:
    """Get Apps Script project metadata, addressed by script_id or spreadsheet_id.

    Example:
        get_script_project(spreadsheet_id="abc123")

    Args:
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.

    Returns:
        JSON {"script_id", "title", "parent_id", "create_time", "update_time"}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.get_project(script_id=script_id, spreadsheet_id=spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_script_project')


@mcp.tool()
def create_script_project(title: str = '') -> str:
    """Create a new standalone Apps Script project (not bound to any spreadsheet).

    Example:
        create_script_project("My Automation")

    Args:
        title: Display title for the new project.

    Returns:
        JSON {"script_id", "title", "parent_id", "create_time", "update_time"}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.create_project(title=title)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_script_project')


@mcp.tool()
def create_bound_script(spreadsheet_id: str, title: str = '') -> str:
    """Create a new container-bound Apps Script project under a spreadsheet.

    Records the `spreadsheet_id -> script_id` mapping so later Apps Script
    tools can address this project by `spreadsheet_id` alone. Use
    `get_bound_script_id` first to check whether the spreadsheet already
    has a bound script.

    Example:
        create_bound_script("abc123", "Sheet Automation")

    Args:
        spreadsheet_id: The ID of the spreadsheet to bind the project to.
        title: Display title for the new project.

    Returns:
        JSON {"script_id", "title", "parent_id", "create_time", "update_time"}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.create_bound_project(spreadsheet_id, title=title)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_bound_script')


@mcp.tool()
def register_bound_script(spreadsheet_id: str, script_id: str) -> str:
    """Record a `spreadsheet_id -> script_id` mapping for a pre-existing bound script.

    Use for scripts created outside these tools (e.g. via the Apps Script
    editor's "Container-bound script" UI) so subsequent tools can address
    them by `spreadsheet_id` alone.

    Example:
        register_bound_script("abc123", "script_xyz")

    Args:
        spreadsheet_id: The ID of the spreadsheet the script is bound to.
        script_id: The existing Apps Script project id to map.

    Returns:
        JSON {"success", "spreadsheet_id", "script_id"}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.register_bound_script(spreadsheet_id, script_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='register_bound_script')


@mcp.tool()
def get_bound_script_id(spreadsheet_id: str) -> str:
    """Return the Apps Script project id bound to a spreadsheet, if any.

    Example:
        get_bound_script_id("abc123")

    Args:
        spreadsheet_id: The ID of the spreadsheet.

    Returns:
        JSON {"script_id"}, or a failure payload if no script is bound.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.get_bound_script_id(spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_bound_script_id')


@mcp.tool()
def list_script_files(script_id: str = '', spreadsheet_id: str = '', include_source: bool = False) -> str:
    """List files in an Apps Script project, addressed by script_id or spreadsheet_id.

    Example:
        list_script_files(spreadsheet_id="abc123")

    Args:
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.
        include_source: When True, include each file's full `source` text.

    Returns:
        JSON {"script_id", "files": [{"name", "type"[, "source"]}, ...]}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.list_files(
                script_id=script_id, spreadsheet_id=spreadsheet_id, include_source=include_source
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='list_script_files')


@mcp.tool()
def get_script_file(name: str, script_id: str = '', spreadsheet_id: str = '') -> str:
    """Get one Apps Script file's full source by name.

    Example:
        get_script_file("Code", spreadsheet_id="abc123")

    Args:
        name: File name (no extension), e.g. "Code" or "appsscript".
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.

    Returns:
        JSON {"name", "type", "source"}, or a failure payload if not found.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.get_file(name, script_id=script_id, spreadsheet_id=spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_script_file')


@mcp.tool()
def upsert_script_files(files: JsonListArg, script_id: str = '', spreadsheet_id: str = '') -> str:
    """Create or update Apps Script files by name (read-modify-write; no raw replace).

    Every other file in the project (including the required `appsscript`
    manifest) is preserved untouched.

    Example:
        upsert_script_files(
            '[{"name": "Code", "type": "SERVER_JS", "source": "function main() {}"}]',
            spreadsheet_id="abc123",
        )

    Args:
        files: List of {"name", "type", "source"} dicts (native list or JSON
            string). `type` is one of SERVER_JS, HTML, JSON. `source` defaults
            to "" if omitted.
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.

    Returns:
        JSON {"success", "script_id", "files": [{"name", "type"}, ...]}.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            parsed_files = _coerce_json_list(files, 'files')
            result = client.upsert_files(parsed_files, script_id=script_id, spreadsheet_id=spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='upsert_script_files')


@mcp.tool()
def delete_script_files(names: JsonListArg, script_id: str = '', spreadsheet_id: str = '') -> str:
    """Delete Apps Script files by name (read-modify-write; refuses the manifest).

    Example:
        delete_script_files('["Scratch"]', spreadsheet_id="abc123")

    Args:
        names: List of file names to delete (native list or JSON string).
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.

    Returns:
        JSON {"success", "script_id", "deleted", "files": [{"name", "type"}, ...]},
        or a failure payload if a name is unknown or is the manifest.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            parsed_names = _coerce_json_list(names, 'names')
            result = client.delete_files(parsed_names, script_id=script_id, spreadsheet_id=spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_script_files')


@mcp.tool()
def rename_script_file(old_name: str, new_name: str, script_id: str = '', spreadsheet_id: str = '') -> str:
    """Rename one Apps Script file (read-modify-write; preserves every other file).

    Example:
        rename_script_file("Old", "New", spreadsheet_id="abc123")

    Args:
        old_name: Current file name.
        new_name: New file name.
        script_id: Apps Script project id, if known.
        spreadsheet_id: Spreadsheet id to resolve a bound script id from,
            when `script_id` is not given.

    Returns:
        JSON {"success", "script_id", "old_name", "new_name", "files": [...]},
        or a failure payload if `old_name` is missing or `new_name` collides.
    """

    def body() -> str:
        client = get_appscript_client()
        try:
            result = client.rename_file(old_name, new_name, script_id=script_id, spreadsheet_id=spreadsheet_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='rename_script_file')


# =============================================================================
# Async job polling
# =============================================================================


@mcp.tool()
def get_async_result(job_id: str) -> str:
    """Poll a long-running tool job started when a prior call returned job_pending.

    Blocks up to the soft timeout waiting for completion. If still running,
    returns job_pending again, including ``stage`` and ``write_accepted`` once
    the job has recorded them. confirm_unread keeps this job_id: the write was
    sent but the confirmation read timed out. Do not re-invoke the original tool.

    Args:
        job_id: UUID from a job_pending reply.

    Returns:
        While still running after the wait: job_pending JSON. When done: the
        original tool result string. When failed: the preserved body payload
        when present, otherwise stable success/code/message JSON. Unknown jobs
        also return stable success/code/message JSON.
    """
    started = time.monotonic()

    def body() -> tuple[str, CallStatus]:
        """Wait for the job and map its snapshot to (payload, log status)."""
        info = wait_job(job_id, soft_timeout_sec=_soft_timeout_sec())
        code = info.get('code')
        if info.get('status') == 'done':
            result = info['result']
            return (result if isinstance(result, str) else json.dumps(result)), 'ok'
        if code == 'confirm_unread' or info.get('status') == 'confirm_unread':
            return json.dumps(info), 'wait'
        if code == 'job_pending':
            return json.dumps(info), 'wait'
        if code == 'job_failed' and 'result' in info:
            payload = info['result']
            return (payload if isinstance(payload, str) else json.dumps(payload)), 'fail'
        return json.dumps(info), 'fail'

    # Sync path: tool_guard only — do NOT wrap with run_job soft-timeout. It is
    # called without `tool=` so this function owns its log line: the status must
    # describe the job it delivered, not merely that the poll itself worked.
    outcome = run_tool(body)
    if isinstance(outcome, dict) and 'error' in outcome:
        payload, status = json.dumps(outcome), 'fail'
    else:
        payload, status = outcome
    log_tool_call(
        tool='get_async_result',
        status=status,
        duration_ms=int((time.monotonic() - started) * 1000),
        summary=f'job={job_id[:8]}',
    )
    return payload


# =============================================================================
# Main Entry Point
# =============================================================================


def run_server() -> None:
    """Serve Google Sheets tools over FastMCP's HTTP transport."""
    host = os.environ.get('MCP_HTTP_HOST', '0.0.0.0')  # nosec B104
    port = int(os.environ.get('MCP_HTTP_PORT', '9191'))
    run_http(mcp, host=host, port=port)


if __name__ == '__main__':
    run_server()
