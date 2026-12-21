# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Geometry-only conditional-format coverage helpers for format-region reads."""

from typing import Any

from .ranges import GridRange, format_grid_range_a1

Rect = tuple[int, int, int, int]


def rects_intersect(a: Rect, b: Rect) -> bool:
    """Return whether two exclusive rectangles overlap."""
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def intersect_rects(a: Rect, b: Rect) -> Rect | None:
    """Return the exclusive intersection of two rectangles, if non-empty."""
    start_row, start_col = max(a[0], b[0]), max(a[1], b[1])
    end_row, end_col = min(a[2], b[2]), min(a[3], b[3])
    if start_row >= end_row or start_col >= end_col:
        return None
    return (start_row, start_col, end_row, end_col)


def _rect_from_api_range(
    range_body: dict[str, Any],
    *,
    default_end_row: int = 10**9,
    default_end_col: int = 10**9,
) -> Rect:
    """Map a possibly unbounded Sheets API GridRange to an exclusive rectangle."""
    start_row = int(range_body.get('startRowIndex') or 0)
    start_col = int(range_body.get('startColumnIndex') or 0)
    end_row = int(range_body['endRowIndex']) if range_body.get('endRowIndex') is not None else default_end_row
    end_col = int(range_body['endColumnIndex']) if range_body.get('endColumnIndex') is not None else default_end_col
    return (start_row, start_col, end_row, end_col)


def filter_intersecting_rules(rules: list[dict[str, Any]], analyzed: Rect) -> list[dict[str, Any]]:
    """Return rule entries whose API ranges intersect the analyzed rectangle."""
    filtered: list[dict[str, Any]] = []
    for index, rule in enumerate(rules):
        ranges_abs = [
            rect
            for range_body in rule.get('ranges') or []
            if rects_intersect(rect := _rect_from_api_range(range_body), analyzed)
        ]
        if ranges_abs:
            filtered.append({'index': index, 'rule': rule, 'ranges_abs': ranges_abs})
    return filtered


def covering_indexes_grid(
    *,
    n_rows: int,
    n_cols: int,
    filtered_rules: list[dict[str, Any]],
    analyzed_origin: tuple[int, int],
) -> list[list[list[int]]]:
    """Build sorted unique covering rule indexes for each analyzed-grid cell.

    Iterates only the clipped intersection of each rule range with the analyzed
    window (not a full O(rules × cells) rescan), so large whole-sheet reads stay
    proportional to covered area.
    """
    origin_row, origin_col = analyzed_origin
    analyzed = (origin_row, origin_col, origin_row + n_rows, origin_col + n_cols)
    grid: list[list[list[int]]] = [[[] for _ in range(n_cols)] for _ in range(n_rows)]
    for entry in filtered_rules:
        index = int(entry['index'])
        for rule_rect in entry['ranges_abs']:
            clipped = intersect_rects(rule_rect, analyzed)
            if clipped is None:
                continue
            start_row, start_col, end_row, end_col = clipped
            for sheet_row in range(start_row, end_row):
                row = sheet_row - origin_row
                for sheet_col in range(start_col, end_col):
                    col = sheet_col - origin_col
                    grid[row][col].append(index)
    return [[sorted(set(indexes)) for indexes in row] for row in grid]


def _format_keys_from_format(format_body: dict[str, Any] | None) -> list[str]:
    """Return lightweight CellFormat keys, expanding textFormat leaf keys."""
    if not isinstance(format_body, dict):
        return []
    keys: list[str] = []
    for key, value in sorted(format_body.items()):
        if key == 'textFormat' and isinstance(value, dict):
            keys.extend(f'textFormat.{subkey}' for subkey in sorted(value))
        else:
            keys.append(key)
    return keys


def summarize_rule(*, index: int, rule: dict[str, Any], analyzed: Rect, sheet_id: int) -> dict[str, Any]:
    """Build a concise conditional-format rule catalog entry."""
    boolean_rule = rule.get('booleanRule')
    if isinstance(boolean_rule, dict):
        condition_type = (boolean_rule.get('condition') or {}).get('type') or 'UNKNOWN'
        format_keys = _format_keys_from_format(boolean_rule.get('format'))
    elif isinstance(rule.get('gradientRule'), dict):
        condition_type = 'GRADIENT'
        gradient_rule = rule['gradientRule']
        format_keys = [
            point
            for point in ('minpoint', 'midpoint', 'maxpoint')
            if (gradient_rule.get(point) or {}).get('color') or (gradient_rule.get(point) or {}).get('colorStyle')
        ]
    else:
        condition_type = 'UNKNOWN'
        format_keys = []

    ranges = []
    for range_body in rule.get('ranges') or []:
        clipped = intersect_rects(_rect_from_api_range(range_body), analyzed)
        if clipped is None:
            continue
        start_row, start_col, end_row, end_col = clipped
        ranges.append(
            format_grid_range_a1(
                GridRange(
                    sheet_id=sheet_id,
                    start_row=start_row,
                    end_row=end_row,
                    start_col=start_col,
                    end_col=end_col,
                )
            )
        )
    return {
        'index': index,
        'condition_type': condition_type,
        'ranges': ranges,
        'format_keys': format_keys,
    }


def build_rules_catalog(filtered: list[dict[str, Any]], *, analyzed: Rect, sheet_id: int) -> list[dict[str, Any]]:
    """Summarize filtered rules in their sheet-local rule-index order."""
    return [
        summarize_rule(index=entry['index'], rule=entry['rule'], analyzed=analyzed, sheet_id=sheet_id)
        for entry in filtered
    ]
