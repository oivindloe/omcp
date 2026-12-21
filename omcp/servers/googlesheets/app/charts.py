# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Chart locate, normalize, build, and merge helpers for Google Sheets MCP."""

import copy
import re
from typing import Any

from .ops import normalize_colors_in_obj, rewrite_colors_in_obj
from .ranges import (
    GridRange,
    column_letters_to_index,
    format_grid_range_a1,
    parse_a1_grid_range,
    strip_sheet_from_a1,
)

SUPPORTED_CHART_TYPES = frozenset({'BAR', 'LINE', 'PIE', 'AREA', 'COLUMN', 'SCATTER'})
DEFAULT_CHART_WIDTH = 600
DEFAULT_CHART_HEIGHT = 400

COLUMNS = 'COLUMNS'
ROWS = 'ROWS'
_VALID_ORIENTATIONS = frozenset({COLUMNS, ROWS})
# ChartSpec.hiddenDimensionStrategy — omit UNSPECIFIED (API default sentinel).
HIDDEN_DIMENSION_STRATEGIES = frozenset(
    {
        'SKIP_HIDDEN_ROWS_AND_COLUMNS',
        'SKIP_HIDDEN_ROWS',
        'SKIP_HIDDEN_COLUMNS',
        'SHOW_ALL',
    }
)


def find_chart_in_spreadsheet(spreadsheet: dict, chart_id: int) -> dict:
    """Locate an embedded chart by id across all sheets in a spreadsheet get response."""
    for sheet in spreadsheet.get('sheets', []):
        props = sheet.get('properties', {})
        sheet_id = props.get('sheetId')
        sheet_title = props.get('title', '')
        for chart in sheet.get('charts', []):
            if chart.get('chartId') == chart_id:
                return {'chart': chart, 'sheet_id': sheet_id, 'sheet_title': sheet_title}
    raise ValueError(f'not_found:chart {chart_id}')


def _source_from_spec(spec: dict) -> tuple[dict | None, list[dict]]:
    """Extract domain and series GridRange sources from a ChartSpec."""
    if 'basicChart' in spec:
        basic = spec['basicChart']
        domain_src = None
        if basic.get('domains'):
            domain_src = _first_source(basic['domains'][0].get('domain', {}))
        series_srcs = [_first_source(entry.get('series', {})) for entry in basic.get('series', [])]
        series_srcs = [s for s in series_srcs if s is not None]
        return domain_src, series_srcs
    if 'pieChart' in spec:
        pie = spec['pieChart']
        domain_src = _first_source(pie.get('domain', {}))
        series_src = _first_source(pie.get('series', {}))
        series_srcs = [series_src] if series_src else []
        return domain_src, series_srcs
    return None, []


def _first_source(range_holder: dict) -> dict | None:
    """Return the first GridRange source dict from a ChartSourceRange wrapper."""
    sources = range_holder.get('sourceRange', {}).get('sources', [])
    return sources[0] if sources else None


def _detect_orientation(domain_src: dict | None) -> str | None:
    """Infer COLUMNS vs ROWS from domain source shape; None when not reconstructible."""
    if domain_src is None:
        return None
    grid = _grid_range_from_api(domain_src)
    if grid is None:
        return None
    height = grid.end_row - grid.start_row
    width = grid.end_col - grid.start_col
    if height == 1 and width > 1:
        return ROWS
    if width == 1 and height >= 1:
        return COLUMNS
    return None


def _grid_range_from_api(source: dict) -> GridRange | None:
    """Convert a closed API GridRange, defaulting omitted zero starts.

    Sheets omits zero-valued starts and may omit ends for unbounded ranges.
    Closed A1 formatting requires both ends, so unbounded or malformed ranges
    return ``None`` instead of making normalized chart reads fail.
    """
    start_row = source.get('startRowIndex', 0)
    end_row = source.get('endRowIndex')
    start_col = source.get('startColumnIndex', 0)
    end_col = source.get('endColumnIndex')
    if not all(isinstance(value, int) for value in (start_row, end_row, start_col, end_col)):
        return None
    return GridRange(
        sheet_id=source['sheetId'],
        start_row=start_row,
        end_row=end_row,
        start_col=start_col,
        end_col=end_col,
    )


def _series_color_for_agent(series_entry: dict) -> Any | None:
    """Return an explicit BasicChartSeries color in the MCP write schema."""
    rewritten = rewrite_colors_in_obj(series_entry)
    color_style = rewritten.get('colorStyle')
    if isinstance(color_style, dict):
        if 'rgbColor' in color_style:
            return color_style['rgbColor']
        if 'themeColor' in color_style:
            return color_style['themeColor']
    return rewritten.get('color')


def _normalize_basic_chart_series(basic: dict, sheet_title: str) -> list[dict[str, Any]]:
    """Describe API BasicChartSeries entries using singular, agent-friendly fields.

    Source selectors are an MCP convenience, not an API field. Each normalized
    item therefore describes one real ``basicChart.series[]`` entry and uses its
    first source as the approved singular ``source_range``. ``source_column`` /
    ``source_row`` are emitted only when that primary GridRange is width-1 or
    height-1, matching what ``_resolve_series_targets`` can select.
    """
    domain_src = None
    if basic.get('domains'):
        domain_src = _first_source(basic['domains'][0].get('domain', {}))
    orientation = _detect_orientation(domain_src)
    normalized: list[dict[str, Any]] = []
    for index, series_entry in enumerate(basic.get('series') or []):
        item: dict[str, Any] = {'index': index}
        source = _first_source(series_entry.get('series', {}))
        if source is not None:
            grid = _grid_range_from_api(source)
            if grid is not None:
                item['source_range'] = f'{sheet_title}!{format_grid_range_a1(grid)}'
                if orientation == COLUMNS and grid.end_col - grid.start_col == 1:
                    item['source_column'] = grid.start_col
                elif orientation == ROWS and grid.end_row - grid.start_row == 1:
                    item['source_row'] = grid.start_row
        if 'targetAxis' in series_entry:
            item['target_axis'] = series_entry['targetAxis']
        color = _series_color_for_agent(series_entry)
        if color is not None:
            item['color'] = color
        line_style = series_entry.get('lineStyle')
        if isinstance(line_style, dict):
            if 'type' in line_style:
                item['line_style'] = line_style['type']
            if 'width' in line_style:
                item['line_width'] = line_style['width']
        normalized.append(item)
    return normalized


def _reconstruct_data_range(
    domain_src: dict | None,
    series_srcs: list[dict],
    sheet_id: int,
    sheet_title: str,
    orientation: str,
) -> tuple[str | None, int | None, list[int] | None]:
    """Rebuild A1 data_range and relative domain/series indices when sources form a rectangle."""
    if domain_src is None:
        return None, None, None
    api_sources = [domain_src, *series_srcs]
    grids = [_grid_range_from_api(source) for source in api_sources]
    if any(grid is None for grid in grids):
        return None, None, None
    all_srcs = [grid for grid in grids if grid is not None]
    domain_grid = all_srcs[0]
    series_grids = all_srcs[1:]

    rows = [(grid.start_row, grid.end_row) for grid in all_srcs]
    cols = [(grid.start_col, grid.end_col) for grid in all_srcs]

    if orientation == COLUMNS:
        row_start = min(r[0] for r in rows)
        row_end = max(r[1] for r in rows)
        col_start = min(c[0] for c in cols)
        col_end = max(c[1] for c in cols)
        if not all(
            grid.start_row == row_start and grid.end_row == row_end and grid.end_col - grid.start_col == 1
            for grid in all_srcs
        ):
            return None, None, None
        domain_col = domain_grid.start_col - col_start
        series_cols = sorted({grid.start_col - col_start for grid in series_grids})
    else:
        col_start = min(c[0] for c in cols)
        col_end = max(c[1] for c in cols)
        row_start = min(r[0] for r in rows)
        row_end = max(r[1] for r in rows)
        if not all(
            grid.start_col == col_start and grid.end_col == col_end and grid.end_row - grid.start_row == 1
            for grid in all_srcs
        ):
            return None, None, None
        domain_col = domain_grid.start_row - row_start
        series_cols = sorted({grid.start_row - row_start for grid in series_grids})

    grid = GridRange(sheet_id, row_start, row_end, col_start, col_end)
    a1 = format_grid_range_a1(grid)
    return f'{sheet_title}!{a1}', domain_col, series_cols


def _chart_type_from_spec(spec: dict) -> str:
    """Map API ChartSpec to supported type string or UNSUPPORTED."""
    if 'basicChart' in spec:
        return spec['basicChart'].get('chartType', 'UNSUPPORTED')
    if 'pieChart' in spec:
        return 'PIE'
    return 'UNSUPPORTED'


def normalize_embedded_chart(chart: dict, sheet_id: int, sheet_title: str) -> dict:
    """Map an embedded chart object to agent-friendly normalized JSON.

    ``raw_spec`` colors are rewritten to uppercase hex / ``theme:NAME`` so agents
    can round-trip values through ``style`` / ``normalize_colors_in_obj``.
    """
    spec = chart.get('spec', {})
    raw_spec = rewrite_colors_in_obj(copy.deepcopy(spec))
    chart_type = _chart_type_from_spec(spec)
    if chart_type not in SUPPORTED_CHART_TYPES:
        chart_type = 'UNSUPPORTED'

    domain_src, series_srcs = _source_from_spec(spec)
    orientation = _detect_orientation(domain_src)
    data_range = None
    domain_column = None
    series_columns = None
    if orientation is not None:
        data_range, domain_column, series_columns = _reconstruct_data_range(
            domain_src, series_srcs, sheet_id, sheet_title, orientation
        )

    overlay = chart.get('position', {}).get('overlayPosition', {})
    anchor = overlay.get('anchorCell', {})

    result: dict[str, Any] = {
        'chart_id': chart.get('chartId'),
        'sheet_id': sheet_id,
        'sheet': sheet_title,
        'title': spec.get('title', ''),
        'chart_type': chart_type,
        'position_row': anchor.get('rowIndex', 0),
        'position_col': anchor.get('columnIndex', 0),
        'width_pixels': overlay.get('widthPixels', DEFAULT_CHART_WIDTH),
        'height_pixels': overlay.get('heightPixels', DEFAULT_CHART_HEIGHT),
        'raw_spec': raw_spec,
    }
    if orientation is not None:
        result['orientation'] = orientation
    if data_range is not None:
        result['data_range'] = data_range
    if domain_column is not None:
        result['domain_column'] = domain_column
    if series_columns is not None:
        result['series_columns'] = series_columns
    if 'basicChart' in spec and chart_type != 'UNSUPPORTED':
        result['series'] = _normalize_basic_chart_series(spec['basicChart'], sheet_title)
    if 'hiddenDimensionStrategy' in spec:
        result['hidden_dimension_strategy'] = spec['hiddenDimensionStrategy']
    return result


def parse_data_range_indices(data_range: str) -> tuple[int, int, int, int]:
    """Parse an A1 data range into 0-based exclusive grid indices."""
    try:
        _sheet, rest = strip_sheet_from_a1(data_range)
        grid = parse_a1_grid_range(rest, sheet_id=0)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{data_range}') from exc
    return grid.start_row, grid.end_row, grid.start_col, grid.end_col


def _validate_chart_type(chart_type: str) -> str:
    """Normalize and validate a chart type string."""
    upper = chart_type.upper()
    if upper not in SUPPORTED_CHART_TYPES:
        raise ValueError(f'invalid_input:chart_type {chart_type}')
    return upper


def _validate_orientation(orientation: str) -> str:
    """Normalize and validate chart data orientation."""
    upper = orientation.upper()
    if upper not in _VALID_ORIENTATIONS:
        raise ValueError(f'invalid_input:orientation {orientation}')
    return upper


def _validate_hidden_dimension_strategy(strategy: str) -> str:
    """Normalize and validate ChartSpec.hiddenDimensionStrategy."""
    upper = strategy.upper()
    if upper not in HIDDEN_DIMENSION_STRATEGIES:
        raise ValueError(f'invalid_input:hidden_dimension_strategy {strategy}')
    return upper


def _grid_source(sheet_id: int, start_row: int, end_row: int, start_col: int, end_col: int) -> dict:
    """Build a single-source GridRange dict for chart domain/series."""
    return {
        'sheetId': sheet_id,
        'startRowIndex': start_row,
        'endRowIndex': end_row,
        'startColumnIndex': start_col,
        'endColumnIndex': end_col,
    }


def build_chart_spec(
    sheet_id: int,
    chart_type: str,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    title: str,
    domain_column: int,
    series_columns: list[int] | None,
    orientation: str = COLUMNS,
    hidden_dimension_strategy: str | None = None,
) -> dict:
    """Build a Sheets API ChartSpec for basic or pie charts with column/row orientation.

    ``hidden_dimension_strategy`` maps to ChartSpec.hiddenDimensionStrategy; None omits
    the field so Sheets keeps its default (typically skip hidden rows/columns).
    """
    chart_type = _validate_chart_type(chart_type)
    orientation = _validate_orientation(orientation)
    strategy = (
        _validate_hidden_dimension_strategy(hidden_dimension_strategy)
        if hidden_dimension_strategy is not None
        else None
    )

    if series_columns is None:
        if orientation == COLUMNS:
            num_cols = end_col - start_col
            series_columns = [i for i in range(num_cols) if i != domain_column]
        else:
            num_rows = end_row - start_row
            series_columns = [i for i in range(num_rows) if i != domain_column]

    if orientation == COLUMNS:
        domain_col_abs = start_col + domain_column
        domain_source = _grid_source(sheet_id, start_row, end_row, domain_col_abs, domain_col_abs + 1)
        series_list = []
        for col_idx in series_columns:
            series_col_abs = start_col + col_idx
            series_list.append(
                {
                    'series': {
                        'sourceRange': {
                            'sources': [_grid_source(sheet_id, start_row, end_row, series_col_abs, series_col_abs + 1)]
                        }
                    },
                    'targetAxis': 'LEFT_AXIS',
                }
            )
    else:
        domain_row_abs = start_row + domain_column
        domain_source = _grid_source(sheet_id, domain_row_abs, domain_row_abs + 1, start_col, end_col)
        series_list = []
        for row_idx in series_columns:
            series_row_abs = start_row + row_idx
            series_list.append(
                {
                    'series': {
                        'sourceRange': {
                            'sources': [_grid_source(sheet_id, series_row_abs, series_row_abs + 1, start_col, end_col)]
                        }
                    },
                    'targetAxis': 'LEFT_AXIS',
                }
            )

    if chart_type == 'PIE':
        first_series_idx = series_columns[0] if series_columns else 1
        if orientation == COLUMNS:
            series_col_abs = start_col + first_series_idx
            series_source = _grid_source(sheet_id, start_row, end_row, series_col_abs, series_col_abs + 1)
        else:
            series_row_abs = start_row + first_series_idx
            series_source = _grid_source(sheet_id, series_row_abs, series_row_abs + 1, start_col, end_col)
        spec = {
            'title': title,
            'pieChart': {
                'legendPosition': 'RIGHT_LEGEND',
                'domain': {'sourceRange': {'sources': [domain_source]}},
                'series': {'sourceRange': {'sources': [series_source]}},
            },
        }
        if strategy is not None:
            spec['hiddenDimensionStrategy'] = strategy
        return spec

    basic: dict[str, Any] = {
        'chartType': chart_type,
        'legendPosition': 'BOTTOM_LEGEND',
        'domains': [{'domain': {'sourceRange': {'sources': [domain_source]}}}],
        'series': series_list,
        'headerCount': 1,
    }
    if chart_type == 'AREA':
        # Sheets leaves AREA unstacked by default, but multi-series area charts are
        # only readable stacked — callers who want overlap pass style.stacked_type,
        # which apply_chart_style layers on top of this default.
        basic['stackedType'] = 'STACKED'
    spec = {'title': title, 'basicChart': basic}
    if strategy is not None:
        spec['hiddenDimensionStrategy'] = strategy
    return spec


def merge_chart_update(
    normalized: dict,
    *,
    title: str | None = None,
    chart_type: str | None = None,
    data_range: str | None = None,
    domain_column: int | None = None,
    series_columns: list[int] | None = None,
    orientation: str | None = None,
    hidden_dimension_strategy: str | None = None,
    style: dict | None = None,
) -> dict:
    """Merge partial update fields into a ChartSpec; None means keep current value.

    Structure rebuilds carry visual fields from the prior ``raw_spec`` forward,
    then apply ``style`` when provided (explicit wins). Explicit
    ``hidden_dimension_strategy`` wins over carried/raw values.
    """
    rebuild_fields = (
        chart_type is not None
        or data_range is not None
        or domain_column is not None
        or series_columns is not None
        or orientation is not None
    )

    if rebuild_fields:
        if normalized.get('chart_type') == 'UNSUPPORTED':
            raise ValueError('unsupported_chart:cannot rebuild unsupported chart type')
        merged_type = chart_type if chart_type is not None else normalized.get('chart_type', 'LINE')
        merged_range = data_range if data_range is not None else normalized.get('data_range')
        if merged_range is None:
            raise ValueError('invalid_input:data_range required for rebuild')
        merged_domain = domain_column if domain_column is not None else normalized.get('domain_column', 0)
        merged_series = series_columns if series_columns is not None else normalized.get('series_columns')
        merged_orientation = orientation if orientation is not None else normalized.get('orientation', COLUMNS)
        start_row, end_row, start_col, end_col = parse_data_range_indices(merged_range)
        # Pass explicit strategy into build; otherwise carry_chart_visuals restores it.
        build_strategy = hidden_dimension_strategy
        spec = build_chart_spec(
            sheet_id=normalized['sheet_id'],
            chart_type=merged_type,
            start_row=start_row,
            end_row=end_row,
            start_col=start_col,
            end_col=end_col,
            title=title if title is not None else normalized.get('title', ''),
            domain_column=merged_domain,
            series_columns=merged_series,
            orientation=merged_orientation,
            hidden_dimension_strategy=build_strategy,
        )
        spec = carry_chart_visuals(normalized.get('raw_spec') or {}, spec)
        if hidden_dimension_strategy is not None:
            # Explicit wins over carried old strategy after rebuild.
            spec['hiddenDimensionStrategy'] = _validate_hidden_dimension_strategy(hidden_dimension_strategy)
    else:
        # raw_spec may already be color-rewritten; normalize before sending to Sheets.
        spec = normalize_colors_in_obj(copy.deepcopy(normalized['raw_spec']))
        if title is not None:
            spec['title'] = title
        if hidden_dimension_strategy is not None:
            spec['hiddenDimensionStrategy'] = _validate_hidden_dimension_strategy(hidden_dimension_strategy)

    if style:
        spec = apply_chart_style(spec, style)
    return {'spec': spec}


def build_position_update_request(
    chart_id: int,
    current_position: dict,
    *,
    position_row: int | None = None,
    position_col: int | None = None,
    width_pixels: int | None = None,
    height_pixels: int | None = None,
) -> dict | None:
    """Build updateEmbeddedObjectPosition request, or None when nothing changed."""
    overlay = copy.deepcopy(current_position.get('overlayPosition', {}))
    anchor = copy.deepcopy(overlay.get('anchorCell', {}))
    changed_fields: list[str] = []
    anchor_changed = False

    if position_row is not None and anchor.get('rowIndex') != position_row:
        anchor['rowIndex'] = position_row
        anchor_changed = True
    if position_col is not None and anchor.get('columnIndex') != position_col:
        anchor['columnIndex'] = position_col
        anchor_changed = True
    if width_pixels is not None and overlay.get('widthPixels') != width_pixels:
        overlay['widthPixels'] = width_pixels
        changed_fields.append('widthPixels')
    if height_pixels is not None and overlay.get('heightPixels') != height_pixels:
        overlay['heightPixels'] = height_pixels
        changed_fields.append('heightPixels')

    if anchor_changed:
        changed_fields.insert(0, 'anchorCell')
    if not changed_fields:
        return None

    overlay['anchorCell'] = anchor
    return {
        'updateEmbeddedObjectPosition': {
            'objectId': chart_id,
            'newPosition': {'overlayPosition': overlay},
            'fields': ','.join(changed_fields),
        }
    }


# ---------------------------------------------------------------------------
# Chart style (agent nested ``style`` → ChartSpec)
# ---------------------------------------------------------------------------

_LEGEND_ALIASES = {
    'BOTTOM': 'BOTTOM_LEGEND',
    'LEFT': 'LEFT_LEGEND',
    'RIGHT': 'RIGHT_LEGEND',
    'TOP': 'TOP_LEGEND',
    'NONE': 'NO_LEGEND',
    'NO_LEGEND': 'NO_LEGEND',
    'BOTTOM_LEGEND': 'BOTTOM_LEGEND',
    'LEFT_LEGEND': 'LEFT_LEGEND',
    'RIGHT_LEGEND': 'RIGHT_LEGEND',
    'TOP_LEGEND': 'TOP_LEGEND',
}
_AXIS_ALIASES = {
    'LEFT': 'LEFT_AXIS',
    'RIGHT': 'RIGHT_AXIS',
    'BOTTOM': 'BOTTOM_AXIS',
    'LEFT_AXIS': 'LEFT_AXIS',
    'RIGHT_AXIS': 'RIGHT_AXIS',
    'BOTTOM_AXIS': 'BOTTOM_AXIS',
}
_STACKED_ALIASES = {
    'NONE': 'NOT_STACKED',
    'NOT_STACKED': 'NOT_STACKED',
    'STACKED': 'STACKED',
    'PERCENT_STACKED': 'PERCENT_STACKED',
}
_LINE_STYLES = frozenset(
    {
        'LINE_DASH_TYPE_UNSPECIFIED',
        'INVISIBLE',
        'CUSTOM',
        'SOLID',
        'DOTTED',
        'MEDIUM_DASHED',
        'MEDIUM_DASHED_DOTTED',
        'LONG_DASHED',
        'LONG_DASHED_DOTTED',
    }
)
_POINT_SHAPES = frozenset(
    {
        'POINT_SHAPE_UNSPECIFIED',
        'CIRCLE',
        'DIAMOND',
        'HEXAGON',
        'PENTAGON',
        'SQUARE',
        'STAR',
        'TRIANGLE',
        'X_MARK',
    }
)
_SERIES_TYPES = frozenset({'BAR', 'LINE', 'AREA', 'COLUMN', 'SCATTER', 'COMBO', 'STEPPED_AREA'})
# Accepted keys per agent ``style`` block. Anything else is rejected instead of
# silently dropped. ``border`` is consumed by sheets_client (updateEmbeddedObjectBorder),
# and ``text_format`` / ``gridlines`` stay listed so their own "not supported by
# Sheets API" messages win over a generic unknown-key rejection.
_STYLE_KEYS = frozenset(
    {
        'font_name',
        'background_color',
        'title_text_format',
        'legend',
        'header_count',
        'stacked_type',
        'three_dimensional',
        'data_labels',
        'axes',
        'series',
        'border',
    }
)
_LEGEND_KEYS = frozenset({'position', 'text_format'})
_AXIS_KEYS = frozenset({'title', 'title_text_format', 'view_window', 'number_format', 'gridlines'})
_VIEW_WINDOW_KEYS = frozenset({'min', 'max'})
_DATA_LABEL_KEYS = frozenset({'enabled', 'series_indexes'})
_SERIES_KEYS = frozenset(
    {
        'index',
        'source_column',
        'source_row',
        'color',
        'line_style',
        'lineStyle',
        'line_width',
        'point_shape',
        'point_size',
        'target_axis',
        'type',
    }
)
_LINE_STYLE_KEYS = frozenset({'type', 'width'})
# MCP-only spellings of the line style; never copied onto a BasicChartSeries.
_LINE_STYLE_ALIASES = frozenset({'line_style', 'lineStyle', 'line_width'})
_PIE_FORBIDDEN_STYLE_KEYS = frozenset({'header_count', 'stacked_type', 'data_labels', 'axes', 'series'})
_VISUAL_SPEC_KEYS = frozenset(
    {
        'fontName',
        'backgroundColor',
        'backgroundColorStyle',
        'titleTextFormat',
        'subtitleTextFormat',
        'hiddenDimensionStrategy',
    }
)
_VISUAL_BASIC_KEYS = frozenset(
    {
        'legendPosition',
        'headerCount',
        'stackedType',
        'threeDimensional',
        'totalDataLabel',
        'lineSmoothing',
        'compareMode',
    }
)


def _legend_position(value: str) -> str:
    """Map agent legend position aliases to Sheets BasicChartLegendPosition."""
    key = str(value).upper()
    mapped = _LEGEND_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f'invalid_input:style:legend.position {value!r}')
    return mapped


def _axis_position(value: str) -> str:
    """Map agent axis aliases (LEFT/RIGHT/BOTTOM) to Sheets axis position enums."""
    key = str(value).upper()
    mapped = _AXIS_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f'invalid_input:style:axis {value!r}')
    return mapped


def _stacked_type(value: str) -> str:
    """Map agent stacking aliases; NONE means NOT_STACKED."""
    key = str(value).upper()
    mapped = _STACKED_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f'invalid_input:style:stacked_type {value!r}')
    return mapped


def _color_style_from_agent(color: Any) -> dict[str, Any]:
    """Build a Sheets ColorStyle from hex, theme:NAME, or RGB dict."""
    if isinstance(color, str) and color.startswith('theme:'):
        wrapped = {'themeColor': color}
    elif isinstance(color, str):
        wrapped = {'rgbColor': color}
    elif isinstance(color, dict) and ('themeColor' in color or 'rgbColor' in color):
        wrapped = dict(color)
    else:
        wrapped = {'rgbColor': color}
    return normalize_colors_in_obj(wrapped)


def _reject_unknown_keys(value: Any, allowed: frozenset[str], path: str) -> None:
    """Reject keys the MCP does not implement in one agent style block.

    ``path`` is the dotted/indexed location reported to the agent (e.g.
    ``style:series[0]``). Non-dict values are left to the block's own merge code,
    which reports shape problems with its established message.
    """
    if not isinstance(value, dict):
        return
    for key in value:
        if key not in allowed:
            raise ValueError(f"invalid_input:{path}:unknown key '{key}'")


def _line_dash_type(value: Any) -> str:
    """Validate a dash type against Sheets LineDashType, case-insensitively."""
    dash = str(value).upper()
    if dash not in _LINE_STYLES:
        raise ValueError(f'invalid_input:style:line_style {value!r}')
    return dash


def _normalize_series_line_style(patch: dict, path: str) -> dict:
    """Collapse the accepted line-style spellings of one series patch into a LineStyle dict.

    Accepts ``line_style`` or its camelCase ``lineStyle`` alias as either a dash-type
    string or an API-shaped ``{type, width}`` object, plus a sibling ``line_width``.
    Returns only canonical Sheets ``LineStyle`` members (``type`` / ``width``), so no
    MCP-only alias can reach a ChartSpec; members left out keep whatever the series
    already carries. Both spellings together, or a nested ``width`` that disagrees with
    ``line_width``, are rejected rather than resolved by a silent precedence rule.
    """
    if 'line_style' in patch and 'lineStyle' in patch:
        raise ValueError(f'invalid_input:{path}:line_style and lineStyle both set')
    line: dict[str, Any] = {}
    if 'line_style' in patch or 'lineStyle' in patch:
        raw = patch['line_style'] if 'line_style' in patch else patch['lineStyle']
        if isinstance(raw, dict):
            _reject_unknown_keys(raw, _LINE_STYLE_KEYS, f'{path}:line_style')
            if 'type' in raw:
                line['type'] = _line_dash_type(raw['type'])
            if 'width' in raw:
                line['width'] = raw['width']
        else:
            line['type'] = _line_dash_type(raw)
    if 'line_width' in patch:
        if 'width' in line and line['width'] != patch['line_width']:
            raise ValueError(f'invalid_input:{path}:line_style.width conflicts with line_width')
        line['width'] = patch['line_width']
    return line


def _normalized_style(style: dict) -> dict:
    """Validate every agent style block and return a copy with canonical series line styles.

    Runs before any ChartSpec is mutated, so a rejected style leaves the spec untouched.
    ``axes`` must be an object and ``series`` a list when present. Series patches come back
    with ``line_style`` as a Sheets ``LineStyle`` dict and the ``lineStyle`` / ``line_width``
    spellings dropped; every other block is passed through unchanged after its keys are
    checked. ``title_text_format`` and ``number_format`` values stay opaque — they are
    already API-shaped objects.
    """
    _reject_unknown_keys(style, _STYLE_KEYS, 'style')
    legend = style.get('legend')
    if 'legend' in style and not isinstance(legend, dict):
        raise ValueError('invalid_input:style:legend:expected an object')
    _reject_unknown_keys(legend, _LEGEND_KEYS, 'style:legend')
    axes = style.get('axes')
    if axes is not None and not isinstance(axes, dict):
        raise ValueError('invalid_input:style:axes:expected an object')
    for axis_key, axis_patch in (axes or {}).items():
        axis_path = f'style:axes.{axis_key}'
        if not isinstance(axis_patch, dict):
            raise ValueError(f'invalid_input:{axis_path}:expected an object')
        _reject_unknown_keys(axis_patch, _AXIS_KEYS, axis_path)
        _reject_unknown_keys(axis_patch.get('view_window'), _VIEW_WINDOW_KEYS, f'{axis_path}.view_window')
    _reject_unknown_keys(style.get('data_labels'), _DATA_LABEL_KEYS, 'style:data_labels')

    out = dict(style)
    if 'series' in style:
        series = style['series']
        if not isinstance(series, list):
            raise ValueError('invalid_input:style:series:expected a list')
        normalized_series: list[dict[str, Any]] = []
        for position, patch in enumerate(series):
            path = f'style:series[{position}]'
            if not isinstance(patch, dict):
                raise ValueError(f'invalid_input:{path}:expected an object')
            _reject_unknown_keys(patch, _SERIES_KEYS, path)
            entry = {key: value for key, value in patch.items() if key not in _LINE_STYLE_ALIASES}
            line = _normalize_series_line_style(patch, path)
            if line:
                entry['line_style'] = line
            normalized_series.append(entry)
        out['series'] = normalized_series
    return out


def _merge_text_format(existing: dict | None, patch: dict) -> dict:
    """Deep-merge TextFormat-like dicts with color normalization on the result."""
    merged = dict(existing or {})
    merged.update(patch)
    return normalize_colors_in_obj(merged)


def _ensure_basic_axis(basic: dict, position: str) -> dict:
    """Return the BasicChartAxis dict for ``position``, creating it if missing."""
    axes = basic.setdefault('axis', [])
    for entry in axes:
        if entry.get('position') == position:
            return entry
    entry = {'position': position}
    axes.append(entry)
    return entry


def _merge_axis_style(basic: dict, axis_key: str, patch: dict) -> None:
    """Apply one axes.<LEFT|RIGHT|BOTTOM> patch onto basicChart.axis[]."""
    if 'gridlines' in patch:
        raise ValueError('invalid_input:style:gridlines not supported by Sheets API')
    position = _axis_position(axis_key)
    axis = _ensure_basic_axis(basic, position)
    if 'title' in patch:
        axis['title'] = patch['title']
    if 'title_text_format' in patch:
        axis['format'] = _merge_text_format(axis.get('format'), patch['title_text_format'])
    if 'view_window' in patch:
        vw = dict(axis.get('viewWindowOptions') or {})
        window = patch['view_window'] or {}
        if 'min' in window and window['min'] is not None:
            vw['viewWindowMin'] = window['min']
        if 'max' in window and window['max'] is not None:
            vw['viewWindowMax'] = window['max']
        if 'min' in window or 'max' in window:
            vw['viewWindowMode'] = 'EXPLICIT'
        axis['viewWindowOptions'] = vw
    # number_format is a client-side cell side-effect — ignored here intentionally.


def _merge_series_style(series_entry: dict, patch: dict) -> None:
    """Patch one basicChart.series[] entry; omit keys keep existing fields.

    Assumes ``patch`` came through ``_normalized_style``, so ``line_style`` is already
    a validated Sheets ``LineStyle`` dict whose omitted members keep the series' own.
    """
    if 'color' in patch:
        series_entry['colorStyle'] = _color_style_from_agent(patch['color'])
    if patch.get('line_style'):
        line = dict(series_entry.get('lineStyle') or {})
        line.update(patch['line_style'])
        series_entry['lineStyle'] = line
    if 'point_shape' in patch or 'point_size' in patch:
        point = dict(series_entry.get('pointStyle') or {})
        if 'point_shape' in patch:
            shape = str(patch['point_shape']).upper()
            if shape not in _POINT_SHAPES:
                raise ValueError(f'invalid_input:style:point_shape {patch["point_shape"]!r}')
            point['shape'] = shape
        if 'point_size' in patch:
            point['size'] = patch['point_size']
        series_entry['pointStyle'] = point
    if 'target_axis' in patch:
        series_entry['targetAxis'] = _axis_position(patch['target_axis'])
    if 'type' in patch:
        stype = str(patch['type']).upper()
        if stype not in _SERIES_TYPES:
            raise ValueError(f'invalid_input:style:series.type {patch["type"]!r}')
        series_entry['type'] = stype


def _parse_source_column(value: Any, path: str) -> int:
    """Parse an absolute zero-based column integer or A1 column letters.

    Letter-only strings use ``column_letters_to_index`` after selector validation
    so malformed values keep ``invalid_input:{path}:source_column`` rather than
    the ranges helper's own error.
    """
    if isinstance(value, bool):
        raise ValueError(f'invalid_input:{path}:source_column {value!r}')
    if isinstance(value, int):
        if value >= 0:
            return value
        raise ValueError(f'invalid_input:{path}:source_column {value!r}')
    if not isinstance(value, str) or re.fullmatch(r'[A-Za-z]+', value) is None:
        raise ValueError(f'invalid_input:{path}:source_column {value!r}')
    return column_letters_to_index(value)


def _parse_source_row(value: Any, path: str) -> int:
    """Validate an absolute zero-based row integer for an MCP source selector."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'invalid_input:{path}:source_row {value!r}')
    return value


def _series_source_ranges(series_entry: dict) -> list[dict]:
    """Return every GridRange carried by one BasicChartSeries ChartData."""
    sources = series_entry.get('series', {}).get('sourceRange', {}).get('sources', [])
    return [source for source in sources if isinstance(source, dict)]


def _resolve_series_targets(series_list: list[dict], patch: dict, path: str) -> list[dict]:
    """Resolve one MCP selector to existing BasicChartSeries entries.

    Source selectors search every API source range and can return multiple
    entries. They never synthesize series merely because a row or column lies
    inside the chart's broader data rectangle.
    """
    selectors = [key for key in ('index', 'source_column', 'source_row') if key in patch]
    if len(selectors) != 1:
        raise ValueError(f'invalid_input:{path}:requires exactly one of index, source_column, source_row')

    selector = selectors[0]
    if selector == 'index':
        index = patch['index']
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(series_list):
            raise ValueError(f'invalid_input:{path}:index {index!r}')
        return [series_list[index]]

    if selector == 'source_column':
        wanted = _parse_source_column(patch[selector], path)
        dimension = 'columns'
        start_key = 'startColumnIndex'
        end_key = 'endColumnIndex'
    else:
        wanted = _parse_source_row(patch[selector], path)
        dimension = 'rows'
        start_key = 'startRowIndex'
        end_key = 'endRowIndex'

    targets: list[dict] = []
    available: set[int] = set()
    for entry in series_list:
        matched = False
        for source in _series_source_ranges(entry):
            start = source.get(start_key)
            end = source.get(end_key)
            if isinstance(start, int) and isinstance(end, int) and end - start == 1:
                available.add(start)
                matched = matched or start == wanted
        if matched:
            targets.append(entry)
    if not targets:
        raise ValueError(
            f'invalid_input:{path}:{selector} {patch[selector]!r} has no matching series; '
            f'available source {dimension}: {sorted(available)}'
        )
    return targets


def _apply_data_labels(basic: dict, data_labels: dict) -> None:
    """Enable or clear data labels on selected series indexes."""
    enabled = bool(data_labels.get('enabled', True))
    indexes = data_labels.get('series_indexes')
    series_list = basic.get('series') or []
    if indexes is None:
        indexes = list(range(len(series_list)))
    for idx in indexes:
        if not isinstance(idx, int) or idx < 0 or idx >= len(series_list):
            raise ValueError(f'invalid_input:style:data_labels series index {idx!r}')
        if enabled:
            series_list[idx]['dataLabel'] = {'type': 'DATA'}
        else:
            series_list[idx]['dataLabel'] = {'type': 'NONE'}


def _apply_basic_chart_style(spec: dict, style: dict) -> None:
    """Mutate basicChart fields from agent style (assumes basicChart present)."""
    basic = spec['basicChart']
    if 'legend' in style:
        legend = style['legend'] or {}
        if 'text_format' in legend:
            raise ValueError('invalid_input:style:legend.text_format not supported by Sheets API')
        if 'position' in legend:
            basic['legendPosition'] = _legend_position(legend['position'])
    if 'header_count' in style:
        basic['headerCount'] = style['header_count']
    if 'stacked_type' in style:
        basic['stackedType'] = _stacked_type(style['stacked_type'])
    if 'three_dimensional' in style:
        basic['threeDimensional'] = bool(style['three_dimensional'])
    if 'data_labels' in style:
        _apply_data_labels(basic, style['data_labels'] or {})
    if 'axes' in style:
        for axis_key, patch in (style['axes'] or {}).items():
            _merge_axis_style(basic, axis_key, patch or {})
    if 'series' in style:
        series_list = basic.get('series') or []
        for position, patch in enumerate(style['series'] or []):
            path = f'style:series[{position}]'
            for target in _resolve_series_targets(series_list, patch, path):
                _merge_series_style(target, patch)


def _apply_pie_chart_style(spec: dict, style: dict) -> None:
    """Mutate pieChart fields; reject basicChart-only style keys.

    PieChartSpec has no per-slice ColorStyle — ``series`` cannot be styled via the
    Sheets API, so any ``series`` key is rejected (not silently ignored).
    """
    if 'series' in style:
        raise ValueError('invalid_input:style:series color/style not supported for pie charts by Sheets API')
    forbidden = sorted(k for k in style if k in _PIE_FORBIDDEN_STYLE_KEYS and k != 'series')
    if forbidden:
        raise ValueError(f'invalid_input:style:not valid for pie chart: {", ".join(forbidden)}')
    pie = spec['pieChart']
    if 'legend' in style:
        legend = style['legend'] or {}
        if 'text_format' in legend:
            raise ValueError('invalid_input:style:legend.text_format not supported by Sheets API')
        if 'position' in legend:
            pie['legendPosition'] = _legend_position(legend['position'])
    if 'three_dimensional' in style:
        pie['threeDimensional'] = bool(style['three_dimensional'])


def apply_chart_style(spec: dict, style: dict | None) -> dict:
    """Deep-merge agent style into a ChartSpec copy; omit keys keep existing values.

    Assumes ``style`` uses the agent schema from the chart-styling design.
    Raises ``invalid_input:style:…`` for keys outside a block's allow-list, unknown
    enums, OOB series indexes, line-style spelling/width conflicts, pie-incompatible
    keys, and unsupported gridlines / legend text format. Validation and line-style
    normalization run first, so a rejected style never leaves a half-styled spec.
    Colors are normalized via ``normalize_colors_in_obj``.
    """
    if not style:
        return spec
    style = _normalized_style(style)
    out = copy.deepcopy(spec)
    if 'font_name' in style:
        out['fontName'] = style['font_name']
    if 'background_color' in style:
        out['backgroundColorStyle'] = _color_style_from_agent(style['background_color'])
    if 'title_text_format' in style:
        out['titleTextFormat'] = _merge_text_format(out.get('titleTextFormat'), style['title_text_format'])
    if 'basicChart' in out:
        _apply_basic_chart_style(out, style)
    elif 'pieChart' in out:
        _apply_pie_chart_style(out, style)
    else:
        # Unsupported kinds: only global ChartSpec fields above apply.
        basic_only = sorted(k for k in style if k in _PIE_FORBIDDEN_STYLE_KEYS or k == 'three_dimensional')
        if basic_only:
            raise ValueError(f'invalid_input:style:unsupported chart kind cannot apply: {", ".join(basic_only)}')
    return out


def _series_visual_fields(entry: dict) -> dict:
    """Copy style-related keys from one BasicChartSeries entry."""
    visual: dict[str, Any] = {}
    for key in ('colorStyle', 'color', 'lineStyle', 'pointStyle', 'targetAxis', 'type', 'dataLabel'):
        if key in entry:
            visual[key] = copy.deepcopy(entry[key])
    return visual


def carry_chart_visuals(old_spec: dict, new_spec: dict) -> dict:
    """Copy visual ChartSpec fields from old_spec onto new_spec; match series by index.

    Used after structure rebuild so omit-style updates do not wipe house colors.
    ``old_spec`` may contain agent-rewritten hex colors; they are normalized for
    the Sheets write path.
    """
    out = copy.deepcopy(new_spec)
    old = normalize_colors_in_obj(copy.deepcopy(old_spec)) if old_spec else {}
    for key in _VISUAL_SPEC_KEYS:
        if key in old:
            out[key] = copy.deepcopy(old[key])
    if 'basicChart' in out and 'basicChart' in old:
        old_basic = old['basicChart']
        new_basic = out['basicChart']
        for key in _VISUAL_BASIC_KEYS:
            if key in old_basic:
                new_basic[key] = copy.deepcopy(old_basic[key])
        if 'axis' in old_basic:
            new_basic['axis'] = copy.deepcopy(old_basic['axis'])
        old_series = old_basic.get('series') or []
        new_series = new_basic.get('series') or []
        for idx, entry in enumerate(new_series):
            if idx < len(old_series):
                entry.update(_series_visual_fields(old_series[idx]))
    if 'pieChart' in out and 'pieChart' in old:
        old_pie = old['pieChart']
        new_pie = out['pieChart']
        for key in ('legendPosition', 'threeDimensional', 'pieHole'):
            if key in old_pie:
                new_pie[key] = copy.deepcopy(old_pie[key])
    return out


def build_border_update_request(chart_id: int, border: dict) -> dict:
    """Build updateEmbeddedObjectBorder from agent border {color, visible?}."""
    if border.get('visible') is False:
        # Clear by setting a white border colorStyle (Sheets has no explicit hide flag).
        color_style = {'rgbColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
    elif 'color' in border:
        color_style = _color_style_from_agent(border['color'])
    else:
        raise ValueError('invalid_input:style:border requires color or visible=false')
    return {
        'updateEmbeddedObjectBorder': {
            'objectId': chart_id,
            'border': {'colorStyle': color_style},
            'fields': 'colorStyle',
        }
    }


def build_axis_number_format_requests(spec: dict, style: dict) -> list[dict]:
    """Build repeatCell requests for axes.*.number_format using chart source ranges.

    ChartSpec cannot carry axis tick number formats; Sheets inherits them from
    the domain (BOTTOM) or series value cells (LEFT/RIGHT).
    """
    axes = (style or {}).get('axes') or {}
    if not axes:
        return []
    basic = spec.get('basicChart') or {}
    series_list = basic.get('series') or []
    domain_src = None
    if basic.get('domains'):
        domain_src = _first_source(basic['domains'][0].get('domain', {}))

    requests: list[dict[str, Any]] = []
    for axis_key, patch in axes.items():
        if not patch or 'number_format' not in patch:
            continue
        if 'gridlines' in patch:
            raise ValueError('invalid_input:style:gridlines not supported by Sheets API')
        position = _axis_position(axis_key)
        number_format = patch['number_format']
        grids: list[dict] = []
        if position == 'BOTTOM_AXIS':
            if domain_src is not None:
                grids.append(domain_src)
        else:
            for entry in series_list:
                target = entry.get('targetAxis', 'LEFT_AXIS')
                if target == position:
                    src = _first_source(entry.get('series', {}))
                    if src is not None:
                        grids.append(src)
        for grid in grids:
            requests.append(
                {
                    'repeatCell': {
                        'range': {
                            'sheetId': grid['sheetId'],
                            'startRowIndex': grid['startRowIndex'],
                            'endRowIndex': grid['endRowIndex'],
                            'startColumnIndex': grid['startColumnIndex'],
                            'endColumnIndex': grid['endColumnIndex'],
                        },
                        'cell': {'userEnteredFormat': {'numberFormat': number_format}},
                        'fields': 'userEnteredFormat.numberFormat',
                    }
                }
            )
        if not grids:
            raise ValueError(f'invalid_input:style:axes.{axis_key}.number_format has no matching source ranges')
    return requests
