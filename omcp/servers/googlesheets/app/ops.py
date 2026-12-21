# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Typed batchUpdate request builders for the Google Sheets MCP.

Each ``build_*`` function returns plain dict(s) shaped like a Sheets API
``Request`` (or a list of them), so callers can concatenate the results and
send a single ``spreadsheets.batchUpdate`` call. Builders never call the
Sheets API themselves; ``sheets_client.py`` composes them with resolved
``GridRange`` values from ``ranges.py``.
"""

from typing import Any

from .ranges import (
    DimensionRange,
    GridRange,
    a1_to_api_grid_range,
    api_grid_range_to_a1,
)


def hex_to_rgb(hex_color: str) -> dict[str, float] | None:
    """Convert a 3- or 6-digit hex color string to a normalized Sheets RGB dict.

    Accepts an optional leading ``#``. Returns None for empty or malformed
    input so callers can omit the corresponding format field rather than
    fail.
    """
    if not hex_color:
        return None
    value = hex_color.lstrip('#')
    if len(value) == 3:
        value = ''.join(ch * 2 for ch in value)
    if len(value) != 6:
        return None
    try:
        red = int(value[0:2], 16) / 255
        green = int(value[2:4], 16) / 255
        blue = int(value[4:6], 16) / 255
    except ValueError:
        return None
    return {'red': red, 'green': green, 'blue': blue}


def rgb_to_hex(color: dict[str, Any]) -> str | dict[str, Any]:
    """Convert a Sheets RGB float dict to ``#RRGGBB``, or leave translucent colors alone.

    Assumes keys may include ``red``/``green``/``blue`` floats in ``[0, 1]`` and
    an optional ``alpha``. Missing RGB channels default to ``0``. When ``alpha``
    is present and strictly less than ``1.0``, return the original dict
    unchanged rather than invent a lossy ``#RRGGBBAA`` — callers that need the
    translucent value keep it verbatim. Each channel byte is
    ``int(round(channel * 255))``, clamped to ``[0, 255]``.
    """
    alpha = color.get('alpha')
    if alpha is not None and float(alpha) < 1.0:
        return color

    def _byte(channel: str) -> int:
        """Convert one 0-1 float channel to a clamped 0-255 int byte."""
        return max(0, min(255, int(round(float(color.get(channel, 0)) * 255))))

    return f'#{_byte("red"):02X}{_byte("green"):02X}{_byte("blue"):02X}'


def _is_rgb_color_dict(value: Any) -> bool:
    """True for a Sheets Color leaf: a non-empty dict whose keys are a subset
    of ``{red, green, blue, alpha}`` with at least one of red/green/blue
    present.

    Keeping the key-subset check (rather than just "has red/green/blue") means
    a CellFormat that merely *contains* a ``backgroundColor: {red: ...}`` child
    still recurses into its other keys instead of being treated as a color
    leaf itself.
    """
    if not isinstance(value, dict) or not value:
        return False
    allowed = {'red', 'green', 'blue', 'alpha'}
    return any(k in value for k in ('red', 'green', 'blue')) and set(value) <= allowed


def rewrite_colors_in_obj(value: Any) -> Any:
    """Recursively rewrite Sheets colors to uppercase hex or ``theme:NAME`` tokens.

    - RGB Color leaves (see ``_is_rgb_color_dict``) become ``rgb_to_hex`` output
      (translucent colors are left as dicts).
    - ``themeColor`` string values become ``theme:<NAME>`` unless already
      prefixed.
    - Existing ``#...`` strings are canonicalized to uppercase hex via a
      round-trip through ``hex_to_rgb`` when parseable, else left as-is.
    - Lists/dicts recurse; unknown leaf shapes are returned unchanged. Never
      raises — this only runs on read paths, where a partial rewrite is far
      better than failing the whole reply.
    """
    if isinstance(value, list):
        return [rewrite_colors_in_obj(item) for item in value]
    if isinstance(value, dict):
        if _is_rgb_color_dict(value):
            return rgb_to_hex(value)
        out: dict[str, Any] = {}
        for key, child in value.items():
            if key == 'themeColor' and isinstance(child, str):
                out[key] = child if child.startswith('theme:') else f'theme:{child}'
            elif isinstance(child, str) and child.startswith('#'):
                rgb = hex_to_rgb(child)
                out[key] = rgb_to_hex(rgb) if rgb is not None else child
            else:
                out[key] = rewrite_colors_in_obj(child)
        return out
    return value


def _is_color_key(key: str) -> bool:
    """True for keys whose string value denotes a color (``color``, ``backgroundColor``, ``rgbColor``, …).

    ``themeColor`` is excluded: its value is a theme enum name, not a color
    literal, and is handled separately by ``normalize_colors_in_obj``.
    """
    return key != 'themeColor' and key.lower().endswith('color')


def normalize_colors_in_obj(value: Any) -> Any:
    """Recursively convert agent-friendly colors into Sheets API color shapes.

    Write-path inverse of ``rewrite_colors_in_obj``, for objects that are
    otherwise forwarded to the API verbatim (conditional format rules). Hex
    strings under color-valued keys become ``{red, green, blue}`` floats and
    ``theme:NAME`` tokens lose their prefix, so a rule read back from
    ``list_conditional_formats`` can be written back unchanged. Returns copies;
    the caller's objects are not mutated.

    Unlike the read path this raises ``invalid_input`` on an unparseable color
    string: the Sheets API would reject it anyway, with a far less actionable
    proto-path message.
    """
    if isinstance(value, list):
        return [normalize_colors_in_obj(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            if key == 'themeColor' and isinstance(child, str):
                out[key] = child.removeprefix('theme:')
            elif isinstance(child, str) and _is_color_key(key):
                out[key] = _normalize_color(child)
            else:
                out[key] = normalize_colors_in_obj(child)
        return out
    return value


def _normalize_color(value: Any) -> Any:
    """Normalize a color value to a Sheets RGB dict.

    Accepts hex strings (``#RRGGBB`` / ``#RGB``) or existing
    ``{red, green, blue}`` float dicts. Raises ``invalid_input`` when a
    string cannot be parsed as hex — agents often guess hex first, and a
    clear local failure beats a Sheets API proto-path rejection.
    """
    if isinstance(value, str):
        rgb = hex_to_rgb(value)
        if rgb is None:
            raise ValueError(f'invalid_input:color must be hex (#RRGGBB) or {{red,green,blue}} floats: {value!r}')
        return rgb
    return value


def _is_theme_token(value: Any) -> bool:
    """True for agent theme color strings (``theme:ACCENT1``)."""
    return isinstance(value, str) and value.startswith('theme:')


def _is_color_style_dict(value: Any) -> bool:
    """True for an already-ColorStyle-shaped dict (``{themeColor: …}`` / ``{rgbColor: …}``)."""
    return isinstance(value, dict) and ('themeColor' in value or 'rgbColor' in value)


def _color_style_from_agent(value: Any) -> dict[str, Any]:
    """Build a Sheets ColorStyle from hex, RGB, ``theme:NAME``, or an existing ColorStyle dict.

    Wrapping happens first and normalization second so ``normalize_colors_in_obj``
    can strip the ``theme:`` prefix (``themeColor`` carries an enum name, not a
    color literal) and convert hex under ``rgbColor`` in one pass.
    """
    if _is_theme_token(value):
        wrapped: dict[str, Any] = {'themeColor': value}
    elif _is_color_style_dict(value):
        wrapped = dict(value)
    elif isinstance(value, str) or _is_rgb_color_dict(value):
        wrapped = {'rgbColor': value}
    else:
        raise ValueError(f'invalid_input:color must be hex, RGB, theme:NAME, or ColorStyle, got {type(value).__name__}')
    return normalize_colors_in_obj(wrapped)


def _assign_color_slot(
    target: dict[str, Any],
    fields: list[str],
    field_prefix: str,
    value: Any,
    *,
    color_key: str,
    style_key: str,
    force_style: bool = False,
) -> None:
    """Write a Color or ColorStyle onto ``target`` and append its leaf field masks.

    Sheets pairs every color field with a ``…ColorStyle`` sibling that alone can
    express theme colors, so a ``theme:NAME`` token (or an already-ColorStyle
    dict, or ``force_style`` for an explicitly named ``*ColorStyle`` key) routes
    to ``style_key``; plain hex / RGB stays on the legacy ``color_key`` so
    existing callers see no change. Masks are leaf-level (down to
    ``…ColorStyle.themeColor``) to match the rest of the format mask policy, and
    are appended only once so repeated assignment of the same slot cannot emit
    duplicates.
    """
    if force_style or _is_theme_token(value) or _is_color_style_dict(value):
        style = _color_style_from_agent(value)
        target[style_key] = style
        leaf_fields = [f'{field_prefix}.{style_key}.{leaf}' for leaf in style]
    else:
        target[color_key] = _normalize_color(value)
        leaf_fields = [f'{field_prefix}.{color_key}']
    for leaf_field in leaf_fields:
        if leaf_field not in fields:
            fields.append(leaf_field)


def _normalize_border(spec: Any) -> Any:
    """Normalize one border side's ``color`` / ``colorStyle`` so hex and themes work there too.

    Border sides are otherwise passed to the API verbatim; without this, hex
    (accepted for every other color field) would be rejected by the Sheets API
    on the one field where a caller has no reason to expect a difference. A
    theme token or ColorStyle dict under ``color`` moves to ``colorStyle``,
    which is the only border field that can carry a theme color.
    """
    if not isinstance(spec, dict):
        return spec
    out = dict(spec)
    if 'colorStyle' in out:
        out['colorStyle'] = _color_style_from_agent(out['colorStyle'])
    if 'color' in out:
        color = out['color']
        if _is_theme_token(color) or _is_color_style_dict(color):
            del out['color']
            out['colorStyle'] = _color_style_from_agent(color)
        else:
            out['color'] = _normalize_color(color)
    return out


_WRAP_STRATEGIES = frozenset({'OVERFLOW_CELL', 'CLIP', 'WRAP'})
_VERTICAL_ALIGNMENTS = frozenset({'TOP', 'MIDDLE', 'BOTTOM'})
_TEXT_DIRECTIONS = frozenset({'LEFT_TO_RIGHT', 'RIGHT_TO_LEFT'})
_HYPERLINK_DISPLAY = frozenset({'LINKED', 'PLAIN_TEXT'})


def _enum_value(value: Any, allowed: frozenset[str], name: str) -> str:
    """Return a Sheets enum string, or raise invalid_input for a bad value."""
    if not isinstance(value, str):
        raise ValueError(f'invalid_input:{name} must be a string, got {type(value).__name__}')
    key = value.upper()
    if key not in allowed:
        raise ValueError(f'invalid_input:{name} {value!r} is not one of {sorted(allowed)}')
    return key


def _resolve_wrap_strategy(format_spec: dict[str, Any]) -> str | None:
    """Resolve wrapStrategy, including the wrap alias. Canonical key wins."""
    if 'wrapStrategy' in format_spec:
        return _enum_value(format_spec['wrapStrategy'], _WRAP_STRATEGIES, 'wrapStrategy')
    if 'wrap' not in format_spec:
        return None
    wrap = format_spec['wrap']
    if isinstance(wrap, bool):
        return 'WRAP' if wrap else 'OVERFLOW_CELL'
    return _enum_value(wrap, _WRAP_STRATEGIES, 'wrap')


def build_format_requests(grid: GridRange, format_spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Build a single repeatCell request from a CellFormat-like spec.

    Accepts canonical Sheets API keys (``numberFormat``, ``borders``,
    ``textFormat``, ``backgroundColor``, ``horizontalAlignment``,
    ``wrapStrategy``, ``verticalAlignment``, ``textRotation``, ``padding``,
    ``textDirection``, ``hyperlinkDisplayType``) as well as convenience
    snake_case / legacy aliases (``bold``, ``italic``,
    ``fontSize``/``font_size``, ``font_color``/``foregroundColor``,
    ``background_color``, ``alignment``, ``wrap``) that fold into the
    canonical ``textFormat`` / ``backgroundColor`` / ``horizontalAlignment`` /
    ``wrapStrategy`` fields. Nested ``textFormat.font_color`` is remapped to
    ``foregroundColor`` so agents that nest the shorthand still produce a
    valid Sheets payload.
    Color values may be hex strings, ``{red, green, blue}`` floats 0–1, or
    ``theme:NAME`` tokens everywhere a color appears, including each border
    side's ``color``; hex is normalized via ``hex_to_rgb``. A theme token (or
    an explicit ``backgroundColorStyle`` / ``foregroundColorStyle`` /
    ``borders.{side}.colorStyle`` key) writes the Sheets ``*ColorStyle``
    sibling instead of the plain color field, since only ColorStyle can carry a
    theme color — so a theme color read back from ``get_format_regions`` can be
    written straight back. Field masks are leaf-level for
    ``textFormat``, ``borders``, ``textRotation``, and ``padding`` so
    sequential partial updates merge instead of replacing the whole
    sub-message.

    An **empty** ``format_spec`` clears all cell formatting on the range
    (set-with-empty, as with ``set_note("")``). A non-empty spec that maps to
    no field is a caller mistake — a guessed key name — and raises
    ``invalid_input`` instead of silently changing nothing.
    """
    if not isinstance(format_spec, dict):
        raise ValueError(f'invalid_input:format must be an object, got {type(format_spec).__name__}')

    cell_format: dict[str, Any] = {}
    fields: list[str] = []

    number_format = format_spec.get('numberFormat')
    if number_format:
        cell_format['numberFormat'] = number_format
        fields.append('userEnteredFormat.numberFormat')

    # Leaf-level field masks so sequential partial updates merge instead of
    # replacing the whole textFormat / borders sub-message (Sheets API patch
    # semantics; matches the old format_cells behavior).
    borders = format_spec.get('borders')
    if borders:
        cell_format['borders'] = {side: _normalize_border(spec) for side, spec in borders.items()}
        for side in borders:
            fields.append(f'userEnteredFormat.borders.{side}')

    text_format: dict[str, Any] = dict(format_spec.get('textFormat') or {})
    # Sheets TextFormat has no font_color field; lift the nested shorthand so it
    # never reaches batchUpdate (canonical foregroundColor wins if both set).
    if 'font_color' in text_format:
        nested_font_color = text_format.pop('font_color')
        text_format.setdefault('foregroundColor', nested_font_color)
    if format_spec.get('bold') is not None:
        text_format['bold'] = format_spec['bold']
    if format_spec.get('italic') is not None:
        text_format['italic'] = format_spec['italic']
    font_size = format_spec.get('fontSize', format_spec.get('font_size'))
    if font_size is not None:
        text_format['fontSize'] = font_size
    font_color = format_spec.get('font_color', format_spec.get('foregroundColor'))
    if font_color is not None:
        text_format['foregroundColor'] = font_color
    # Colors are pulled out before the mask loop so routing decides which of
    # foregroundColor / foregroundColorStyle ends up on the message.
    foreground = text_format.pop('foregroundColor', None)
    foreground_style = text_format.pop('foregroundColorStyle', format_spec.get('foregroundColorStyle'))
    text_fields = [f'userEnteredFormat.textFormat.{key}' for key in text_format]
    if foreground is not None:
        _assign_color_slot(
            text_format,
            text_fields,
            'userEnteredFormat.textFormat',
            foreground,
            color_key='foregroundColor',
            style_key='foregroundColorStyle',
        )
    if foreground_style is not None:
        _assign_color_slot(
            text_format,
            text_fields,
            'userEnteredFormat.textFormat',
            foreground_style,
            color_key='foregroundColor',
            style_key='foregroundColorStyle',
            force_style=True,
        )
    if text_format:
        cell_format['textFormat'] = text_format
        fields.extend(text_fields)

    background_color = format_spec.get('backgroundColor', format_spec.get('background_color'))
    if background_color is not None:
        _assign_color_slot(
            cell_format,
            fields,
            'userEnteredFormat',
            background_color,
            color_key='backgroundColor',
            style_key='backgroundColorStyle',
        )
    # An explicitly named backgroundColorStyle always wins the slot: the caller
    # asked for the ColorStyle field by name.
    if format_spec.get('backgroundColorStyle') is not None:
        _assign_color_slot(
            cell_format,
            fields,
            'userEnteredFormat',
            format_spec['backgroundColorStyle'],
            color_key='backgroundColor',
            style_key='backgroundColorStyle',
            force_style=True,
        )

    alignment = format_spec.get('horizontalAlignment', format_spec.get('alignment'))
    if alignment is not None:
        cell_format['horizontalAlignment'] = alignment
        fields.append('userEnteredFormat.horizontalAlignment')

    wrap_strategy = _resolve_wrap_strategy(format_spec)
    if wrap_strategy is not None:
        cell_format['wrapStrategy'] = wrap_strategy
        fields.append('userEnteredFormat.wrapStrategy')

    if 'verticalAlignment' in format_spec:
        cell_format['verticalAlignment'] = _enum_value(
            format_spec['verticalAlignment'], _VERTICAL_ALIGNMENTS, 'verticalAlignment'
        )
        fields.append('userEnteredFormat.verticalAlignment')
    if 'textDirection' in format_spec:
        cell_format['textDirection'] = _enum_value(format_spec['textDirection'], _TEXT_DIRECTIONS, 'textDirection')
        fields.append('userEnteredFormat.textDirection')
    if 'hyperlinkDisplayType' in format_spec:
        cell_format['hyperlinkDisplayType'] = _enum_value(
            format_spec['hyperlinkDisplayType'], _HYPERLINK_DISPLAY, 'hyperlinkDisplayType'
        )
        fields.append('userEnteredFormat.hyperlinkDisplayType')

    if 'textRotation' in format_spec:
        text_rotation = format_spec['textRotation']
        if not isinstance(text_rotation, dict):
            raise ValueError('invalid_input:textRotation must be an object')
        cell_format['textRotation'] = dict(text_rotation)
        for key in text_rotation:
            fields.append(f'userEnteredFormat.textRotation.{key}')

    if 'padding' in format_spec:
        padding = format_spec['padding']
        if not isinstance(padding, dict):
            raise ValueError('invalid_input:padding must be an object')
        cell_format['padding'] = dict(padding)
        for side in padding:
            fields.append(f'userEnteredFormat.padding.{side}')

    if not fields:
        if not format_spec:
            # Omitting userEnteredFormat from `cell` while naming it in `fields`
            # is how the Sheets API expresses "reset this range's formatting".
            return [{'repeatCell': {'range': grid.to_api(), 'cell': {}, 'fields': 'userEnteredFormat'}}]
        raise ValueError(
            f'invalid_input:format has no usable keys ({", ".join(sorted(format_spec))}); '
            'pass an empty format ({}) to clear formatting'
        )

    return [
        {
            'repeatCell': {
                'range': grid.to_api(),
                'cell': {'userEnteredFormat': cell_format},
                'fields': ','.join(fields),
            }
        }
    ]


_CONDITION_KEYS = frozenset({'type', 'values'})

_RULE_SHAPE_HINT = (
    'invalid_input:rule must be a DataValidationRule like '
    '{"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Pass"}]}, "strict": true} '
    '(flat {"type", "values"} is also accepted)'
)


def normalize_data_validation_rule(rule: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a Sheets DataValidationRule for setDataValidation.

    Accepts the canonical ``{condition, strict, …}`` shape, or a flat
    BooleanCondition ``{type, values, …}`` that agents often invent.
    ``None`` / ``{}`` mean clear. Raises ``invalid_input`` for ambiguous
    or incomplete non-empty dicts.
    """
    if rule is None or rule == {}:
        return None
    has_condition = 'condition' in rule
    has_type = 'type' in rule
    if has_condition and has_type:
        raise ValueError(_RULE_SHAPE_HINT)
    if has_condition:
        out = dict(rule)
    elif has_type:
        condition = {k: rule[k] for k in _CONDITION_KEYS if k in rule}
        out = {k: v for k, v in rule.items() if k not in _CONDITION_KEYS}
        out['condition'] = condition
    else:
        raise ValueError(_RULE_SHAPE_HINT)
    condition = out.get('condition')
    if not isinstance(condition, dict):
        raise ValueError(_RULE_SHAPE_HINT)
    values = condition.get('values')
    if values is not None:
        if not isinstance(values, list):
            raise ValueError(_RULE_SHAPE_HINT)
        coerced: list[Any] = []
        for entry in values:
            if isinstance(entry, str):
                coerced.append({'userEnteredValue': entry})
            elif isinstance(entry, dict):
                coerced.append(entry)
            else:
                raise ValueError(_RULE_SHAPE_HINT)
        condition = dict(condition)
        condition['values'] = coerced
        out = dict(out)
        out['condition'] = condition
    return out


def build_data_validation_request(grid: GridRange, rule: dict[str, Any] | None) -> dict[str, Any]:
    """Build a setDataValidation request; None/{} rule clears validation on the range.

    Normalizes flat BooleanCondition-style rules before attaching ``rule``.
    """
    body: dict[str, Any] = {'range': grid.to_api()}
    normalized = normalize_data_validation_rule(rule)
    if normalized is not None:
        body['rule'] = normalized
    return {'setDataValidation': body}


_RANGE_OBJECT_KEYS = frozenset({'ranges', 'range', 'unprotectedRanges'})


def _normalize_one_cf_range(value: Any, sheet_id: int) -> dict[str, int]:
    """Normalize one CF ranges[] entry to an API GridRange dict."""
    if isinstance(value, str):
        return a1_to_api_grid_range(value, sheet_id)
    if isinstance(value, dict):
        out = dict(value)
        out['sheetId'] = sheet_id
        return out
    raise ValueError(f'invalid_input:ranges entry must be A1 string or GridRange dict, got {value!r}')


def normalize_conditional_format_rule(rule: dict[str, Any], sheet_id: int) -> dict[str, Any]:
    """Copy a CF rule with agent-friendly colors and ranges normalized for the API."""
    colored = normalize_colors_in_obj(rule)
    if not isinstance(colored, dict):
        return colored
    out = dict(colored)
    if 'ranges' in out:
        raw = out['ranges']
        if not isinstance(raw, list):
            raise ValueError('invalid_input:ranges must be a list of A1 strings or GridRange dicts')
        out['ranges'] = [_normalize_one_cf_range(item, sheet_id) for item in raw]
    return out


def rewrite_grid_ranges_in_obj(value: Any) -> Any:
    """Replace nested Sheets GridRange dicts under known keys with A1 strings.

    Walks ``ranges`` (list), ``range`` (single), and ``unprotectedRanges`` (list).
    Already-string values are left alone. Other keys recurse.
    """
    if isinstance(value, list):
        return [rewrite_grid_ranges_in_obj(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            if key in _RANGE_OBJECT_KEYS:
                if key == 'range':
                    out[key] = (
                        api_grid_range_to_a1(child) if isinstance(child, dict) else rewrite_grid_ranges_in_obj(child)
                    )
                elif isinstance(child, list):
                    out[key] = [
                        api_grid_range_to_a1(item) if isinstance(item, dict) else rewrite_grid_ranges_in_obj(item)
                        for item in child
                    ]
                else:
                    out[key] = rewrite_grid_ranges_in_obj(child)
            else:
                out[key] = rewrite_grid_ranges_in_obj(child)
        return out
    return value


def build_conditional_format_replace_requests(
    sheet_id: int, rules: list[dict[str, Any]], existing_rule_count: int
) -> list[dict[str, Any]]:
    """Replace all conditional format rules on a sheet.

    Sheets indexes conditional format rules per-sheet and re-numbers them
    after each delete, so existing rules must be removed highest-index
    first. New rules are then appended in order. An empty ``rules`` list
    only clears existing rules (set-with-empty convention).

    Rules are otherwise passed through as Sheets ``ConditionalFormatRule``
    dicts, except that colors and ranges run through
    ``normalize_conditional_format_rule`` so hex, ``theme:NAME``, and A1
    range strings — what the read path emits, and what agents write — are
    accepted here too.
    """
    requests: list[dict[str, Any]] = [
        {'deleteConditionalFormatRule': {'sheetId': sheet_id, 'index': index}}
        for index in range(existing_rule_count - 1, -1, -1)
    ]
    for index, rule in enumerate(rules):
        requests.append(
            {'addConditionalFormatRule': {'rule': normalize_conditional_format_rule(rule, sheet_id), 'index': index}}
        )
    return requests


def build_protect_sheet_requests(
    sheet_id: int,
    protected: bool,
    editable_ranges: list[GridRange],
    existing_protection_ids: list[int],
) -> list[dict[str, Any]]:
    """Build requests to set or clear whole-sheet protection.

    When ``protected`` is False, only deletes ``existing_protection_ids``
    (set-with-empty convention: ``protected=False`` clears). When True,
    first clears any existing protections on the sheet (so re-applying is
    idempotent) then adds a whole-sheet protection with ``editable_ranges``
    listed as ``unprotectedRanges`` so those areas stay editable.
    """
    requests: list[dict[str, Any]] = [
        {'deleteProtectedRange': {'protectedRangeId': protection_id}} for protection_id in existing_protection_ids
    ]
    if not protected:
        return requests

    protected_range: dict[str, Any] = {'range': {'sheetId': sheet_id}}
    if editable_ranges:
        protected_range['unprotectedRanges'] = [rng.to_api() for rng in editable_ranges]
    requests.append({'addProtectedRange': {'protectedRange': protected_range}})
    return requests


def build_freeze_request(sheet_id: int, frozen_row_count: int, frozen_column_count: int) -> dict[str, Any]:
    """Build an updateSheetProperties request setting frozen row/column counts."""
    return {
        'updateSheetProperties': {
            'properties': {
                'sheetId': sheet_id,
                'gridProperties': {
                    'frozenRowCount': frozen_row_count,
                    'frozenColumnCount': frozen_column_count,
                },
            },
            'fields': 'gridProperties.frozenRowCount,gridProperties.frozenColumnCount',
        }
    }


def build_move_sheet_request(sheet_id: int, index: int) -> dict[str, Any]:
    """Build an updateSheetProperties request moving a sheet to a new tab index."""
    return {
        'updateSheetProperties': {
            'properties': {'sheetId': sheet_id, 'index': index},
            'fields': 'index',
        }
    }


def build_hide_sheet_request(sheet_id: int, hidden: bool) -> dict[str, Any]:
    """Build an updateSheetProperties request toggling sheet tab visibility."""
    return {
        'updateSheetProperties': {
            'properties': {'sheetId': sheet_id, 'hidden': hidden},
            'fields': 'hidden',
        }
    }


def build_row_height_request(sheet_id: int, start_row: int, end_row: int, height_px: int) -> dict[str, Any]:
    """Build an updateDimensionProperties request setting row pixel height."""
    return {
        'updateDimensionProperties': {
            'range': {
                'sheetId': sheet_id,
                'dimension': 'ROWS',
                'startIndex': start_row,
                'endIndex': end_row,
            },
            'properties': {'pixelSize': height_px},
            'fields': 'pixelSize',
        }
    }


def build_auto_resize_request(sheet_id: int, dimension: str, start_index: int, end_index: int) -> dict[str, Any]:
    """Build an autoResizeDimensions request for ``ROWS`` or ``COLUMNS``."""
    return {
        'autoResizeDimensions': {
            'dimensions': {
                'sheetId': sheet_id,
                'dimension': dimension,
                'startIndex': start_index,
                'endIndex': end_index,
            }
        }
    }


def build_named_range_requests(
    action: str,
    *,
    name: str | None = None,
    grid: GridRange | None = None,
    named_range_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build add/update/delete requests for a named range.

    ``action`` is one of ``add`` (requires ``name`` and ``grid``), ``update``
    (requires ``named_range_id``, ``name``, and ``grid``), or ``delete``
    (requires ``named_range_id``). Raises ValueError with an
    ``unknown_named_range_action`` message for any other action.
    """
    if action == 'add':
        if name is None or grid is None:
            raise ValueError('named_range_add_requires_name_and_grid')
        return [{'addNamedRange': {'namedRange': {'name': name, 'range': grid.to_api()}}}]
    if action == 'update':
        if named_range_id is None or name is None or grid is None:
            raise ValueError('named_range_update_requires_id_name_and_grid')
        return [
            {
                'updateNamedRange': {
                    'namedRange': {
                        'namedRangeId': named_range_id,
                        'name': name,
                        'range': grid.to_api(),
                    },
                    'fields': 'name,range',
                }
            }
        ]
    if action == 'delete':
        if named_range_id is None:
            raise ValueError('named_range_delete_requires_id')
        return [{'deleteNamedRange': {'namedRangeId': named_range_id}}]
    raise ValueError(f'unknown_named_range_action:{action}')


def build_note_request(grid: GridRange, note: str) -> dict[str, Any]:
    """Build a repeatCell request that sets (or, with an empty string, clears) a cell note."""
    return {
        'repeatCell': {
            'range': grid.to_api(),
            'cell': {'note': note},
            'fields': 'note',
        }
    }


def build_basic_filter_request(sheet_id: int, grid: GridRange | None) -> dict[str, Any]:
    """Build a setBasicFilter request, or clearBasicFilter when ``grid`` is None."""
    if grid is None:
        return {'clearBasicFilter': {'sheetId': sheet_id}}
    return {'setBasicFilter': {'filter': {'range': grid.to_api()}}}


def build_copy_paste_request(
    source: GridRange, destination: GridRange, paste_type: str = 'PASTE_FORMAT'
) -> dict[str, Any]:
    """Build a copyPaste request; defaults to copying format only."""
    return {
        'copyPaste': {
            'source': source.to_api(),
            'destination': destination.to_api(),
            'pasteType': paste_type,
        }
    }


def build_move_dimension_request(source: DimensionRange, destination_index: int) -> dict[str, Any]:
    """Build a moveDimension request for whole rows or columns."""
    return {
        'moveDimension': {
            'source': source.to_api(),
            'destinationIndex': destination_index,
        }
    }


def build_cut_paste_request(source: GridRange, *, row_index: int, column_index: int) -> dict[str, Any]:
    """Build a full-cut cutPaste request to a top-left grid coordinate."""
    return {
        'cutPaste': {
            'source': source.to_api(),
            'destination': {
                'sheetId': source.sheet_id,
                'rowIndex': row_index,
                'columnIndex': column_index,
            },
            'pasteType': 'PASTE_NORMAL',
        }
    }


def build_add_dimension_group_request(dim_range: DimensionRange) -> dict[str, Any]:
    """Build an addDimensionGroup request for the given DimensionRange."""
    return {'addDimensionGroup': {'range': dim_range.to_api()}}


def build_delete_dimension_group_request(dim_range: DimensionRange) -> dict[str, Any]:
    """Build a deleteDimensionGroup request for the given DimensionRange."""
    return {'deleteDimensionGroup': {'range': dim_range.to_api()}}


def build_update_dimension_group_request(dim_range: DimensionRange, depth: int, collapsed: bool) -> dict[str, Any]:
    """Build an updateDimensionGroup request setting collapsed on one group."""
    return {
        'updateDimensionGroup': {
            'dimensionGroup': {
                'range': dim_range.to_api(),
                'depth': depth,
                'collapsed': collapsed,
            },
            'fields': 'collapsed',
        }
    }


def build_clear_dimension_group_requests(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build deleteDimensionGroup requests deepest-first for nested unwind.

    Each ``groups`` item is a Sheets DimensionGroup-like dict with ``range`` and
    ``depth``. Assumes callers already filtered to the desired sheet/dimension.
    """
    ordered = sorted(groups, key=lambda g: int(g.get('depth', 0)), reverse=True)
    return [{'deleteDimensionGroup': {'range': g['range']}} for g in ordered]
