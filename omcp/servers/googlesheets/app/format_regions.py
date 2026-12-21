# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Compress a dense cell-format grid into base + exception A1 regions."""

import json
from typing import Any

from .ops import _is_rgb_color_dict, rewrite_colors_in_obj
from .region_compact import apply_range_budget, cover_mask_with_rectangles, rect_to_a1

FormatPair = tuple[dict[str, Any], dict[str, Any]]


def _as_dict(value: Any) -> dict[str, Any]:
    """Normalize missing/null format payloads to an empty dict."""
    return dict(value) if isinstance(value, dict) else {}


def canonicalize_format_pair(cell: dict[str, Any] | None) -> FormatPair:
    """Return a stable (userEnteredFormat, effectiveFormat) pair for one cell."""
    cell = cell or {}
    return (_as_dict(cell.get('userEnteredFormat')), _as_dict(cell.get('effectiveFormat')))


def format_pair_key(pair: FormatPair) -> str:
    """Stable string key for counting and grouping format pairs.

    Uses sorted-key JSON for each half of the pair joined by a NUL byte, which
    cannot appear in JSON text, so the two halves never collide across the join.
    """
    entered, effective = pair
    entered_json = json.dumps(entered, sort_keys=True, separators=(',', ':'))
    effective_json = json.dumps(effective, sort_keys=True, separators=(',', ':'))
    return f'{entered_json}\0{effective_json}'


def _empty_pair() -> FormatPair:
    """Return the empty format pair used for tie-breaking."""
    return ({}, {})


def _normalize_rule_indexes(rule_indexes: list[int] | None) -> list[int]:
    """Return sorted, duplicate-free covering rule indexes for one cell."""
    return sorted(set(rule_indexes or []))


def format_rule_key(pair: FormatPair, rule_indexes: list[int]) -> str:
    """Return a stable identity key for one format pair and its rule coverage."""
    return f'{format_pair_key(pair)}\0{json.dumps(rule_indexes, separators=(",", ":"))}'


def pick_base_key(counts: dict[str, int]) -> str:
    """Choose the most common identity; prefer empty formats and rule list on ties.

    Assumes: `counts` is non-empty. Empty wins only when it ties for the
    highest cell count — a minority of blank cells must not displace a
    majority style as base (that would explode exception ranges).
    """
    empty_key = format_rule_key(_empty_pair(), [])
    return max(counts, key=lambda k: (counts[k], 1 if k == empty_key else 0, k))


def compact_formats(
    grid: list[list[dict[str, Any]]],
    *,
    covering_rule_indexes: list[list[list[int]]] | None = None,
    max_ranges: int = 200,
) -> dict[str, Any]:
    """Compress a dense formats grid into base + non-overlapping exception sections.

    `grid[r][c]` is `{'userEnteredFormat', 'effectiveFormat'}` (values may be
    missing/None/{}, all treated as empty). Rows may be ragged; missing cells
    pad out to the widest row as empty format. `covering_rule_indexes` follows
    the same grid shape; missing cells are no rules and each cell's indexes are
    sorted and deduplicated before becoming part of its identity. `max_ranges`
    counts the base range plus every exception A1 string; when the exception
    count would exceed the budget, the first `max_ranges - 1` exception ranges
    (in section order, by first cell top-left) are kept and the rest are
    reported via `ranges_omitted`.

    Raises ValueError with message containing `invalid_max_ranges` when
    `max_ranges < 1`.
    """
    if max_ranges < 1:
        raise ValueError(f'invalid_max_ranges:{max_ranges}')
    if not grid or not any(grid):
        return {
            'analyzed_range': '',
            'base': None,
            'sections': [],
            'range_count': 0,
            'truncated': False,
        }

    n_rows = len(grid)
    n_cols = max(len(row) for row in grid)
    pairs: list[list[FormatPair]] = []
    normalized_rule_indexes: list[list[list[int]]] = []
    counts: dict[str, int] = {}
    key_to_pair: dict[str, FormatPair] = {}
    key_to_rule_indexes: dict[str, list[int]] = {}
    for r in range(n_rows):
        row_pairs: list[FormatPair] = []
        row_rule_indexes: list[list[int]] = []
        for c in range(n_cols):
            cell = grid[r][c] if c < len(grid[r]) else None
            pair = canonicalize_format_pair(cell)
            source_indexes = (
                covering_rule_indexes[r][c]
                if covering_rule_indexes is not None
                and r < len(covering_rule_indexes)
                and c < len(covering_rule_indexes[r])
                else []
            )
            rule_indexes = _normalize_rule_indexes(source_indexes)
            key = format_rule_key(pair, rule_indexes)
            row_pairs.append(pair)
            row_rule_indexes.append(rule_indexes)
            counts[key] = counts.get(key, 0) + 1
            key_to_pair[key] = pair
            key_to_rule_indexes[key] = rule_indexes
        pairs.append(row_pairs)
        normalized_rule_indexes.append(row_rule_indexes)

    analyzed = rect_to_a1((0, 0, n_rows, n_cols))
    base_key = pick_base_key(counts)
    base_pair = key_to_pair[base_key]
    base_rule_indexes = key_to_rule_indexes[base_key]

    # Cover each non-base format-and-coverage identity with maximal rectangles.
    section_specs: list[tuple[str, list[str], dict[str, Any]]] = []
    for key, pair in key_to_pair.items():
        if key == base_key:
            continue
        mask = [
            [format_rule_key(pairs[r][c], normalized_rule_indexes[r][c]) == key for c in range(n_cols)]
            for r in range(n_rows)
        ]
        rects = cover_mask_with_rectangles(mask)
        ranges = [rect_to_a1(rect) for rect in rects]
        section_specs.append(
            (
                key,
                ranges,
                {
                    'userEnteredFormat': pair[0],
                    'effectiveFormat': pair[1],
                    'rule_indexes': key_to_rule_indexes[key],
                },
            )
        )

    # Order sections by their format's first occurrence (top-left scan order),
    # matching the design's deterministic truncation order.
    first_pos: dict[str, tuple[int, int]] = {}
    for r in range(n_rows):
        for c in range(n_cols):
            key = format_rule_key(pairs[r][c], normalized_rule_indexes[r][c])
            if key not in first_pos:
                first_pos[key] = (r, c)
    section_specs.sort(key=lambda spec: first_pos[spec[0]])
    sections, kept, omitted = apply_range_budget(section_specs, max_ranges=max_ranges, reserve_base=1)

    truncated = omitted > 0
    result: dict[str, Any] = {
        'analyzed_range': analyzed,
        'base': {
            'range': analyzed,
            'userEnteredFormat': base_pair[0],
            'effectiveFormat': base_pair[1],
            'rule_indexes': base_rule_indexes,
        },
        'sections': sections,
        'range_count': 1 + kept,
        'truncated': truncated,
    }
    if truncated:
        result['ranges_omitted'] = omitted
    return result


def deep_format_delta(value: Any, base: Any) -> Any:
    """Return the nested subset of ``value`` that differs from ``base``.

    Sheets Color leaves (``{red,green,blue[,alpha]}``) compare as wholes —
    channel-by-channel recursion would drop shared channels and let a later
    ``rgb_to_hex`` invent a wrong color. Non-dict leaves use ``!=``. For
    ordinary dicts, recurse key-by-key over ``value``; keys only in ``base``
    cannot be expressed as a subset of ``value``, so the whole ``value`` is
    emitted when ``base`` has any key ``value`` lacks (e.g. cleared italic).
    """
    if _is_rgb_color_dict(value) or _is_rgb_color_dict(base):
        return value if value != base else {}
    if not isinstance(value, dict) or not isinstance(base, dict):
        return value if value != base else {}
    if any(key not in value for key in base):
        return value if value != base else {}
    out: dict[str, Any] = {}
    for key, child in value.items():
        if key not in base:
            out[key] = child
            continue
        if isinstance(child, dict) and isinstance(base[key], dict):
            nested = deep_format_delta(child, base[key])
            if nested:
                out[key] = nested
        elif child != base[key]:
            out[key] = child
    return out


def present_format_regions(compact: dict[str, Any]) -> dict[str, Any]:
    """Reshape ``compact_formats`` output for agents: computed ``format``,
    deltas from base, and inline hex/theme colors.

    Compaction identity (base/section selection) is unchanged — this is a
    presentation-only pass applied afterward. ``base.format`` is the full
    effective style (hex-rewritten); ``base.userEnteredFormat`` is included
    only when non-empty. Each section's ``format`` is a deep delta of its
    effective format against ``base.format``, and its ``userEnteredFormat``
    (when present) is a deep delta against ``base.userEnteredFormat`` —
    both omitted entirely when their delta is empty, so a section whose
    only distinction from base is its `rule_indexes` carries no format
    keys at all. When ``compact['base']`` is falsy (empty sheet), ``compact``
    is returned unchanged.
    """
    if not compact.get('base'):
        return compact
    base_in = compact['base']
    base_entered = base_in.get('userEnteredFormat') or {}
    base_effective = base_in.get('effectiveFormat') or {}
    base_out: dict[str, Any] = {
        'range': base_in['range'],
        'format': rewrite_colors_in_obj(base_effective),
        'rule_indexes': base_in.get('rule_indexes') or [],
    }
    entered_base_pres = rewrite_colors_in_obj(base_entered)
    if entered_base_pres:
        base_out['userEnteredFormat'] = entered_base_pres

    sections_out: list[dict[str, Any]] = []
    for section in compact.get('sections') or []:
        sec_entered = section.get('userEnteredFormat') or {}
        sec_effective = section.get('effectiveFormat') or {}
        fmt_delta = deep_format_delta(sec_effective, base_effective)
        entered_delta = deep_format_delta(sec_entered, base_entered)
        item: dict[str, Any] = {
            'ranges': section.get('ranges') or [],
            'rule_indexes': section.get('rule_indexes') or [],
        }
        if fmt_delta:
            item['format'] = rewrite_colors_in_obj(fmt_delta)
        if entered_delta:
            item['userEnteredFormat'] = rewrite_colors_in_obj(entered_delta)
        sections_out.append(item)

    out = dict(compact)
    out['base'] = base_out
    out['sections'] = sections_out
    return out
