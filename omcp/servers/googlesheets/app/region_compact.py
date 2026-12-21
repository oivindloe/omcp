# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Shared rectangle compaction for Sheets cell-grid overviews."""

import json
from typing import Any

from .ranges import GridRange, format_grid_range_a1, parse_a1_grid_range

Rect = tuple[int, int, int, int]  # start_row, start_col, end_row, end_col (exclusive)


def largest_rectangle_from(mask: list[list[bool]], origin_r: int, origin_c: int) -> Rect:
    """Find a maximal-area all-true rectangle seeded at the first true cell."""
    width_limit = 0
    row = mask[origin_r]
    c = origin_c
    while c < len(row) and row[c]:
        width_limit += 1
        c += 1
    best: Rect = (origin_r, origin_c, origin_r + 1, origin_c + 1)
    best_area = 1
    for width in range(1, width_limit + 1):
        height = 1
        r = origin_r + 1
        while r < len(mask):
            if origin_c + width > len(mask[r]):
                break
            if not all(mask[r][origin_c + i] for i in range(width)):
                break
            height += 1
            r += 1
        area = width * height
        if area > best_area:
            best_area = area
            best = (origin_r, origin_c, origin_r + height, origin_c + width)
    return best


def cover_mask_with_rectangles(mask: list[list[bool]]) -> list[Rect]:
    """Greedily cover all True cells with disjoint maximal rectangles."""
    rows = len(mask)
    cols = max((len(row) for row in mask), default=0)
    work = [[False] * cols for _ in range(rows)]
    for r, row in enumerate(mask):
        for c, value in enumerate(row):
            work[r][c] = bool(value)
    rects: list[Rect] = []
    while True:
        seed = next(
            ((r, c) for r in range(rows) for c in range(cols) if work[r][c]),
            None,
        )
        if seed is None:
            return rects
        r0, c0, r1, c1 = largest_rectangle_from(work, *seed)
        for r in range(r0, r1):
            for c in range(c0, c1):
                work[r][c] = False
        rects.append((r0, c0, r1, c1))


def rect_to_a1(rect: Rect) -> str:
    """Convert an exclusive zero-based rectangle to closed A1 notation."""
    r0, c0, r1, c1 = rect
    return format_grid_range_a1(GridRange(sheet_id=0, start_row=r0, end_row=r1, start_col=c0, end_col=c1))


def shift_a1(a1: str, *, row_offset: int, col_offset: int) -> str:
    """Translate one closed A1 string by zero-based row and column offsets."""
    grid = parse_a1_grid_range(a1, sheet_id=0)
    return format_grid_range_a1(
        GridRange(
            sheet_id=0,
            start_row=grid.start_row + row_offset,
            end_row=grid.end_row + row_offset,
            start_col=grid.start_col + col_offset,
            end_col=grid.end_col + col_offset,
        )
    )


def apply_range_budget(
    section_specs: list[tuple[str, list[str], dict[str, Any]]],
    *,
    max_ranges: int,
    reserve_base: int = 0,
) -> tuple[list[dict[str, Any]], int, int]:
    """Keep ordered ranges within a global budget and report omitted count."""
    budget = max(0, max_ranges - reserve_base)
    sections: list[dict[str, Any]] = []
    kept = omitted = 0
    for _key, ranges, body in section_specs:
        kept_ranges: list[str] = []
        for a1 in ranges:
            if kept < budget:
                kept_ranges.append(a1)
                kept += 1
            else:
                omitted += 1
        if kept_ranges:
            sections.append({'ranges': kept_ranges, **body})
    return sections, kept, omitted


def shift_region_a1s(result: dict[str, Any], *, row_offset: int, col_offset: int) -> dict[str, Any]:
    """Shift analyzed range, base range, and section ranges by grid offsets."""
    if not row_offset and not col_offset:
        return result
    shifted = dict(result)
    if result.get('analyzed_range'):
        shifted['analyzed_range'] = shift_a1(result['analyzed_range'], row_offset=row_offset, col_offset=col_offset)
    base = result.get('base')
    if isinstance(base, dict) and base.get('range'):
        shifted_base = dict(base)
        shifted_base['range'] = shift_a1(base['range'], row_offset=row_offset, col_offset=col_offset)
        shifted['base'] = shifted_base
    sections = []
    for section in result.get('sections') or []:
        shifted_section = dict(section)
        shifted_section['ranges'] = [
            shift_a1(a1, row_offset=row_offset, col_offset=col_offset) for a1 in section.get('ranges') or []
        ]
        sections.append(shifted_section)
    shifted['sections'] = sections
    return shifted


def validation_rule_key(rule: dict[str, Any]) -> str:
    """Return a stable JSON key for a data-validation rule."""
    return json.dumps(rule, sort_keys=True, separators=(',', ':'))


def compact_validations(grid: list[list[Any]], *, max_ranges: int = 200) -> dict[str, Any]:
    """Compress non-empty validation rules into ordered sections by exact rule."""
    if max_ranges < 1:
        raise ValueError(f'invalid_max_ranges:{max_ranges}')
    if not grid or not any(grid):
        return {'sections': [], 'range_count': 0, 'truncated': False}

    n_rows = len(grid)
    n_cols = max(len(row) for row in grid)
    keys: list[list[str | None]] = []
    key_to_rule: dict[str, dict[str, Any]] = {}
    first_pos: dict[str, tuple[int, int]] = {}
    for r in range(n_rows):
        row_keys: list[str | None] = []
        for c in range(n_cols):
            cell = grid[r][c] if c < len(grid[r]) else None
            if not isinstance(cell, dict) or not cell:
                row_keys.append(None)
                continue
            key = validation_rule_key(cell)
            row_keys.append(key)
            key_to_rule[key] = cell
            first_pos.setdefault(key, (r, c))
        keys.append(row_keys)

    section_specs: list[tuple[str, list[str], dict[str, Any]]] = []
    for key in sorted(key_to_rule, key=first_pos.__getitem__):
        mask = [[keys[r][c] == key for c in range(n_cols)] for r in range(n_rows)]
        ranges = [rect_to_a1(rect) for rect in cover_mask_with_rectangles(mask)]
        section_specs.append((key, ranges, {'rule': key_to_rule[key]}))
    sections, kept, omitted = apply_range_budget(section_specs, max_ranges=max_ranges)
    result: dict[str, Any] = {'sections': sections, 'range_count': kept, 'truncated': omitted > 0}
    if omitted:
        result['ranges_omitted'] = omitted
    return result
