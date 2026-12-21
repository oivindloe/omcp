# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Pivot locate, normalize, build, and merge helpers for Google Sheets MCP."""

import copy
import re
from dataclasses import dataclass
from typing import Any

from .ranges import (
    _A1_CELL,
    _DIM_COLS,
    _DIM_ROWS,
    GridRange,
    _parse_cell,
    a1_to_api_grid_range,
    api_grid_range_to_a1,
    column_letters_to_index,
    format_grid_range_a1,
    parse_a1_grid_range,
    resolve_sheet_id,
    strip_sheet_from_a1,
)
from .read_plan import qualified_range

_VALUE_LAYOUT = frozenset({'HORIZONTAL', 'VERTICAL'})
_SORT_ORDER = frozenset({'ASCENDING', 'DESCENDING'})
_CALCULATED_DISPLAY = frozenset({'PERCENT_OF_ROW_TOTAL', 'PERCENT_OF_COLUMN_TOTAL', 'PERCENT_OF_GRAND_TOTAL'})
_COLUMN_SUMMARIZE = frozenset(
    {
        'SUM',
        'COUNTA',
        'COUNT',
        'COUNTUNIQUE',
        'AVERAGE',
        'MAX',
        'MIN',
        'MEDIAN',
        'PRODUCT',
        'STDEV',
        'STDEVP',
        'VAR',
        'VARP',
        'CUSTOM',
        'NONE',
    }
)
_FORMULA_SUMMARIZE = frozenset({'SUM', 'CUSTOM'})
_DATE_TIME_TYPES = frozenset(
    {
        'SECOND',
        'MINUTE',
        'HOUR',
        'HOUR_MINUTE',
        'HOUR_MINUTE_AMPM',
        'DAY_OF_WEEK',
        'DAY_OF_YEAR',
        'DAY_OF_MONTH',
        'DAY_MONTH',
        'MONTH',
        'QUARTER',
        'YEAR',
        'YEAR_MONTH',
        'YEAR_QUARTER',
        'YEAR_MONTH_DAY',
    }
)
_CONDITION_TYPES = frozenset(
    {
        'NUMBER_GREATER',
        'NUMBER_GREATER_THAN_EQ',
        'NUMBER_LESS',
        'NUMBER_LESS_THAN_EQ',
        'NUMBER_EQ',
        'NUMBER_NOT_EQ',
        'NUMBER_BETWEEN',
        'NUMBER_NOT_BETWEEN',
        'TEXT_CONTAINS',
        'TEXT_NOT_CONTAINS',
        'TEXT_STARTS_WITH',
        'TEXT_ENDS_WITH',
        'TEXT_EQ',
        'TEXT_NOT_EQ',
        'TEXT_IS_EMAIL',
        'TEXT_IS_URL',
        'DATE_EQ',
        'DATE_BEFORE',
        'DATE_AFTER',
        'DATE_ON_OR_BEFORE',
        'DATE_ON_OR_AFTER',
        'DATE_BETWEEN',
        'DATE_NOT_BETWEEN',
        'DATE_NOT_EQ',
        'DATE_IS_VALID',
        'ONE_OF_RANGE',
        'ONE_OF_LIST',
        'BLANK',
        'NOT_BLANK',
        'CUSTOM_FORMULA',
        'BOOLEAN',
        'FILTER_EXPRESSION',
    }
)
_DOCUMENT_KEYS = frozenset({'source_range', 'rows', 'columns', 'values', 'value_layout', 'filters', 'source_kind'})
_GROUP_KEYS = frozenset(
    {
        'column',
        'show_totals',
        'sort_order',
        'value_bucket',
        'repeat_headings',
        'label',
        'group_rule',
        'group_limit',
        'value_metadata',
        'data_source_column',
    }
)
_VALUE_KEYS = frozenset({'column', 'formula', 'summarize', 'name', 'calculated_display', 'data_source_column'})
_FILTER_KEYS = frozenset({'column', 'criteria', 'data_source_column'})
_CRITERIA_KEYS = frozenset({'visible_values', 'visible_by_default', 'condition'})
_CONDITION_KEYS = frozenset({'type', 'values'})
_STRIP_DOLLARS_COL = re.compile(r'\$?([A-Za-z]+)\$?')
_STRIP_DOLLARS_CELL = re.compile(r'^\$?([A-Za-z]+)\$?(\d+)$')


def _column_letter(index: int) -> str:
    """Convert a 0-based column index to A1 letters (0 -> A)."""
    if index < 0:
        raise ValueError(f'invalid_column_index:{index}')
    n = index + 1
    letters: list[str] = []
    while n:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord('A') + rem))
    return ''.join(reversed(letters))


def anchor_a1(row_index: int, column_index: int) -> str:
    """Bare uppercase A1 for a 0-based cell. Uses format_grid_range_a1 of a 1x1 grid."""
    grid = GridRange(
        sheet_id=0,
        start_row=row_index,
        end_row=row_index + 1,
        start_col=column_index,
        end_col=column_index + 1,
    )
    return format_grid_range_a1(grid)


def iter_pivot_cells(block: dict) -> list[tuple[int, int, dict]]:
    """Absolute (row_index, column_index, pivotTable) for each cell whose pivotTable is a dict.

    startRow and startColumn default to 0. Cells without pivotTable are ignored.
    """
    start_row = int(block.get('startRow') or 0)
    start_col = int(block.get('startColumn') or 0)
    found: list[tuple[int, int, dict]] = []
    for row_offset, row in enumerate(block.get('rowData') or []):
        for col_offset, cell in enumerate(row.get('values') or []):
            pivot = cell.get('pivotTable') if isinstance(cell, dict) else None
            if isinstance(pivot, dict):
                found.append((start_row + row_offset, start_col + col_offset, pivot))
    return found


def _extended_to_agent(value: object) -> object:
    """Unwrap one Sheets ExtendedValue to a scalar, or wrap the API object."""
    if not isinstance(value, dict):
        return value
    if set(value.keys()) == {'stringValue'} and isinstance(value.get('stringValue'), str):
        return value['stringValue']
    if set(value.keys()) == {'numberValue'} and isinstance(value.get('numberValue'), (int, float)):
        return value['numberValue']
    if set(value.keys()) == {'boolValue'} and isinstance(value.get('boolValue'), bool):
        return value['boolValue']
    if 'errorValue' in value or 'formulaValue' in value:
        return {'extended_value': value}
    return {'extended_value': value}


def _source_start_column(source: dict[str, Any]) -> int:
    """0-based source start column; API omission means column 0."""
    raw = source.get('startColumnIndex')
    return int(raw) if raw is not None else 0


def _offset_to_column(offset: int, source: dict[str, Any]) -> str | None:
    """Map sourceColumnOffset to a column letter; negative sums omit the letter."""
    index = _source_start_column(source) + offset
    if index < 0:
        return None
    return _column_letter(index)


def _read_enum(token: object) -> str | None:
    """Omit absent or UNSPECIFIED enum tokens on read."""
    if not isinstance(token, str):
        return None
    if token == 'UNSPECIFIED' or token.endswith('_UNSPECIFIED'):  # nosec B105
        return None
    return token


def _normalize_condition_values(values: object) -> list[object]:
    """Normalize BooleanCondition values for the agent document."""
    if not isinstance(values, list):
        return []
    out: list[object] = []
    for entry in values:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, dict) and set(entry.keys()) == {'userEnteredValue'}:
            inner = entry.get('userEnteredValue')
            if isinstance(inner, str):
                out.append(inner)
            else:
                out.append({'extended_value': entry})
        else:
            out.append({'extended_value': entry})
    return out


def _normalize_filter_criteria(criteria: dict[str, Any]) -> dict[str, Any]:
    """Map one API FilterCriteria object to agent criteria."""
    out: dict[str, Any] = {}
    if 'visibleValues' in criteria:
        visible = criteria['visibleValues']
        out['visible_values'] = list(visible) if isinstance(visible, list) else []
    if 'visibleByDefault' in criteria:
        out['visible_by_default'] = criteria['visibleByDefault']
    condition = criteria.get('condition')
    if isinstance(condition, dict):
        cond_out: dict[str, Any] = {}
        if 'type' in condition:
            cond_out['type'] = condition['type']
        if 'values' in condition:
            cond_out['values'] = _normalize_condition_values(condition['values'])
        out['condition'] = cond_out
    return out


def _normalize_value_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    """Normalize a pivot group valueBucket for the agent document."""
    out: dict[str, Any] = {}
    if 'valuesIndex' in bucket:
        out['values_index'] = bucket['valuesIndex']
    buckets = bucket.get('buckets')
    if isinstance(buckets, list):
        out['buckets'] = [_extended_to_agent(item) for item in buckets]
    return out


def _normalize_group_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Normalize one API PivotGroupRule to agent group_rule keys."""
    out: dict[str, Any] = {}
    date_time = rule.get('dateTimeRule')
    if isinstance(date_time, dict) and 'type' in date_time:
        out['date_time'] = {'type': date_time['type']}
    histogram = rule.get('histogramRule')
    if isinstance(histogram, dict):
        hist_out: dict[str, Any] = {}
        if 'interval' in histogram:
            hist_out['interval'] = histogram['interval']
        if 'start' in histogram:
            hist_out['start'] = histogram['start']
        if 'end' in histogram:
            hist_out['end'] = histogram['end']
        if hist_out:
            out['histogram'] = hist_out
    manual = rule.get('manualRule')
    if isinstance(manual, dict):
        groups_out: list[dict[str, Any]] = []
        for group in manual.get('groups') or []:
            if not isinstance(group, dict):
                continue
            entry: dict[str, Any] = {}
            group_name = group.get('groupName')
            if isinstance(group_name, dict):
                entry['name'] = _extended_to_agent(group_name)
            items = group.get('items')
            if isinstance(items, list):
                entry['items'] = [_extended_to_agent(item) for item in items]
            groups_out.append(entry)
        if groups_out:
            out['manual'] = {'groups': groups_out}
    return out


def _normalize_group_limit(limit: dict[str, Any]) -> dict[str, Any]:
    """Normalize pivot group groupLimit for the agent document."""
    out: dict[str, Any] = {}
    if 'countLimit' in limit:
        out['count_limit'] = limit['countLimit']
    if 'applyOrder' in limit:
        out['apply_order'] = limit['applyOrder']
    return out


def _normalize_value_metadata(items: list[Any]) -> list[dict[str, Any]]:
    """Normalize pivot group valueMetadata entries."""
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        if 'value' in item:
            entry['value'] = _extended_to_agent(item['value'])
        if 'collapsed' in item:
            entry['collapsed'] = item['collapsed']
        out.append(entry)
    return out


def _normalize_group(group: dict[str, Any], source: dict[str, Any], *, is_data_source: bool) -> dict[str, Any]:
    """Normalize one pivot row/column group for the agent document."""
    out: dict[str, Any] = {}
    if is_data_source:
        ref = group.get('dataSourceColumnReference')
        if isinstance(ref, dict) and 'name' in ref:
            out['data_source_column'] = ref['name']
    else:
        if 'sourceColumnOffset' in group:
            column = _offset_to_column(int(group['sourceColumnOffset']), source)
            if column is not None:
                out['column'] = column
    if 'showTotals' in group:
        out['show_totals'] = group['showTotals']
    sort_order = _read_enum(group.get('sortOrder'))
    if sort_order is not None:
        out['sort_order'] = sort_order
    value_bucket = group.get('valueBucket')
    if isinstance(value_bucket, dict):
        out['value_bucket'] = _normalize_value_bucket(value_bucket)
    if 'repeatHeadings' in group:
        out['repeat_headings'] = group['repeatHeadings']
    if 'label' in group:
        out['label'] = group['label']
    group_rule = group.get('groupRule')
    if isinstance(group_rule, dict):
        normalized_rule = _normalize_group_rule(group_rule)
        if normalized_rule:
            out['group_rule'] = normalized_rule
    group_limit = group.get('groupLimit')
    if isinstance(group_limit, dict):
        out['group_limit'] = _normalize_group_limit(group_limit)
    metadata = group.get('valueMetadata')
    if isinstance(metadata, list):
        out['value_metadata'] = _normalize_value_metadata(metadata)
    return out


def _normalize_value(value: dict[str, Any], source: dict[str, Any], *, is_data_source: bool) -> dict[str, Any]:
    """Normalize one pivot value field for the agent document."""
    out: dict[str, Any] = {}
    if is_data_source:
        ref = value.get('dataSourceColumnReference')
        if isinstance(ref, dict) and 'name' in ref:
            out['data_source_column'] = ref['name']
    else:
        if 'sourceColumnOffset' in value:
            column = _offset_to_column(int(value['sourceColumnOffset']), source)
            if column is not None:
                out['column'] = column
    if 'formula' in value:
        out['formula'] = value['formula']
    summarize = _read_enum(value.get('summarizeFunction'))
    if summarize is not None:
        out['summarize'] = summarize
    if 'name' in value:
        out['name'] = value['name']
    calculated = _read_enum(value.get('calculatedDisplayType'))
    if calculated is not None:
        out['calculated_display'] = calculated
    return out


def _filter_spec_to_agent(
    spec: dict[str, Any],
    source: dict[str, Any],
    *,
    is_data_source: bool,
) -> tuple[str, dict[str, Any]]:
    """Return dedupe key and one agent filter entry for a filterSpec."""
    if is_data_source:
        ref = spec.get('dataSourceColumnReference')
        name = ref.get('name') if isinstance(ref, dict) else ''
        key = str(name)
        item: dict[str, Any] = {'data_source_column': name}
    else:
        offset = int(spec.get('columnOffsetIndex', 0))
        column = _offset_to_column(offset, source)
        key = (column or '').upper()
        item = {'column': column or ''}
    criteria = spec.get('filterCriteria')
    if isinstance(criteria, dict):
        item['criteria'] = _normalize_filter_criteria(criteria)
    else:
        item['criteria'] = {}
    return key, item


def _criteria_map_to_filters(
    criteria_map: dict[str, Any],
    source: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build agent filters from the deprecated criteria map."""
    filters: list[dict[str, Any]] = []
    for key in sorted(criteria_map.keys(), key=lambda text: int(text)):
        crit = criteria_map[key]
        if not isinstance(crit, dict):
            continue
        offset = int(key)
        column = _offset_to_column(offset, source)
        filters.append(
            {
                'column': column or '',
                'criteria': _normalize_filter_criteria(crit),
            }
        )
    return filters


def _normalize_filters(
    pivot_table: dict[str, Any],
    source: dict[str, Any],
    *,
    is_data_source: bool,
) -> list[dict[str, Any]]:
    """Normalize pivot filters from filterSpecs or the deprecated criteria map."""
    if 'filterSpecs' in pivot_table:
        specs = pivot_table['filterSpecs']
        if not isinstance(specs, list):
            return []
        ordered: dict[str, dict[str, Any]] = {}
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            key, item = _filter_spec_to_agent(spec, source, is_data_source=is_data_source)
            if key in ordered:
                del ordered[key]
            ordered[key] = item
        return list(ordered.values())
    criteria = pivot_table.get('criteria')
    if isinstance(criteria, dict) and criteria:
        return _criteria_map_to_filters(criteria, source)
    return []


def _normalize_data_execution_status(status: dict[str, Any]) -> dict[str, Any]:
    """Pass through data execution status with snake_case keys when present."""
    out: dict[str, Any] = {}
    if 'state' in status:
        out['state'] = status['state']
    if 'errorCode' in status:
        out['error_code'] = status['errorCode']
    if 'errorMessage' in status:
        out['error_message'] = status['errorMessage']
    if 'lastRefreshTime' in status:
        out['last_refresh_time'] = status['lastRefreshTime']
    return out


def _grid_source_range(source: dict[str, Any], titles_by_id: dict[int, str]) -> str:
    """Qualified or bare A1 for a grid pivot source range."""
    bare = api_grid_range_to_a1(source) if source else ''
    if not bare:
        return ''
    sheet_id = source.get('sheetId')
    if sheet_id is None:
        return bare
    title = titles_by_id.get(int(sheet_id))
    if not title:
        return bare
    return qualified_range(title, bare)


def normalize_pivot(pivot_table: dict, *, titles_by_id: dict[int, str]) -> dict:
    """Agent body without sheet_id, title, anchor, or raw."""
    data_source_id = pivot_table.get('dataSourceId')
    is_data_source = isinstance(data_source_id, str) and data_source_id != ''
    source = pivot_table.get('source') if isinstance(pivot_table.get('source'), dict) else {}

    out: dict[str, Any] = {
        'rows': [
            _normalize_group(item, source, is_data_source=is_data_source)
            for item in pivot_table.get('rows') or []
            if isinstance(item, dict)
        ],
        'columns': [
            _normalize_group(item, source, is_data_source=is_data_source)
            for item in pivot_table.get('columns') or []
            if isinstance(item, dict)
        ],
        'values': [
            _normalize_value(item, source, is_data_source=is_data_source)
            for item in pivot_table.get('values') or []
            if isinstance(item, dict)
        ],
        'filters': _normalize_filters(pivot_table, source, is_data_source=is_data_source),
    }

    if is_data_source:
        out['source_kind'] = 'data_source'
        out['data_source_id'] = data_source_id
        status = pivot_table.get('dataExecutionStatus')
        out['data_execution_status'] = _normalize_data_execution_status(status) if isinstance(status, dict) else {}
    else:
        out['source_kind'] = 'grid'
        out['source_range'] = _grid_source_range(source, titles_by_id)

    layout = pivot_table.get('valueLayout')
    read_layout = _read_enum(layout) if isinstance(layout, str) else None
    out['value_layout'] = read_layout if read_layout is not None else 'HORIZONTAL'

    return out


def list_entry(sheet_id: int, title: str, anchor: str, document: dict) -> dict:
    """One list_pivots entry from a normalized body."""
    entry: dict[str, Any] = {
        'sheet_id': sheet_id,
        'title': title,
        'anchor': anchor,
        'source_kind': document.get('source_kind', 'grid'),
        'value_layout': document.get('value_layout', 'HORIZONTAL'),
        'row_count': len(document.get('rows') or []),
        'column_count': len(document.get('columns') or []),
        'value_count': len(document.get('values') or []),
        'filter_count': len(document.get('filters') or []),
    }
    if entry['source_kind'] == 'data_source':
        if 'data_source_id' in document:
            entry['data_source_id'] = document['data_source_id']
    elif 'source_range' in document:
        entry['source_range'] = document['source_range']
    return entry


def _require_int(value: object, field: str) -> int:
    """Return value when it is an int. Reject bools before the int check."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'invalid_input:{field}')
    return value


def _require_number(value: object, field: str) -> int | float:
    """Return a numeric value; reject bools and non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'invalid_input:{field}')
    return value


def _require_bool(value: object, field: str) -> bool:
    """Return value when it is a bool."""
    if not isinstance(value, bool):
        raise ValueError(f'invalid_input:{field}')
    return value


def _require_list(value: object, label: str) -> list[Any]:
    """Require a JSON list for document list fields."""
    if not isinstance(value, list):
        raise ValueError(f'invalid_input:{label} must be a JSON list')
    return value


def _reject_unspecified(token: str, field: str) -> str:
    """Reject UNSPECIFIED enum tokens on write."""
    if token == 'UNSPECIFIED' or token.endswith('_UNSPECIFIED'):  # nosec B105
        raise ValueError(f'invalid_input:{field}')
    return token


def _scalar_to_extended(value: object, field: str) -> dict[str, Any]:
    """Wrap a string, number, or bool. Reject anything else with invalid_input:<field>."""
    if isinstance(value, bool):
        return {'boolValue': value}
    if isinstance(value, int) and not isinstance(value, bool):
        return {'numberValue': value}
    if isinstance(value, float):
        return {'numberValue': value}
    if isinstance(value, str):
        return {'stringValue': value}
    raise ValueError(f'invalid_input:{field}')


@dataclass(frozen=True)
class SourceSpan:
    """Parsed source range. sheet_title is None for a bare range."""

    sheet_title: str | None
    bare_a1: str
    start_col: int
    end_col: int | None
    grid_without_sheet: dict[str, int]


def parse_anchor(text: str) -> tuple[int, int, str]:
    """(row_index, column_index, canonical A1) or invalid_input:anchor."""
    stripped = '' if text is None else str(text).strip()
    if stripped == '' or ':' in stripped or '!' in stripped:
        raise ValueError('invalid_input:anchor')
    match = _STRIP_DOLLARS_CELL.match(stripped)
    if not match:
        raise ValueError('invalid_input:anchor')
    letters = match.group(1).upper()
    row_text = match.group(2)
    try:
        row_index, col_index = _parse_cell(f'{letters}{row_text}')
    except ValueError as exc:
        raise ValueError('invalid_input:anchor') from exc
    canonical = f'{letters}{row_text}'
    return row_index, col_index, canonical


def _strip_dollars_open(span: str) -> str:
    """Remove $ from column letters or row numbers in an open span."""
    if _DIM_COLS.match(span.replace('$', '')):
        left, right = span.replace('$', '').split(':', 1)
        return f'{left.upper()}:{right.upper()}'
    return span.replace('$', '')


def _whole_sheet_source(sheet: str | None, rest: str) -> bool:
    """True when notation refers to an entire sheet rather than a bounded span."""
    if sheet is not None and rest == '':
        return True
    if rest == '':
        return True
    if ':' in rest:
        return False
    if '!' not in (sheet or '') and sheet is None:
        if _A1_CELL.match(rest.replace('$', '')):
            return False
        if _DIM_COLS.match(rest.replace('$', '')):
            return False
        if _DIM_ROWS.match(rest.replace('$', '')):
            return False
        return True
    try:
        _parse_cell(rest.replace('$', ''))
    except ValueError:
        return True
    return False


def parse_source_range(text: str) -> SourceSpan:
    """Canonical span or invalid_input:source_range."""
    stripped = '' if text is None else str(text).strip()
    if stripped == '':
        raise ValueError('invalid_input:source_range')
    try:
        sheet_title, rest = strip_sheet_from_a1(stripped)
    except ValueError as exc:
        raise ValueError('invalid_input:source_range') from exc
    rest = rest.strip()
    if _whole_sheet_source(sheet_title, rest):
        raise ValueError('invalid_input:source_range')
    rest_no_dollar = _strip_dollars_open(rest.replace('$', ''))
    bare_a1 = rest_no_dollar.upper()
    try:
        grid = a1_to_api_grid_range(bare_a1, sheet_id=0)
    except ValueError as exc:
        if str(exc).startswith('invalid_input:range'):
            raise ValueError('invalid_input:source_range') from exc
        raise
    grid.pop('sheetId', None)
    if _DIM_COLS.match(rest_no_dollar):
        try:
            start = column_letters_to_index(rest_no_dollar.split(':', 1)[0])
            end = column_letters_to_index(rest_no_dollar.split(':', 1)[1]) + 1
        except ValueError as exc:
            raise ValueError('invalid_input:source_range') from exc
        if end <= start:
            raise ValueError('invalid_input:source_range')
        return SourceSpan(sheet_title, bare_a1, start, end, grid)
    if _DIM_ROWS.match(rest_no_dollar):
        start_row = int(rest_no_dollar.split(':', 1)[0]) - 1
        end_row = int(rest_no_dollar.split(':', 1)[1])
        if start_row < 0 or end_row <= start_row:
            raise ValueError('invalid_input:source_range')
        start_col = int(grid.get('startColumnIndex') or 0) if 'startColumnIndex' in grid else 0
        return SourceSpan(sheet_title, bare_a1, start_col, None, grid)
    try:
        grid_range = parse_a1_grid_range(bare_a1, sheet_id=0)
    except ValueError as exc:
        raise ValueError('invalid_input:source_range') from exc
    return SourceSpan(
        sheet_title,
        bare_a1,
        grid_range.start_col,
        grid_range.end_col,
        grid,
    )


def _reject_unknown_keys(raw: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    """Reject dict payloads that carry keys outside the documented vocabulary."""
    for key in raw:
        if key not in allowed:
            raise ValueError(f'invalid_input:{label}')


def _pivot_column_letter(raw: object) -> str:
    """Normalize one A1 column letter token for pivot field validation."""
    if not isinstance(raw, str):
        raise ValueError('invalid_input:column')
    column = raw.strip().upper()
    if column == '':
        raise ValueError('invalid_input:column')
    try:
        column_letters_to_index(column)
    except ValueError as exc:
        if str(exc).startswith('invalid_column:'):
            raise ValueError(f'invalid_input:column {column}') from exc
        raise
    return column


def _column_in_span(column: str, span: SourceSpan) -> bool:
    """Return True when an uppercased column letter lies inside the source span."""
    index = column_letters_to_index(column)
    if span.end_col is None:
        return True
    return span.start_col <= index < span.end_col


def _column_offset(column: str, span: SourceSpan) -> int:
    """sourceColumnOffset for one uppercased column letter."""
    return column_letters_to_index(column) - span.start_col


def _validate_enum(value: object, field: str, allowed: frozenset[str]) -> str:
    """Validate a string enum token for write."""
    if not isinstance(value, str):
        raise ValueError(f'invalid_input:{field}')
    token = _reject_unspecified(value, field)
    if token not in allowed:
        raise ValueError(f'invalid_input:{field}')
    return token


def _validate_value_bucket(
    raw: object,
    *,
    value_count: int,
) -> dict[str, Any]:
    """Validate and clean one group value_bucket."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:value_bucket')
    _reject_unknown_keys(raw, frozenset({'values_index', 'buckets'}), 'value_bucket')
    if 'values_index' not in raw:
        raise ValueError('invalid_input:values_index')
    index = _require_int(raw['values_index'], 'values_index')
    if index < 0 or index >= value_count:
        raise ValueError('invalid_input:values_index')
    out: dict[str, Any] = {'values_index': index}
    if 'buckets' in raw:
        buckets = _require_list(raw['buckets'], 'value_bucket')
        cleaned: list[Any] = []
        for item in buckets:
            if isinstance(item, dict) and 'extended_value' in item:
                raise ValueError('invalid_input:value_bucket')
            try:
                _scalar_to_extended(item, 'value_bucket')
            except ValueError:
                raise ValueError('invalid_input:value_bucket') from None
            cleaned.append(item)
        out['buckets'] = cleaned
    return out


def _validate_group_rule(raw: object) -> dict[str, Any]:
    """Validate one agent group_rule object."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:group_rule')
    _reject_unknown_keys(raw, frozenset({'date_time', 'histogram', 'manual'}), 'group_rule')
    present = [key for key in ('date_time', 'histogram', 'manual') if key in raw]
    if len(present) != 1:
        raise ValueError('invalid_input:group_rule')
    key = present[0]
    if key == 'date_time':
        inner = raw['date_time']
        if not isinstance(inner, dict) or 'type' not in inner:
            raise ValueError('invalid_input:group_rule')
        _reject_unknown_keys(inner, frozenset({'type'}), 'group_rule')
        dtype = _validate_enum(inner['type'], 'group_rule', _DATE_TIME_TYPES)
        return {'date_time': {'type': dtype}}
    if key == 'histogram':
        inner = raw['histogram']
        if not isinstance(inner, dict):
            raise ValueError('invalid_input:group_rule')
        _reject_unknown_keys(inner, frozenset({'interval', 'start', 'end'}), 'group_rule')
        if 'interval' not in inner:
            raise ValueError('invalid_input:group_rule')
        interval = _require_number(inner['interval'], 'group_rule')
        if interval <= 0:
            raise ValueError('invalid_input:group_rule')
        hist: dict[str, Any] = {'interval': interval}
        if 'start' in inner:
            hist['start'] = _require_number(inner['start'], 'group_rule')
        if 'end' in inner:
            hist['end'] = _require_number(inner['end'], 'group_rule')
        if 'start' in hist and 'end' in hist and hist['start'] >= hist['end']:
            raise ValueError('invalid_input:group_rule')
        return {'histogram': hist}
    inner = raw['manual']
    if not isinstance(inner, dict):
        raise ValueError('invalid_input:group_rule')
    _reject_unknown_keys(inner, frozenset({'groups'}), 'group_rule')
    groups_raw = inner.get('groups')
    if not isinstance(groups_raw, list):
        raise ValueError('invalid_input:group_rule')
    seen_names: set[str] = set()
    groups_out: list[dict[str, Any]] = []
    for group in groups_raw:
        if not isinstance(group, dict):
            raise ValueError('invalid_input:group_rule')
        _reject_unknown_keys(group, frozenset({'name', 'items'}), 'group_rule')
        if 'name' not in group or not isinstance(group['name'], str):
            raise ValueError('invalid_input:group_rule')
        if group['name'] in seen_names:
            raise ValueError('invalid_input:group_rule')
        seen_names.add(group['name'])
        items_raw = group.get('items')
        if not isinstance(items_raw, list):
            raise ValueError('invalid_input:group_rule')
        items: list[Any] = []
        for item in items_raw:
            if isinstance(item, dict) and 'extended_value' in item:
                raise ValueError('invalid_input:group_rule')
            try:
                _scalar_to_extended(item, 'group_rule')
            except ValueError:
                raise ValueError('invalid_input:group_rule') from None
            items.append(item)
        groups_out.append({'name': group['name'], 'items': items})
    return {'manual': {'groups': groups_out}}


def _validate_group_limit(raw: object) -> dict[str, Any]:
    """Validate one group_limit object."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:group_limit')
    _reject_unknown_keys(raw, frozenset({'count_limit', 'apply_order'}), 'group_limit')
    if 'count_limit' not in raw:
        raise ValueError('invalid_input:group_limit')
    count_limit = _require_int(raw['count_limit'], 'group_limit')
    if count_limit < 1:
        raise ValueError('invalid_input:group_limit')
    out: dict[str, Any] = {'count_limit': count_limit}
    if 'apply_order' in raw:
        out['apply_order'] = _require_int(raw['apply_order'], 'group_limit')
    return out


def _validate_value_metadata(raw: object) -> list[dict[str, Any]]:
    """Validate pivot group value_metadata entries."""
    items = _require_list(raw, 'value_metadata')
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('invalid_input:value_metadata')
        _reject_unknown_keys(item, frozenset({'value', 'collapsed'}), 'value_metadata')
        entry: dict[str, Any] = {}
        if 'value' not in item:
            raise ValueError('invalid_input:value_metadata')
        if isinstance(item['value'], dict) and 'extended_value' in item['value']:
            raise ValueError('invalid_input:value_metadata')
        try:
            _scalar_to_extended(item['value'], 'value_metadata')
        except ValueError:
            raise ValueError('invalid_input:value_metadata') from None
        entry['value'] = item['value']
        if 'collapsed' in item:
            entry['collapsed'] = _require_bool(item['collapsed'], 'value_metadata')
        out.append(entry)
    return out


def _validate_group(
    raw: object,
    *,
    label: str,
    span: SourceSpan,
    value_count: int,
) -> dict[str, Any]:
    """Validate one row or column group for a grid write."""
    if not isinstance(raw, dict):
        raise ValueError(f'invalid_input:{label}')
    if 'data_source_column' in raw:
        raise ValueError('invalid_input:data_source_column')
    for key in raw:
        if key not in _GROUP_KEYS:
            raise ValueError(f'invalid_input:{key}')
    column = _pivot_column_letter(raw.get('column'))
    if not _column_in_span(column, span):
        raise ValueError(f'invalid_input:column {column}')
    out: dict[str, Any] = {'column': column}
    if 'show_totals' in raw:
        out['show_totals'] = _require_bool(raw['show_totals'], 'show_totals')
    if 'sort_order' in raw:
        out['sort_order'] = _validate_enum(raw['sort_order'], 'sort_order', _SORT_ORDER)
    if 'value_bucket' in raw:
        out['value_bucket'] = _validate_value_bucket(raw['value_bucket'], value_count=value_count)
    if 'repeat_headings' in raw:
        out['repeat_headings'] = _require_bool(raw['repeat_headings'], 'repeat_headings')
    if 'label' in raw:
        if not isinstance(raw['label'], str):
            raise ValueError('invalid_input:label')
        out['label'] = raw['label']
    if 'group_rule' in raw:
        out['group_rule'] = _validate_group_rule(raw['group_rule'])
    if 'group_limit' in raw:
        out['group_limit'] = _validate_group_limit(raw['group_limit'])
    if 'value_metadata' in raw:
        out['value_metadata'] = _validate_value_metadata(raw['value_metadata'])
    return out


def _validate_condition(raw: object) -> dict[str, Any]:
    """Validate filter criteria condition for write."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:condition')
    for key in raw:
        if key not in _CONDITION_KEYS:
            raise ValueError('invalid_input:condition')
    if 'type' not in raw:
        raise ValueError('invalid_input:condition')
    ctype = _validate_enum(raw['type'], 'condition', _CONDITION_TYPES)
    out: dict[str, Any] = {'type': ctype}
    if 'values' in raw:
        values = _require_list(raw['values'], 'condition')
        cleaned: list[Any] = []
        for entry in values:
            if isinstance(entry, str):
                cleaned.append(entry)
            elif isinstance(entry, dict) and set(entry.keys()) == {'userEnteredValue'}:
                inner = entry.get('userEnteredValue')
                if isinstance(inner, str):
                    cleaned.append(inner)
                else:
                    raise ValueError('invalid_input:condition')
            elif isinstance(entry, dict) and 'extended_value' in entry:
                raise ValueError('invalid_input:condition')
            else:
                raise ValueError('invalid_input:condition')
        out['values'] = cleaned
    return out


def _validate_criteria(raw: object) -> dict[str, Any]:
    """Validate one filter criteria object."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:filter')
    for key in raw:
        if key not in _CRITERIA_KEYS:
            raise ValueError('invalid_input:filter')
    out: dict[str, Any] = {}
    if 'visible_values' in raw:
        visible = _require_list(raw['visible_values'], 'visible_values')
        if not all(isinstance(item, str) for item in visible):
            raise ValueError('invalid_input:visible_values')
        out['visible_values'] = list(visible)
    if 'visible_by_default' in raw:
        out['visible_by_default'] = _require_bool(raw['visible_by_default'], 'visible_by_default')
    if 'condition' in raw:
        out['condition'] = _validate_condition(raw['condition'])
    return out


def _validate_value(
    raw: object,
    *,
    span: SourceSpan,
) -> dict[str, Any]:
    """Validate one pivot value field for a grid write."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:values')
    if 'data_source_column' in raw:
        raise ValueError('invalid_input:data_source_column')
    for key in raw:
        if key not in _VALUE_KEYS:
            raise ValueError(f'invalid_input:{key}')
    has_column = 'column' in raw
    has_formula = 'formula' in raw
    if has_column and has_formula:
        raise ValueError('invalid_input:formula')
    if not has_column and not has_formula:
        raise ValueError('invalid_input:column')
    out: dict[str, Any] = {}
    if has_column:
        column = _pivot_column_letter(raw['column'])
        if not _column_in_span(column, span):
            raise ValueError(f'invalid_input:column {column}')
        out['column'] = column
        if 'summarize' not in raw:
            raise ValueError('invalid_input:summarize')
        out['summarize'] = _validate_enum(raw['summarize'], 'summarize', _COLUMN_SUMMARIZE)
    else:
        formula = raw['formula']
        if not isinstance(formula, str) or not formula.startswith('='):
            raise ValueError('invalid_input:formula')
        out['formula'] = formula
        if 'summarize' in raw:
            out['summarize'] = _validate_enum(raw['summarize'], 'summarize', _FORMULA_SUMMARIZE)
        else:
            out['summarize'] = 'CUSTOM'
    if 'name' in raw:
        if not isinstance(raw['name'], str):
            raise ValueError('invalid_input:name')
        out['name'] = raw['name']
    if 'calculated_display' in raw:
        out['calculated_display'] = _validate_enum(
            raw['calculated_display'],
            'calculated_display',
            _CALCULATED_DISPLAY,
        )
    return out


def _validate_filter_entry(
    raw: object,
    *,
    span: SourceSpan,
    seen_columns: set[str],
) -> dict[str, Any]:
    """Validate one filter list entry for create."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_input:filters')
    if 'data_source_column' in raw:
        raise ValueError('invalid_input:data_source_column')
    for key in raw:
        if key not in _FILTER_KEYS:
            raise ValueError('invalid_input:filter')
    if 'criteria' not in raw:
        raise ValueError('invalid_input:filter')
    criteria_raw = raw['criteria']
    if criteria_raw == '' or criteria_raw == {}:
        raise ValueError('invalid_input:filter')
    if 'column' not in raw:
        raise ValueError('invalid_input:filter')
    column = _pivot_column_letter(raw['column'])
    key = column.casefold()
    if key in seen_columns:
        raise ValueError('invalid_input:filter')
    seen_columns.add(key)
    if not _column_in_span(column, span):
        raise ValueError(f'invalid_input:column {column}')
    criteria = _validate_criteria(criteria_raw)
    return {'column': column, 'criteria': criteria}


def validate_grid_document(document: dict, *, creating: bool) -> dict:
    """Return a cleaned grid document. creating=True applies the create list rules."""
    if not isinstance(document, dict):
        raise ValueError('invalid_input:document')
    for key in document:
        if key not in _DOCUMENT_KEYS:
            raise ValueError(f'invalid_input:{key}')
    if 'data_source_id' in document:
        raise ValueError('invalid_input:data_source_id')
    kind = document.get('source_kind')
    if kind is not None and kind != 'grid':
        raise ValueError('invalid_input:source_kind')
    rows_raw = document.get('rows', [])
    columns_raw = document.get('columns', [])
    values_raw = document.get('values', [])
    filters_raw = document.get('filters', [])
    rows = _require_list(rows_raw, 'rows')
    columns = _require_list(columns_raw, 'columns')
    values = _require_list(values_raw, 'values')
    filters = _require_list(filters_raw, 'filters')
    if creating:
        if not rows and not columns and not values:
            raise ValueError('invalid_input:create')
        if 'value_layout' in document:
            layout = _validate_enum(document['value_layout'], 'value_layout', _VALUE_LAYOUT)
        else:
            layout = 'HORIZONTAL'
    else:
        if 'value_layout' not in document:
            raise ValueError('invalid_input:value_layout')
        layout = _validate_enum(document['value_layout'], 'value_layout', _VALUE_LAYOUT)
    span = parse_source_range(document.get('source_range', '')) if 'source_range' in document else None
    if span is None:
        raise ValueError('invalid_input:source_range')
    value_count = len(values)
    cleaned_rows = [_validate_group(item, label='rows', span=span, value_count=value_count) for item in rows]
    cleaned_columns = [_validate_group(item, label='columns', span=span, value_count=value_count) for item in columns]
    cleaned_values = [_validate_value(item, span=span) for item in values]
    seen: set[str] = set()
    cleaned_filters = [_validate_filter_entry(item, span=span, seen_columns=seen) for item in filters]
    out: dict[str, Any] = {
        'source_range': document['source_range'],
        'value_layout': layout,
        'rows': cleaned_rows,
        'columns': cleaned_columns,
        'values': cleaned_values,
        'filters': cleaned_filters,
    }
    if kind is not None:
        out['source_kind'] = kind
    return out


def _build_group_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Map one agent group_rule to a Sheets PivotGroupRule body."""
    if 'date_time' in rule:
        return {'dateTimeRule': {'type': rule['date_time']['type']}}
    if 'histogram' in rule:
        hist = rule['histogram']
        body: dict[str, Any] = {'interval': hist['interval']}
        if 'start' in hist:
            body['start'] = hist['start']
        if 'end' in hist:
            body['end'] = hist['end']
        return {'histogramRule': body}
    groups_api: list[dict[str, Any]] = []
    for group in rule['manual']['groups']:
        groups_api.append(
            {
                'groupName': _scalar_to_extended(group['name'], 'group_rule'),
                'items': [_scalar_to_extended(item, 'group_rule') for item in group['items']],
            }
        )
    return {'manualRule': {'groups': groups_api}}


def _build_group(group: dict[str, Any], *, span: SourceSpan) -> dict[str, Any]:
    """Map one cleaned agent group to a Sheets pivot group body."""
    out: dict[str, Any] = {'sourceColumnOffset': _column_offset(group['column'], span)}
    if 'show_totals' in group:
        out['showTotals'] = group['show_totals']
    if 'sort_order' in group:
        out['sortOrder'] = group['sort_order']
    if 'value_bucket' in group:
        bucket = group['value_bucket']
        api_bucket: dict[str, Any] = {'valuesIndex': bucket['values_index']}
        if 'buckets' in bucket:
            api_bucket['buckets'] = [_scalar_to_extended(item, 'value_bucket') for item in bucket['buckets']]
        out['valueBucket'] = api_bucket
    if 'repeat_headings' in group:
        out['repeatHeadings'] = group['repeat_headings']
    if 'label' in group:
        out['label'] = group['label']
    if 'group_rule' in group:
        out['groupRule'] = _build_group_rule(group['group_rule'])
    if 'group_limit' in group:
        limit = group['group_limit']
        api_limit: dict[str, Any] = {'countLimit': limit['count_limit']}
        if 'apply_order' in limit:
            api_limit['applyOrder'] = limit['apply_order']
        out['groupLimit'] = api_limit
    if 'value_metadata' in group:
        out['valueMetadata'] = [
            {
                'value': _scalar_to_extended(item['value'], 'value_metadata'),
                **({'collapsed': item['collapsed']} if 'collapsed' in item else {}),
            }
            for item in group['value_metadata']
        ]
    return out


def _build_condition(condition: dict[str, Any]) -> dict[str, Any]:
    """Map agent condition to API BooleanCondition."""
    out: dict[str, Any] = {'type': condition['type']}
    if 'values' in condition:
        out['values'] = [{'userEnteredValue': text} for text in condition['values']]
    return out


def _build_filter_criteria(criteria: dict[str, Any]) -> dict[str, Any]:
    """Map agent filter criteria to API FilterCriteria."""
    out: dict[str, Any] = {}
    if 'visible_values' in criteria:
        out['visibleValues'] = list(criteria['visible_values'])
    if 'visible_by_default' in criteria:
        out['visibleByDefault'] = criteria['visible_by_default']
    if 'condition' in criteria:
        out['condition'] = _build_condition(criteria['condition'])
    return out


def _build_filter(entry: dict[str, Any], *, span: SourceSpan) -> dict[str, Any]:
    """Map one cleaned agent filter to a Sheets PivotFilterSpec."""
    return {
        'columnOffsetIndex': _column_offset(entry['column'], span),
        'filterCriteria': _build_filter_criteria(entry['criteria']),
    }


def _build_value(value: dict[str, Any], *, span: SourceSpan) -> dict[str, Any]:
    """Map one cleaned agent value to a Sheets pivot value body."""
    out: dict[str, Any] = {'summarizeFunction': value['summarize']}
    if 'column' in value:
        out['sourceColumnOffset'] = _column_offset(value['column'], span)
    if 'formula' in value:
        out['formula'] = value['formula']
    if 'name' in value:
        out['name'] = value['name']
    if 'calculated_display' in value:
        out['calculatedDisplayType'] = value['calculated_display']
    return out


def build_pivot_table(document: dict, *, sheets: list[dict], anchor_sheet_id: int) -> dict:
    """Validate, resolve the source tab, and return the pivotTable body."""
    creating = 'source_kind' not in document
    cleaned = validate_grid_document(document, creating=creating)
    span = parse_source_range(cleaned['source_range'])
    if span.sheet_title is None:
        source_sheet_id = anchor_sheet_id
    else:
        source_sheet_id = resolve_sheet_id(sheets, span.sheet_title)
    source = dict(span.grid_without_sheet)
    source['sheetId'] = source_sheet_id
    body: dict[str, Any] = {
        'source': source,
        'rows': [_build_group(item, span=span) for item in cleaned['rows']],
        'columns': [_build_group(item, span=span) for item in cleaned['columns']],
        'values': [_build_value(item, span=span) for item in cleaned['values']],
        'valueLayout': cleaned['value_layout'],
        'filterSpecs': [_build_filter(item, span=span) for item in cleaned['filters']],
    }
    return body


def pivot_write_request(sheet_id: int, row_index: int, column_index: int, pivot_table: dict) -> dict:
    """updateCells that sets pivotTable on one anchor cell."""
    return {
        'updateCells': {
            'rows': [{'values': [{'pivotTable': pivot_table}]}],
            'fields': 'pivotTable',
            'start': {'sheetId': sheet_id, 'rowIndex': row_index, 'columnIndex': column_index},
        }
    }


def pivot_clear_request(sheet_id: int, row_index: int, column_index: int) -> dict:
    """updateCells that clears pivotTable. The one cell value is empty."""
    return {
        'updateCells': {
            'rows': [{'values': [{}]}],
            'fields': 'pivotTable',
            'start': {'sheetId': sheet_id, 'rowIndex': row_index, 'columnIndex': column_index},
        }
    }


def pivot_update_requests(
    *,
    pivot_table: dict,
    anchor_sheet_id: int,
    anchor: str,
    destination_sheet_id: int | None = None,
    destination_anchor: str | None = None,
) -> list[dict]:
    """In-place write, or destination write then old-anchor clear."""
    anchor_row, anchor_col, anchor_a1 = parse_anchor(anchor)
    dest_sheet = anchor_sheet_id if destination_sheet_id is None else destination_sheet_id
    dest_anchor_text = anchor if destination_anchor is None else destination_anchor
    dest_row, dest_col, dest_a1 = parse_anchor(dest_anchor_text)
    if dest_sheet == anchor_sheet_id and dest_a1 == anchor_a1:
        return [pivot_write_request(anchor_sheet_id, anchor_row, anchor_col, pivot_table)]
    return [
        pivot_write_request(dest_sheet, dest_row, dest_col, pivot_table),
        pivot_clear_request(anchor_sheet_id, anchor_row, anchor_col),
    ]


_MERGE_PATCH_KEYS = frozenset({'source_range', 'rows', 'columns', 'values', 'value_layout', 'filter'})


def _apply_filter(filters: list[dict], patch: dict | str) -> list[dict]:
    """Replace, append, or remove one column. Empty criteria removes it."""
    if patch == '' or patch == {}:
        raise ValueError('invalid_input:filter')
    if not isinstance(patch, dict) or 'column' not in patch or 'criteria' not in patch:
        raise ValueError('invalid_input:filter')
    _reject_unknown_keys(patch, frozenset({'column', 'criteria'}), 'filter')
    column = _pivot_column_letter(patch['column'])
    criteria = patch['criteria']
    if criteria == '' or criteria == {}:
        return [item for item in filters if str(item.get('column', '')).upper() != column]
    replaced = False
    out: list[dict] = []
    for item in filters:
        if str(item.get('column', '')).upper() == column:
            out.append({'column': column, 'criteria': criteria})
            replaced = True
        else:
            out.append(item)
    if not replaced:
        out.append({'column': column, 'criteria': criteria})
    return out


def merge_pivot_update(current: dict, patch: dict) -> dict:
    """Apply source_range, rows, columns, values, value_layout, and filter.

    An empty ``patch`` raises ``invalid_input:update``.
    """
    if not patch:
        raise ValueError('invalid_input:update')
    for key in patch:
        if key not in _MERGE_PATCH_KEYS:
            raise ValueError(f'invalid_input:{key}')
    merged = copy.deepcopy(current)
    if 'source_range' in patch:
        merged['source_range'] = patch['source_range']
    if 'rows' in patch:
        merged['rows'] = patch['rows']
    if 'columns' in patch:
        merged['columns'] = patch['columns']
    if 'values' in patch:
        merged['values'] = patch['values']
    if 'value_layout' in patch:
        merged['value_layout'] = patch['value_layout']
    if 'filter' in patch:
        merged['filters'] = _apply_filter(list(merged.get('filters') or []), patch['filter'])
    return validate_grid_document(merged, creating=False)
