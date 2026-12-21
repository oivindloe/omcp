# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Typed batchUpdate request builders for the Google Slides MCP.

Each ``build_*`` function returns plain dict(s) shaped like a Slides API
``Request`` (or a list of them), so callers can concatenate the results and
send a single ``presentations.batchUpdate`` call. Builders never call the
Slides API themselves; ``slides_client.py`` composes them with resolved ids.
"""

import json
from collections.abc import Collection
from typing import Any

from .table_a1 import TableSpan, clip_span, offset_values, parse_table_a1


def build_create_slide(
    *,
    layout_id: str = '',
    predefined_layout: str = '',
    insertion_index: int | None = None,
    object_id_hint: str = '',
) -> dict[str, Any]:
    """Build a createSlide batchUpdate request (layout_id preferred)."""
    if layout_id:
        ref: dict[str, str] = {'layoutId': layout_id}
    elif predefined_layout:
        ref = {'predefinedLayout': predefined_layout}
    else:
        raise ValueError('invalid_input:layout_id or predefined_layout is required')
    body: dict[str, Any] = {'slideLayoutReference': ref}
    if insertion_index is not None:
        body['insertionIndex'] = insertion_index
    if object_id_hint:
        body['objectId'] = object_id_hint
    return {'createSlide': body}


def build_duplicate_slide(*, slide_id: str) -> dict[str, Any]:
    """Build a duplicateObject request for an in-deck slide clone."""
    return {'duplicateObject': {'objectId': slide_id}}


def build_delete_slide(*, slide_id: str) -> dict[str, Any]:
    """Build a deleteObject request that removes a slide page."""
    return {'deleteObject': {'objectId': slide_id}}


def build_move_slide(*, slide_id: str, insertion_index: int) -> dict[str, Any]:
    """Build updateSlidesPosition for a single slide id."""
    return {
        'updateSlidesPosition': {
            'slideObjectIds': [slide_id],
            'insertionIndex': insertion_index,
        }
    }


def build_reorder_slides(*, slide_ids: list[str], insertion_index: int) -> dict[str, Any]:
    """Build updateSlidesPosition for an ordered list of slide ids."""
    return {
        'updateSlidesPosition': {
            'slideObjectIds': list(slide_ids),
            'insertionIndex': insertion_index,
        }
    }


def build_set_placeholder_text(
    *,
    object_id: str,
    text: str,
    clear_existing: bool = True,
) -> list[dict[str, Any]]:
    """Build insertText and optional deleteText for a placeholder shape.

    Empty ``text`` clears via deleteText when ``clear_existing`` is true; if the
    shape is already empty, callers should pass ``clear_existing=False`` and
    expect an empty request list (no-op). Non-empty text inserts at index 0;
    deleteText runs first only when ``clear_existing`` is true so empty layout
    placeholders (common after createSlide) do not 400 on deleteText.
    """
    requests: list[dict[str, Any]] = []
    if clear_existing:
        requests.append(
            {
                'deleteText': {
                    'objectId': object_id,
                    'textRange': {'type': 'ALL'},
                }
            }
        )
    if not text:
        return requests
    requests.append(
        {
            'insertText': {
                'objectId': object_id,
                'text': text,
                'insertionIndex': 0,
            }
        }
    )
    return requests


def _hex_to_rgb(hex_color: str) -> dict[str, float] | None:
    """Convert a 3- or 6-digit hex color string to RGB floats in [0, 1]."""
    if not hex_color:
        return None
    value = hex_color.lstrip('#')
    if len(value) == 3:
        value = ''.join(ch * 2 for ch in value)
    if len(value) != 6:
        return None
    try:
        return {
            'red': int(value[0:2], 16) / 255,
            'green': int(value[2:4], 16) / 255,
            'blue': int(value[4:6], 16) / 255,
        }
    except ValueError:
        return None


# TextStyle fields that take OptionalColor ({opaqueColor: …}).
_OPTIONAL_COLOR_KEYS = frozenset({'foregroundcolor', 'backgroundcolor'})


def _rgb_floats_from_raw(raw: str | dict[str, Any]) -> dict[str, float]:
    """Parse hex or {red,green,blue} into float RGB channels in [0, 1]."""
    if isinstance(raw, dict):
        return {
            'red': float(raw.get('red', 0)),
            'green': float(raw.get('green', 0)),
            'blue': float(raw.get('blue', 0)),
        }
    rgb = _hex_to_rgb(raw)
    if rgb is None:
        raise ValueError(f'invalid_input:color must be hex (#RRGGBB) or {{red,green,blue}} floats: {raw!r}')
    return rgb


def normalize_opaque_color(raw: str | dict[str, Any]) -> dict[str, Any]:
    """Return Slides OpaqueColor ({rgbColor} / theme) for solidFill and similar.

    Passes through already-correct ``{rgbColor:…}`` / ``{themeColor:…}`` and
    unwraps mistaken ``{opaqueColor:…}`` wrappers so fills stay OpaqueColor.
    """
    if isinstance(raw, dict):
        if 'opaqueColor' in raw and isinstance(raw['opaqueColor'], dict):
            inner = raw['opaqueColor']
            if 'rgbColor' in inner or 'themeColor' in inner:
                return dict(inner)
            return {'rgbColor': _rgb_floats_from_raw(inner)}
        if 'themeColor' in raw:
            return {'themeColor': raw['themeColor']}
        if 'rgbColor' in raw and isinstance(raw['rgbColor'], dict):
            return {'rgbColor': dict(raw['rgbColor'])}
        return {'rgbColor': _rgb_floats_from_raw(raw)}
    if isinstance(raw, str):
        return {'rgbColor': _rgb_floats_from_raw(raw)}
    raise ValueError(f'invalid_input:color must be hex (#RRGGBB) or {{red,green,blue}} floats: {raw!r}')


def normalize_color(raw: str | dict[str, Any]) -> dict[str, Any]:
    """Return Slides OptionalColor ({opaqueColor: {rgbColor: …}}) for text colors.

    Already-wrapped ``opaqueColor`` / ``rgbColor`` dicts are accepted and
    normalized to the canonical OptionalColor shape.
    """
    if isinstance(raw, dict):
        if 'opaqueColor' in raw:
            return raw
        if 'rgbColor' in raw and isinstance(raw['rgbColor'], dict):
            return {'opaqueColor': {'rgbColor': dict(raw['rgbColor'])}}
        if 'themeColor' in raw:
            return {'opaqueColor': {'themeColor': raw['themeColor']}}
        return {
            'opaqueColor': {
                'rgbColor': _rgb_floats_from_raw(raw),
            }
        }
    if isinstance(raw, str):
        return {'opaqueColor': {'rgbColor': _rgb_floats_from_raw(raw)}}
    raise ValueError(f'invalid_input:color must be hex (#RRGGBB) or {{red,green,blue}} floats: {raw!r}')


def _color_mode_for_key(key: str, ancestors: tuple[str, ...]) -> str:
    """Choose OptionalColor vs OpaqueColor from the current key and ancestor path."""
    key_l = key.lower()
    if key_l in _OPTIONAL_COLOR_KEYS:
        return 'optional'
    if key_l == 'color' and 'solidFill' in ancestors:
        return 'opaque'
    if key_l == 'color' and any(a in ('shadow', 'shadowProperties', 'stops') for a in ancestors):
        return 'opaque'
    if key_l.endswith('color'):
        # Outline/line fill colors under solidFill already handled; bare *Color
        # keys that are not text OptionalColor fields default to OpaqueColor.
        return 'opaque'
    return 'none'


def _normalize_color_leaf(raw: Any, mode: str) -> Any:
    """Normalize one color leaf with the chosen Optional vs Opaque mode."""
    if mode == 'optional':
        return normalize_color(raw)
    if mode == 'opaque':
        return normalize_opaque_color(raw)
    return raw


def _normalize_colors_in_obj(value: Any, ancestors: tuple[str, ...] = ()) -> Any:
    """Recursively convert color leaves using path-aware Optional/Opaque rules."""
    if isinstance(value, list):
        return [_normalize_colors_in_obj(item, ancestors) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            mode = _color_mode_for_key(key, ancestors)
            if mode != 'none' and (
                isinstance(child, str)
                or (
                    isinstance(child, dict)
                    and ('red' in child or 'rgbColor' in child or 'opaqueColor' in child or 'themeColor' in child)
                )
            ):
                out[key] = _normalize_color_leaf(child, mode)
            else:
                out[key] = _normalize_colors_in_obj(child, ancestors + (key,))
        return out
    return value


def normalize_colors_in_obj(value: Any) -> Any:
    """Public path-aware color walk for shape/text/line property dicts."""
    return _normalize_colors_in_obj(value)


def _emu_dimension(magnitude: float | int) -> dict[str, Any]:
    """Build a Slides Dimension with unit EMU."""
    return {'magnitude': magnitude, 'unit': 'EMU'}


def build_element_properties(
    *,
    page_id: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    scale_x: float = 1,
    scale_y: float = 1,
) -> dict[str, Any]:
    """Build PageElementProperties with size/transform in EMU."""
    return {
        'pageObjectId': page_id,
        'size': {
            'width': _emu_dimension(width_emu),
            'height': _emu_dimension(height_emu),
        },
        'transform': {
            'scaleX': scale_x,
            'scaleY': scale_y,
            'translateX': translate_x_emu,
            'translateY': translate_y_emu,
            'unit': 'EMU',
        },
    }


def build_create_shape(
    *,
    page_id: str,
    shape_type: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str = '',
    scale_x: float = 1,
    scale_y: float = 1,
) -> dict[str, Any]:
    """Build a createShape request positioned in EMU."""
    body: dict[str, Any] = {
        'shapeType': shape_type,
        'elementProperties': build_element_properties(
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            scale_x=scale_x,
            scale_y=scale_y,
        ),
    }
    if object_id:
        body['objectId'] = object_id
    return {'createShape': body}


def build_create_shape_requests(
    *,
    page_id: str,
    shape_type: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str = '',
    text: str = '',
    scale_x: float = 1,
    scale_y: float = 1,
) -> list[dict[str, Any]]:
    """Build createShape followed by optional in-batch initial text.

    Initial text requires a stable client-supplied object id so insertText can
    reference the shape created by the preceding request.
    """
    if text and not object_id:
        raise ValueError('invalid_input:create_shape with text requires object_id')
    requests = [
        build_create_shape(
            page_id=page_id,
            shape_type=shape_type,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=object_id,
            scale_x=scale_x,
            scale_y=scale_y,
        )
    ]
    if text:
        requests.append(build_insert_text(object_id=object_id, text=text))
    return requests


def build_create_text_box(
    *,
    page_id: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str = '',
    scale_x: float = 1,
    scale_y: float = 1,
) -> dict[str, Any]:
    """Build a createShape TEXT_BOX request positioned in EMU."""
    return build_create_shape(
        page_id=page_id,
        shape_type='TEXT_BOX',
        width_emu=width_emu,
        height_emu=height_emu,
        translate_x_emu=translate_x_emu,
        translate_y_emu=translate_y_emu,
        object_id=object_id,
        scale_x=scale_x,
        scale_y=scale_y,
    )


def build_create_table(
    *,
    page_id: str,
    rows: int,
    columns: int,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str = '',
) -> dict[str, Any]:
    """Build a createTable request positioned and sized in EMU."""
    if rows < 1 or columns < 1:
        raise ValueError('invalid_input:table rows and columns must be positive')
    body: dict[str, Any] = {
        'rows': rows,
        'columns': columns,
        'elementProperties': build_element_properties(
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
        ),
    }
    if object_id:
        body['objectId'] = object_id
    return {'createTable': body}


def build_circuit_table_default_requests(
    *,
    object_id: str,
    rows: int,
    columns: int,
    text_cells: Collection[tuple[int, int]],
    number_columns: str = '',
    outer_border: bool = False,
) -> list[dict[str, Any]]:
    """Build Circuit Inter/header/border requests for a newly created table.

    ``text_cells`` lists the (row, column) cells that hold text by the time
    these requests run. Slides rejects updateTextStyle / updateParagraphStyle on
    a cell with no text run ("the object has no text"), so only those cells get
    text and paragraph styling; border requests apply to the whole table.
    """
    styled = set(text_cells)
    requests: list[dict[str, Any]] = []
    for row_index in range(rows):
        for column_index in range(columns):
            if (row_index, column_index) not in styled:
                continue
            location = {'rowIndex': row_index, 'columnIndex': column_index}
            requests.append(
                build_update_text_style(
                    object_id=object_id,
                    style={'fontFamily': 'Inter', 'fontSize': {'magnitude': 11, 'unit': 'PT'}},
                    fields='fontFamily,fontSize',
                    cell_location=location,
                )
            )
    header = clip_span(parse_table_a1('1:1'), rows, columns)
    header_border = {'tableBorderFill': {'solidFill': {'color': '#223C2D'}}}
    if (
        header.start_row is not None
        and header.end_row is not None
        and header.start_col is not None
        and header.end_col is not None
    ):
        for row_index in range(header.start_row, header.end_row):
            for column_index in range(header.start_col, header.end_col):
                if (row_index, column_index) not in styled:
                    continue
                requests.append(
                    build_update_text_style(
                        object_id=object_id,
                        style={'bold': True},
                        fields='bold',
                        cell_location={'rowIndex': row_index, 'columnIndex': column_index},
                    )
                )
        requests.append(
            build_update_table_border_properties(
                object_id=object_id,
                table_range={
                    'location': {'rowIndex': header.start_row, 'columnIndex': header.start_col},
                    'rowSpan': header.end_row - header.start_row,
                    'columnSpan': header.end_col - header.start_col,
                },
                border_position='BOTTOM',
                table_border_properties=header_border,
                fields='tableBorderFill.solidFill.color',
            )
        )
    if outer_border:
        requests.append(
            build_update_table_border_properties(
                object_id=object_id,
                table_range={
                    'location': {'rowIndex': 0, 'columnIndex': 0},
                    'rowSpan': rows,
                    'columnSpan': columns,
                },
                border_position='ALL',
                table_border_properties=header_border,
                fields='tableBorderFill.solidFill.color',
            )
        )
    if number_columns:
        numeric = clip_span(parse_table_a1(number_columns), rows, columns)
        if (
            numeric.start_row is not None
            and numeric.end_row is not None
            and numeric.start_col is not None
            and numeric.end_col is not None
        ):
            for row_index in range(numeric.start_row, numeric.end_row):
                for column_index in range(numeric.start_col, numeric.end_col):
                    if (row_index, column_index) not in styled:
                        continue
                    requests.append(
                        build_update_paragraph_style(
                            object_id=object_id,
                            style={'alignment': 'END'},
                            fields='alignment',
                            cell_location={'rowIndex': row_index, 'columnIndex': column_index},
                        )
                    )
    return requests


def build_create_table_requests(
    *,
    page_id: str,
    rows: int,
    columns: int,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str,
    number_columns: str = '',
    outer_border: bool = False,
    values: Any = None,
) -> list[dict[str, Any]]:
    """Build createTable, optional cell text, and Circuit defaults for one batch.

    Order is load-bearing: ``createTable`` leaves every cell without a text run,
    and Slides fails the whole batchUpdate if a later request styles a textless
    cell. Values are therefore inserted right after the create, and styling is
    limited to the cells those inserts filled.

    Assumes ``object_id`` is a non-empty client-supplied id (or generated by the
    caller) so the follow-up requests can reference the table being created.
    """
    requests: list[dict[str, Any]] = [
        build_create_table(
            page_id=page_id,
            rows=rows,
            columns=columns,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=object_id,
        )
    ]
    text_cells: set[tuple[int, int]] = set()
    if _has_table_values(values):
        # A new table has no text to clear, so these are plain inserts (no deleteText).
        for row_index, column_index, value in offset_values(
            parse_table_a1('A1'),
            coerce_table_values(values),
            rows=rows,
            cols=columns,
        ):
            text = '' if value is None else str(value)
            if not text:
                continue
            requests.append(
                build_insert_text(
                    object_id=object_id,
                    text=text,
                    cell_location={'rowIndex': row_index, 'columnIndex': column_index},
                )
            )
            text_cells.add((row_index, column_index))
    requests.extend(
        build_circuit_table_default_requests(
            object_id=object_id,
            rows=rows,
            columns=columns,
            text_cells=text_cells,
            number_columns=number_columns,
            outer_border=outer_border,
        )
    )
    return requests


def _has_table_values(values: Any) -> bool:
    """Report whether a ``values`` argument carries anything worth parsing."""
    if values is None:
        return False
    if isinstance(values, str):
        return bool(values.strip())
    return bool(values)


def live_cell_text(table_element: dict[str, Any], row_index: int, column_index: int) -> str:
    """Return the concatenated text runs of one cell of a live table element.

    An empty result means the cell has no text run, which is exactly the state
    Slides refuses to style ("the object has no text"). Cells outside the
    element (stale dimensions) read as empty.
    """
    rows = (table_element.get('table') or {}).get('tableRows') or []
    if row_index >= len(rows):
        return ''
    cells = rows[row_index].get('tableCells') or []
    if column_index >= len(cells):
        return ''
    text = ''
    for item in (cells[column_index].get('text') or {}).get('textElements') or []:
        content = (item.get('textRun') or {}).get('content') if isinstance(item, dict) else None
        if isinstance(content, str):
            text += content
    return text


def coerce_table_values(values: Any, label: str = 'values') -> list[list[Any]]:
    """Accept a native 2D list or a JSON-encoded 2D list of table values.

    Table values reach the server either as native lists or, for agents that
    serialize nested arguments (for example ops inside ``batch_update``), as a
    JSON string; both must behave the same.
    """
    parsed = values
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError as exc:
            raise ValueError(f'invalid_input:{label} is not valid JSON: {exc}') from exc
    if not isinstance(parsed, list) or any(not isinstance(row, list) for row in parsed):
        raise ValueError(f'invalid_input:{label} must be a 2D list')
    return parsed


def build_insert_table_rows(
    *,
    object_id: str,
    cell_location: dict[str, int],
    insert_below: bool,
    number: int,
) -> dict[str, Any]:
    """Build insertTableRows at a table cell location."""
    if number < 1:
        raise ValueError('invalid_input:row insert count must be positive')
    return {
        'insertTableRows': {
            'tableObjectId': object_id,
            'cellLocation': dict(cell_location),
            'insertBelow': insert_below,
            'number': number,
        }
    }


def build_insert_table_columns(
    *,
    object_id: str,
    cell_location: dict[str, int],
    insert_right: bool,
    number: int,
) -> dict[str, Any]:
    """Build insertTableColumns at a table cell location."""
    if number < 1:
        raise ValueError('invalid_input:column insert count must be positive')
    return {
        'insertTableColumns': {
            'tableObjectId': object_id,
            'cellLocation': dict(cell_location),
            'insertRight': insert_right,
            'number': number,
        }
    }


def build_delete_table_row(*, object_id: str, cell_location: dict[str, int]) -> dict[str, Any]:
    """Build deleteTableRow for the row containing a table cell."""
    return {
        'deleteTableRow': {
            'tableObjectId': object_id,
            'cellLocation': dict(cell_location),
        }
    }


def build_delete_table_column(*, object_id: str, cell_location: dict[str, int]) -> dict[str, Any]:
    """Build deleteTableColumn for the column containing a table cell."""
    return {
        'deleteTableColumn': {
            'tableObjectId': object_id,
            'cellLocation': dict(cell_location),
        }
    }


def build_merge_table_cells(*, object_id: str, table_range: dict[str, Any]) -> dict[str, Any]:
    """Build mergeTableCells for a closed table range."""
    return {
        'mergeTableCells': {
            'objectId': object_id,
            'tableRange': dict(table_range),
        }
    }


def build_unmerge_table_cells(*, object_id: str, table_range: dict[str, Any]) -> dict[str, Any]:
    """Build unmergeTableCells for a closed table range."""
    return {
        'unmergeTableCells': {
            'objectId': object_id,
            'tableRange': dict(table_range),
        }
    }


def build_update_table_row_properties(
    *,
    object_id: str,
    row_indices: list[int],
    height_emu: float | int,
) -> dict[str, Any]:
    """Build updateTableRowProperties with minimum row height in EMU."""
    return {
        'updateTableRowProperties': {
            'objectId': object_id,
            'rowIndices': list(row_indices),
            'tableRowProperties': {'minRowHeight': _emu_dimension(height_emu)},
            'fields': 'minRowHeight',
        }
    }


def build_update_table_column_properties(
    *,
    object_id: str,
    column_indices: list[int],
    width_emu: float | int,
) -> dict[str, Any]:
    """Build updateTableColumnProperties with column width in EMU."""
    return {
        'updateTableColumnProperties': {
            'objectId': object_id,
            'columnIndices': list(column_indices),
            'tableColumnProperties': {'columnWidth': _emu_dimension(width_emu)},
            'fields': 'columnWidth',
        }
    }


def _closed_table_range(span: TableSpan) -> dict[str, Any]:
    """Convert a fully bounded A1 span to a Slides TableRange."""
    if span.start_row is None or span.end_row is None or span.start_col is None or span.end_col is None:
        raise ValueError('invalid_input:table range must include rows and columns')
    return {
        'location': {'rowIndex': span.start_row, 'columnIndex': span.start_col},
        'rowSpan': span.end_row - span.start_row,
        'columnSpan': span.end_col - span.start_col,
    }


def _row_indices(a1: str) -> list[int]:
    """Parse a row-only A1 range into ascending zero-based indices."""
    span = parse_table_a1(a1)
    if span.start_row is None or span.end_row is None or span.start_col is not None or span.end_col is not None:
        raise ValueError(f'invalid_input:expected row range, got {a1!r}')
    return list(range(span.start_row, span.end_row))


def _column_indices(a1: str) -> list[int]:
    """Parse a column-only A1 range into ascending zero-based indices."""
    span = parse_table_a1(a1)
    if span.start_col is None or span.end_col is None or span.start_row is not None or span.end_row is not None:
        raise ValueError(f'invalid_input:expected column range, got {a1!r}')
    return list(range(span.start_col, span.end_col))


def _build_write_table_requests(
    *,
    object_id: str,
    a1: str,
    values: Any,
    table_rows: int | None = None,
    table_columns: int | None = None,
    table_element: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Expand a table write; clip to the live table when dimensions are provided."""
    values = coerce_table_values(values)
    span = parse_table_a1(a1)
    if table_rows is not None and table_columns is not None:
        span = clip_span(span, table_rows, table_columns)
        cells = offset_values(span, values, rows=table_rows, cols=table_columns)
    else:
        if span.start_row is None or span.start_col is None:
            raise ValueError('invalid_input:write_table range must start at a cell')
        cells = []
        single_cell = span.end_row == span.start_row + 1 and span.end_col == span.start_col + 1
        for row_offset, row in enumerate(values):
            row_index = span.start_row + row_offset
            if not single_cell and span.end_row is not None and row_index >= span.end_row:
                raise ValueError('invalid_input:values_out_of_bounds')
            for col_offset, value in enumerate(row):
                column_index = span.start_col + col_offset
                if not single_cell and span.end_col is not None and column_index >= span.end_col:
                    raise ValueError('invalid_input:values_out_of_bounds')
                cells.append((row_index, column_index, value))
    requests: list[dict[str, Any]] = []
    for row_index, column_index, value in cells:
        location = {'rowIndex': row_index, 'columnIndex': column_index}
        cell_text = '' if table_element is None else live_cell_text(table_element, row_index, column_index)
        if cell_text.strip():
            requests.append(build_delete_text(object_id=object_id, cell_location=location))
        text = '' if value is None else str(value)
        if text:
            requests.append(
                build_insert_text(
                    object_id=object_id,
                    text=text,
                    cell_location=location,
                )
            )
    return requests


def _span_cells_with_text(
    span: TableSpan,
    table_element: dict[str, Any] | None,
) -> list[tuple[int, int]]:
    """List the span's cells in row-major order, keeping only those holding text.

    Without a live ``table_element`` the caller has no way to tell, so every
    cell is returned and the previous style-everything behavior is preserved.
    """
    cells: list[tuple[int, int]] = []
    for row_index in range(span.start_row or 0, span.end_row or 0):
        for column_index in range(span.start_col or 0, span.end_col or 0):
            if table_element is not None and not live_cell_text(table_element, row_index, column_index):
                continue
            cells.append((row_index, column_index))
    return cells


def _build_format_table_requests(
    *,
    object_id: str,
    a1: str,
    text: Any = None,
    fill: str = '',
    alignment: str = '',
    borders: Any = None,
    table_rows: int | None = None,
    table_columns: int | None = None,
    table_element: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Expand a table format op; clip open A1 when live dimensions are provided.

    When ``table_element`` is supplied, text and paragraph styling is limited to
    cells that currently hold text, because Slides fails the batch on styling a
    cell with no text run. Fill and border requests cover the whole range.
    """
    span = parse_table_a1(a1)
    if table_rows is not None and table_columns is not None:
        span = clip_span(span, table_rows, table_columns)
    table_range = _closed_table_range(span)
    styled = _span_cells_with_text(span, table_element)
    requests: list[dict[str, Any]] = []
    if fill:
        requests.append(
            build_update_table_cell_properties(
                object_id=object_id,
                table_range=table_range,
                table_cell_properties={'tableCellBackgroundFill': {'solidFill': {'color': fill}}},
                fields='tableCellBackgroundFill.solidFill.color',
            )
        )
    if text is not None and not isinstance(text, dict):
        raise ValueError('invalid_input:format_table text must be an object')
    if text:
        style: dict[str, Any] = {}
        if text.get('font'):
            style['fontFamily'] = str(text['font'])
        if text.get('size') is not None:
            style['fontSize'] = {'magnitude': text['size'], 'unit': 'PT'}
        if text.get('bold') is not None:
            style['bold'] = bool(text['bold'])
        if text.get('foreground'):
            style['foregroundColor'] = text['foreground']
        if style:
            for row_index, column_index in styled:
                requests.append(
                    build_update_text_style(
                        object_id=object_id,
                        style=style,
                        fields=','.join(style.keys()),
                        cell_location={'rowIndex': row_index, 'columnIndex': column_index},
                    )
                )
    if alignment:
        normalized = {
            'LEFT': 'START',
            'CENTER': 'CENTER',
            'RIGHT': 'END',
            'JUSTIFIED': 'JUSTIFIED',
        }.get(alignment.upper())
        if normalized is None:
            raise ValueError(f'invalid_input:unsupported table alignment {alignment!r}')
        for row_index, column_index in styled:
            requests.append(
                build_update_paragraph_style(
                    object_id=object_id,
                    style={'alignment': normalized},
                    fields='alignment',
                    cell_location={'rowIndex': row_index, 'columnIndex': column_index},
                )
            )
    if borders is not None and not isinstance(borders, dict):
        raise ValueError('invalid_input:format_table borders must be an object')
    positions = {
        'top': 'TOP',
        'bottom': 'BOTTOM',
        'left': 'LEFT',
        'right': 'RIGHT',
        'inner_horizontal': 'INNER_HORIZONTAL',
        'inner_vertical': 'INNER_VERTICAL',
    }
    for name, spec in (borders or {}).items():
        position = positions.get(name)
        if position is None:
            raise ValueError(f'invalid_input:unsupported table border {name!r}')
        properties: dict[str, Any]
        if spec is False:
            properties = {'tableBorderFill': {'propertyState': 'NOT_RENDERED'}}
            fields = 'tableBorderFill.propertyState'
        elif isinstance(spec, dict) and spec.get('color'):
            properties = {'tableBorderFill': {'solidFill': {'color': spec['color']}}}
            fields = 'tableBorderFill.solidFill.color'
            if spec.get('weight_pt') is not None:
                properties['weight'] = {'magnitude': spec['weight_pt'], 'unit': 'PT'}
                fields += ',weight'
        else:
            raise ValueError(f'invalid_input:border {name!r} requires color or false')
        requests.append(
            build_update_table_border_properties(
                object_id=object_id,
                table_range=table_range,
                border_position=position,
                table_border_properties=properties,
                fields=fields,
            )
        )
    return requests


def build_insert_text(
    *,
    object_id: str,
    text: str,
    insertion_index: int = 0,
    cell_location: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build an insertText request for a shape or optional table cell."""
    body: dict[str, Any] = {
        'objectId': object_id,
        'text': text,
        'insertionIndex': insertion_index,
    }
    if cell_location is not None:
        body['cellLocation'] = dict(cell_location)
    return {'insertText': body}


def build_delete_text(
    *,
    object_id: str,
    text_range: dict[str, Any] | None = None,
    cell_location: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build a deleteText request for a shape or optional table cell."""
    body: dict[str, Any] = {
        'objectId': object_id,
        'textRange': text_range or {'type': 'ALL'},
    }
    if cell_location is not None:
        body['cellLocation'] = dict(cell_location)
    return {'deleteText': body}


def build_set_shape_text(
    *,
    object_id: str,
    text: str,
    clear_existing: bool = True,
) -> list[dict[str, Any]]:
    """Build deleteText + insertText to replace (or clear) shape text.

    Empty ``text`` with ``clear_existing`` yields only deleteText. When
    ``clear_existing`` is false and ``text`` is empty, returns an empty list.
    """
    requests: list[dict[str, Any]] = []
    if clear_existing:
        requests.append(build_delete_text(object_id=object_id))
    if not text:
        return requests
    requests.append(build_insert_text(object_id=object_id, text=text))
    return requests


def build_replace_shape_text(
    *,
    object_id: str,
    text: str,
    text_range: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build deleteText plus insertion at a resolved FIXED_RANGE start index."""
    if text_range.get('type') != 'FIXED_RANGE':
        raise ValueError('invalid_input:replace_shape_text range must resolve to FIXED_RANGE')
    start = text_range.get('startIndex')
    if not isinstance(start, int):
        raise ValueError('invalid_input:replace_shape_text range requires startIndex')
    requests = [build_delete_text(object_id=object_id, text_range=text_range)]
    if text:
        requests.append(build_insert_text(object_id=object_id, text=text, insertion_index=start))
    return requests


def build_update_paragraph_style(
    *,
    object_id: str,
    style: dict[str, Any],
    fields: str = '',
    text_range: dict[str, Any] | None = None,
    cell_location: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build updateParagraphStyle; ``fields`` defaults to keys in ``style``."""
    field_mask = fields or ','.join(style.keys())
    body: dict[str, Any] = {
        'objectId': object_id,
        'style': dict(style),
        'textRange': text_range or {'type': 'ALL'},
        'fields': field_mask,
    }
    if cell_location is not None:
        body['cellLocation'] = dict(cell_location)
    return {'updateParagraphStyle': body}


def build_create_paragraph_bullets(
    *,
    object_id: str,
    bullet_preset: str,
    text_range: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build createParagraphBullets for a shape's text range."""
    return {
        'createParagraphBullets': {
            'objectId': object_id,
            'bulletPreset': bullet_preset,
            'textRange': text_range or {'type': 'ALL'},
        }
    }


def build_delete_paragraph_bullets(
    *,
    object_id: str,
    text_range: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deleteParagraphBullets for a shape's text range."""
    return {
        'deleteParagraphBullets': {
            'objectId': object_id,
            'textRange': text_range or {'type': 'ALL'},
        }
    }


def line_span_from_endpoints(
    *,
    x1_emu: float | int,
    y1_emu: float | int,
    x2_emu: float | int,
    y2_emu: float | int,
    object_id: str,
    kind: str,
) -> tuple[float, float, float, float, float, float]:
    """Return translate_x, translate_y, box_w, box_h, sign_x, sign_y for a free line.

    Identical endpoints are invalid. A zero axis floors to 1 EMU with sign +1.
    """
    delta_x = float(x2_emu) - float(x1_emu)
    delta_y = float(y2_emu) - float(y1_emu)
    if delta_x == 0 and delta_y == 0:
        label = object_id or 'line'
        raise ValueError(f'invalid_input:{kind} endpoints for {label} are identical')
    box_width = max(abs(delta_x), 1.0)
    box_height = max(abs(delta_y), 1.0)
    sign_x = -1.0 if delta_x < 0 else 1.0
    sign_y = -1.0 if delta_y < 0 else 1.0
    return float(x1_emu), float(y1_emu), box_width, box_height, sign_x, sign_y


def build_create_line(
    *,
    page_id: str,
    x1_emu: float | int,
    y1_emu: float | int,
    x2_emu: float | int,
    y2_emu: float | int,
    category: str = 'STRAIGHT',
    object_id: str = '',
) -> dict[str, Any]:
    """Build createLine from page-relative EMU endpoints (identical points invalid)."""
    translate_x, translate_y, box_w, box_h, sign_x, sign_y = line_span_from_endpoints(
        x1_emu=x1_emu,
        y1_emu=y1_emu,
        x2_emu=x2_emu,
        y2_emu=y2_emu,
        object_id=object_id,
        kind='create_line',
    )
    body: dict[str, Any] = {
        'category': category,
        'elementProperties': build_element_properties(
            page_id=page_id,
            width_emu=box_w,
            height_emu=box_h,
            translate_x_emu=translate_x,
            translate_y_emu=translate_y,
            scale_x=sign_x,
            scale_y=sign_y,
        ),
    }
    if object_id:
        body['objectId'] = object_id
    return {'createLine': body}


def build_update_line_properties(
    *,
    object_id: str,
    line_properties: dict[str, Any],
    fields: str = '',
) -> dict[str, Any]:
    """Build updateLineProperties; fill colors use OpaqueColor path rules."""
    normalized = normalize_colors_in_obj(line_properties)
    field_mask = fields or '*'
    return {
        'updateLineProperties': {
            'objectId': object_id,
            'lineProperties': normalized,
            'fields': field_mask,
        }
    }


def build_update_line_category(
    *,
    object_id: str,
    line_category: str,
) -> dict[str, Any]:
    """Build updateLineCategory (STRAIGHT / BENT / CURVED)."""
    return {
        'updateLineCategory': {
            'objectId': object_id,
            'lineCategory': line_category,
        }
    }


def build_reroute_line(*, object_id: str) -> dict[str, Any]:
    """Build rerouteLine to snap connectors to nearest connection sites."""
    return {'rerouteLine': {'objectId': object_id}}


def build_update_page_element_transform(
    *,
    object_id: str,
    transform: dict[str, Any],
    apply_mode: str = 'ABSOLUTE',
) -> dict[str, Any]:
    """Build updatePageElementTransform (ABSOLUTE or RELATIVE applyMode)."""
    return {
        'updatePageElementTransform': {
            'objectId': object_id,
            'applyMode': apply_mode,
            'transform': dict(transform),
        }
    }


def build_set_element_box(
    *,
    object_id: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    current_width_emu: float | int = 0,
    current_height_emu: float | int = 0,
) -> dict[str, Any]:
    """Build an ABSOLUTE transform for a requested page-element box in EMU."""
    if width_emu <= 0 or height_emu <= 0:
        raise ValueError('invalid_input:set_element_box width_emu and height_emu must be greater than 0')
    current_width = current_width_emu if current_width_emu > 0 else 1
    current_height = current_height_emu if current_height_emu > 0 else 1
    return build_update_page_element_transform(
        object_id=object_id,
        transform={
            'scaleX': width_emu / current_width,
            'scaleY': height_emu / current_height,
            'translateX': translate_x_emu,
            'translateY': translate_y_emu,
            'unit': 'EMU',
        },
        apply_mode='ABSOLUTE',
    )


def build_move_line(
    *,
    object_id: str,
    x1_emu: float | int,
    y1_emu: float | int,
    x2_emu: float | int,
    y2_emu: float | int,
    current_width_emu: float | int = 0,
    current_height_emu: float | int = 0,
) -> dict[str, Any]:
    """Build an ABSOLUTE updatePageElementTransform placing a free line on two endpoints.

    Slides has no request that resizes an existing page element, so the new
    bounding box is expressed as scale relative to the element's current
    ``size`` (which the caller must read from the live presentation): the
    rendered box is ``size * transform``. The local origin of a line is its
    start point, so the translate is the first endpoint — that is the min
    corner for a left-to-right / top-to-bottom run, and the opposite corner
    when the negative scale mirrors the box back onto the span.

    A degenerate axis (a truly horizontal or vertical rule) collapses to 1 EMU
    so the element keeps a usable, axis-aligned box instead of shearing.
    """
    translate_x, translate_y, box_w, box_h, sign_x, sign_y = line_span_from_endpoints(
        x1_emu=x1_emu,
        y1_emu=y1_emu,
        x2_emu=x2_emu,
        y2_emu=y2_emu,
        object_id=object_id,
        kind='move_line',
    )
    # Missing/zero size would divide by zero; Slides reports EMU magnitudes here.
    current_width = current_width_emu if current_width_emu > 0 else 1
    current_height = current_height_emu if current_height_emu > 0 else 1
    scale_x = (box_w / current_width) * sign_x
    scale_y = (box_h / current_height) * sign_y
    return build_update_page_element_transform(
        object_id=object_id,
        transform={
            'scaleX': scale_x,
            'scaleY': scale_y,
            'translateX': translate_x,
            'translateY': translate_y,
            'unit': 'EMU',
        },
        apply_mode='ABSOLUTE',
    )


def build_update_page_elements_z_order(
    *,
    object_ids: list[str],
    operation: str,
) -> dict[str, Any]:
    """Build updatePageElementsZOrder for a list of page element ids."""
    return {
        'updatePageElementsZOrder': {
            'pageElementObjectIds': list(object_ids),
            'operation': operation,
        }
    }


def build_duplicate_object(*, object_id: str) -> dict[str, Any]:
    """Build duplicateObject for a page element (or slide) id."""
    return {'duplicateObject': {'objectId': object_id}}


def build_group_objects(
    *,
    object_ids: list[str],
    group_object_id: str = '',
) -> dict[str, Any]:
    """Build groupObjects for two or more page element ids."""
    if len(object_ids) < 2:
        raise ValueError('invalid_input:group_objects requires at least two object_ids')
    body: dict[str, Any] = {'childrenObjectIds': list(object_ids)}
    if group_object_id:
        body['groupObjectId'] = group_object_id
    return {'groupObjects': body}


def build_ungroup_objects(*, object_ids: list[str]) -> dict[str, Any]:
    """Build ungroupObjects for one or more group object ids."""
    return {'ungroupObjects': {'objectIds': list(object_ids)}}


def build_create_image(
    *,
    page_id: str,
    url: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    object_id: str = '',
    scale_x: float = 1,
    scale_y: float = 1,
) -> dict[str, Any]:
    """Build a createImage request from a publicly reachable URL."""
    body: dict[str, Any] = {
        'url': url,
        'elementProperties': build_element_properties(
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            scale_x=scale_x,
            scale_y=scale_y,
        ),
    }
    if object_id:
        body['objectId'] = object_id
    return {'createImage': body}


def build_delete_object(*, object_id: str) -> dict[str, Any]:
    """Build a deleteObject request for a page or page element."""
    return {'deleteObject': {'objectId': object_id}}


def build_replace_all_text(
    *,
    find_text: str,
    replace_text: str,
    match_case: bool = False,
    page_object_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build a replaceAllText request for deck-wide (or page-scoped) find/replace."""
    body: dict[str, Any] = {
        'containsText': {'text': find_text, 'matchCase': match_case},
        'replaceText': replace_text,
    }
    if page_object_ids:
        body['pageObjectIds'] = list(page_object_ids)
    return {'replaceAllText': body}


def build_update_text_style(
    *,
    object_id: str,
    style: dict[str, Any],
    fields: str = '',
    text_range: dict[str, Any] | None = None,
    cell_location: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build updateTextStyle; hex colors in ``style`` become OptionalColor."""
    normalized = normalize_colors_in_obj(style)
    field_mask = fields or ','.join(normalized.keys())
    body: dict[str, Any] = {
        'objectId': object_id,
        'style': normalized,
        'textRange': text_range or {'type': 'ALL'},
        'fields': field_mask,
    }
    if cell_location is not None:
        body['cellLocation'] = dict(cell_location)
    return {'updateTextStyle': body}


def build_update_table_cell_properties(
    *,
    object_id: str,
    table_range: dict[str, Any],
    table_cell_properties: dict[str, Any],
    fields: str = '',
) -> dict[str, Any]:
    """Build updateTableCellProperties with normalized fill colors."""
    normalized = normalize_colors_in_obj(table_cell_properties)
    return {
        'updateTableCellProperties': {
            'objectId': object_id,
            'tableRange': dict(table_range),
            'tableCellProperties': normalized,
            'fields': fields or ','.join(normalized.keys()),
        }
    }


def build_update_table_border_properties(
    *,
    object_id: str,
    table_range: dict[str, Any],
    border_position: str,
    table_border_properties: dict[str, Any],
    fields: str = '',
) -> dict[str, Any]:
    """Build updateTableBorderProperties with normalized border fill colors."""
    normalized = normalize_colors_in_obj(table_border_properties)
    return {
        'updateTableBorderProperties': {
            'objectId': object_id,
            'tableRange': dict(table_range),
            'borderPosition': border_position,
            'tableBorderProperties': normalized,
            'fields': fields or ','.join(normalized.keys()),
        }
    }


def _writable_shape_properties_fields(shape_properties: dict[str, Any], fields: str) -> str:
    """Build an updateShapeProperties mask that never includes read-only autofit children.

    Google rejects ``*`` (and a bare ``autofit`` object) because Autofit.fontScale
    and Autofit.lineSpacingReduction are output-only. Default to the keys the
    caller actually sent; rewrite ``autofit`` to ``autofit.autofitType``.
    """
    stripped = fields.strip() if fields else ''
    source = stripped if stripped and stripped != '*' else ','.join(shape_properties.keys())
    parts: list[str] = []
    for token in source.split(','):
        name = token.strip()
        if not name or name == '*':
            continue
        if name == 'autofit':
            name = 'autofit.autofitType'
        parts.append(name)
    if not parts:
        raise ValueError('invalid_input:shape_properties field mask is empty')
    return ','.join(parts)


def build_update_shape_properties(
    *,
    object_id: str,
    shape_properties: dict[str, Any],
    fields: str = '',
) -> dict[str, Any]:
    """Build updateShapeProperties; fill colors become OpaqueColor (path-aware)."""
    normalized = normalize_colors_in_obj(shape_properties)
    field_mask = _writable_shape_properties_fields(shape_properties, fields)
    return {
        'updateShapeProperties': {
            'objectId': object_id,
            'shapeProperties': normalized,
            'fields': field_mask,
        }
    }


def build_update_slides_position(
    *,
    slide_object_ids: list[str],
    insertion_index: int,
) -> dict[str, Any]:
    """Build updateSlidesPosition for an ordered list of slide ids."""
    return {
        'updateSlidesPosition': {
            'slideObjectIds': list(slide_object_ids),
            'insertionIndex': insertion_index,
        }
    }


def build_create_sheets_chart(
    *,
    spreadsheet_id: str,
    chart_id: int,
    page_id: str,
    width_emu: float | int,
    height_emu: float | int,
    translate_x_emu: float | int,
    translate_y_emu: float | int,
    linking_mode: str = 'LINKED',
    object_id: str = '',
    scale_x: float = 1,
    scale_y: float = 1,
) -> dict[str, Any]:
    """Build createSheetsChart with spreadsheetId, chartId, linkingMode, elementProperties.

    ``linking_mode`` defaults to LINKED so the embed refreshes with the sheet.
    The service account needs Editor on both the presentation and the spreadsheet.
    """
    body: dict[str, Any] = {
        'spreadsheetId': spreadsheet_id,
        'chartId': chart_id,
        'linkingMode': linking_mode,
        'elementProperties': build_element_properties(
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            scale_x=scale_x,
            scale_y=scale_y,
        ),
    }
    if object_id:
        body['objectId'] = object_id
    return {'createSheetsChart': body}


def build_refresh_sheets_chart(*, object_id: str) -> dict[str, Any]:
    """Build refreshSheetsChart for a linked chart page element object id."""
    return {'refreshSheetsChart': {'objectId': object_id}}


def filter_sheets_charts(
    slides: list[dict[str, Any]],
    *,
    slide_id: str = '',
) -> list[dict[str, Any]]:
    """Collect sheetsChart page elements; optional ``slide_id`` scopes to one slide.

    Returns compact dicts with object_id, slide_object_id, spreadsheet_id, chart_id.
    Non-chart page elements are ignored.
    """
    charts: list[dict[str, Any]] = []
    for slide in slides:
        sid = slide.get('objectId', '')
        if slide_id and sid != slide_id:
            continue
        for element in slide.get('pageElements') or []:
            chart = element.get('sheetsChart')
            if not chart:
                continue
            charts.append(
                {
                    'object_id': element.get('objectId', ''),
                    'slide_object_id': sid,
                    'spreadsheet_id': chart.get('spreadsheetId', ''),
                    'chart_id': chart.get('chartId'),
                }
            )
    return charts


def _require(entry: dict[str, Any], *keys: str, index: int | None = None) -> None:
    """Raise invalid_input when any required op field is missing or empty."""
    for key in keys:
        if entry.get(key) in (None, ''):
            op = entry.get('op') or entry.get('type') or '?'
            where = f'ops[{index}] ' if index is not None else ''
            raise ValueError(f'invalid_input:{where}op={op} missing required field: {key}')


def build_op_requests(entry: dict[str, Any], index: int | None = None) -> list[dict[str, Any]]:
    """Expand one typed batch_update op dict into Slides API Request dicts.

    Accepts ``op`` or ``type`` as the selector. Unknown ops fail with
    ``invalid_input`` before any API call.
    """
    op = entry.get('op') or entry.get('type')
    if not op:
        raise ValueError('invalid_input:missing "op" (or "type") key')
    op_name = str(op)

    if op_name == 'create_slide':
        return [
            build_create_slide(
                layout_id=str(entry.get('layout_id') or ''),
                predefined_layout=str(entry.get('predefined_layout') or ''),
                insertion_index=entry.get('insertion_index'),
                object_id_hint=str(entry.get('object_id') or entry.get('object_id_hint') or ''),
            )
        ]
    if op_name == 'delete_object':
        _require(entry, 'object_id', index=index)
        return [build_delete_object(object_id=str(entry['object_id']))]
    if op_name == 'insert_text':
        _require(entry, 'object_id', 'text', index=index)
        return [
            build_insert_text(
                object_id=str(entry['object_id']),
                text=str(entry['text']),
                insertion_index=int(entry.get('insertion_index') or 0),
            )
        ]
    if op_name == 'delete_text':
        _require(entry, 'object_id', index=index)
        return [
            build_delete_text(
                object_id=str(entry['object_id']),
                text_range=entry.get('text_range'),
            )
        ]
    if op_name == 'create_shape':
        _require(
            entry,
            'page_id',
            'shape_type',
            'width_emu',
            'height_emu',
            'translate_x_emu',
            'translate_y_emu',
            index=index,
        )
        return build_create_shape_requests(
            page_id=str(entry['page_id']),
            shape_type=str(entry['shape_type']),
            width_emu=entry['width_emu'],
            height_emu=entry['height_emu'],
            translate_x_emu=entry['translate_x_emu'],
            translate_y_emu=entry['translate_y_emu'],
            object_id=str(entry.get('object_id') or ''),
            text=str(entry.get('text') or ''),
            scale_x=float(entry.get('scale_x') or 1),
            scale_y=float(entry.get('scale_y') or 1),
        )
    if op_name == 'create_image':
        _require(
            entry,
            'page_id',
            'url',
            'width_emu',
            'height_emu',
            'translate_x_emu',
            'translate_y_emu',
            index=index,
        )
        return [
            build_create_image(
                page_id=str(entry['page_id']),
                url=str(entry['url']),
                width_emu=entry['width_emu'],
                height_emu=entry['height_emu'],
                translate_x_emu=entry['translate_x_emu'],
                translate_y_emu=entry['translate_y_emu'],
                object_id=str(entry.get('object_id') or ''),
                scale_x=float(entry.get('scale_x') or 1),
                scale_y=float(entry.get('scale_y') or 1),
            )
        ]
    if op_name == 'update_text_style':
        _require(entry, 'object_id', 'style', index=index)
        style = entry['style']
        if not isinstance(style, dict):
            raise ValueError(f'invalid_input:ops[{index}] op=update_text_style style must be an object')
        return [
            build_update_text_style(
                object_id=str(entry['object_id']),
                style=style,
                fields=str(entry.get('fields') or ''),
                text_range=entry.get('text_range'),
            )
        ]
    if op_name == 'update_shape_properties':
        _require(entry, 'object_id', 'shape_properties', index=index)
        props = entry['shape_properties']
        if not isinstance(props, dict):
            raise ValueError(
                f'invalid_input:ops[{index}] op=update_shape_properties shape_properties must be an object'
            )
        return [
            build_update_shape_properties(
                object_id=str(entry['object_id']),
                shape_properties=props,
                fields=str(entry.get('fields') or ''),
            )
        ]
    if op_name == 'replace_all_text':
        _require(entry, 'find_text', index=index)
        return [
            build_replace_all_text(
                find_text=str(entry['find_text']),
                replace_text=str(entry.get('replace_text') or ''),
                match_case=bool(entry.get('match_case', False)),
                page_object_ids=entry.get('page_object_ids'),
            )
        ]
    if op_name == 'update_slides_position':
        _require(entry, 'slide_object_ids', 'insertion_index', index=index)
        ids = entry['slide_object_ids']
        if not isinstance(ids, list):
            raise ValueError(f'invalid_input:ops[{index}] op=update_slides_position slide_object_ids must be a list')
        return [
            build_update_slides_position(
                slide_object_ids=[str(i) for i in ids],
                insertion_index=int(entry['insertion_index']),
            )
        ]
    if op_name == 'create_sheets_chart':
        _require(
            entry,
            'spreadsheet_id',
            'chart_id',
            'page_id',
            'width_emu',
            'height_emu',
            'translate_x_emu',
            'translate_y_emu',
            index=index,
        )
        return [
            build_create_sheets_chart(
                spreadsheet_id=str(entry['spreadsheet_id']),
                chart_id=int(entry['chart_id']),
                page_id=str(entry['page_id']),
                width_emu=entry['width_emu'],
                height_emu=entry['height_emu'],
                translate_x_emu=entry['translate_x_emu'],
                translate_y_emu=entry['translate_y_emu'],
                linking_mode=str(entry.get('linking_mode') or 'LINKED'),
                object_id=str(entry.get('object_id') or ''),
                scale_x=float(entry.get('scale_x') or 1),
                scale_y=float(entry.get('scale_y') or 1),
            )
        ]
    if op_name == 'refresh_sheets_chart':
        _require(entry, 'object_id', index=index)
        return [build_refresh_sheets_chart(object_id=str(entry['object_id']))]
    if op_name == 'set_shape_text':
        _require(entry, 'object_id', index=index)
        return build_set_shape_text(
            object_id=str(entry['object_id']),
            text=str(entry.get('text') or ''),
            clear_existing=bool(entry.get('clear_existing', True)),
        )
    if op_name == 'replace_shape_text':
        _require(entry, 'object_id', 'range', index=index)
        text_range = entry.get('text_range')
        if not isinstance(text_range, dict):
            raise ValueError(f'invalid_input:ops[{index}] op=replace_shape_text range was not resolved')
        return build_replace_shape_text(
            object_id=str(entry['object_id']),
            text=str(entry.get('text') or ''),
            text_range=text_range,
        )
    if op_name == 'update_paragraph_style':
        _require(entry, 'object_id', 'style', index=index)
        style = entry['style']
        if not isinstance(style, dict):
            raise ValueError(f'invalid_input:ops[{index}] op=update_paragraph_style style must be an object')
        return [
            build_update_paragraph_style(
                object_id=str(entry['object_id']),
                style=style,
                fields=str(entry.get('fields') or ''),
                text_range=entry.get('text_range'),
            )
        ]
    if op_name == 'create_paragraph_bullets':
        _require(entry, 'object_id', 'bullet_preset', index=index)
        return [
            build_create_paragraph_bullets(
                object_id=str(entry['object_id']),
                bullet_preset=str(entry['bullet_preset']),
                text_range=entry.get('text_range'),
            )
        ]
    if op_name == 'delete_paragraph_bullets':
        _require(entry, 'object_id', index=index)
        return [
            build_delete_paragraph_bullets(
                object_id=str(entry['object_id']),
                text_range=entry.get('text_range'),
            )
        ]
    if op_name == 'create_line':
        _require(
            entry,
            'page_id',
            'x1_emu',
            'y1_emu',
            'x2_emu',
            'y2_emu',
            index=index,
        )
        return [
            build_create_line(
                page_id=str(entry['page_id']),
                x1_emu=entry['x1_emu'],
                y1_emu=entry['y1_emu'],
                x2_emu=entry['x2_emu'],
                y2_emu=entry['y2_emu'],
                category=str(entry.get('category') or 'STRAIGHT'),
                object_id=str(entry.get('object_id') or ''),
            )
        ]
    if op_name == 'update_line_properties':
        _require(entry, 'object_id', 'line_properties', index=index)
        props = entry['line_properties']
        if not isinstance(props, dict):
            raise ValueError(f'invalid_input:ops[{index}] op=update_line_properties line_properties must be an object')
        return [
            build_update_line_properties(
                object_id=str(entry['object_id']),
                line_properties=props,
                fields=str(entry.get('fields') or ''),
            )
        ]
    if op_name == 'update_line_category':
        _require(entry, 'object_id', 'line_category', index=index)
        return [
            build_update_line_category(
                object_id=str(entry['object_id']),
                line_category=str(entry['line_category']),
            )
        ]
    if op_name == 'reroute_line':
        _require(entry, 'object_id', index=index)
        return [build_reroute_line(object_id=str(entry['object_id']))]
    if op_name == 'update_page_element_transform':
        _require(entry, 'object_id', 'transform', index=index)
        transform = entry['transform']
        if not isinstance(transform, dict):
            raise ValueError(f'invalid_input:ops[{index}] op=update_page_element_transform transform must be an object')
        return [
            build_update_page_element_transform(
                object_id=str(entry['object_id']),
                transform=transform,
                apply_mode=str(entry.get('apply_mode') or 'ABSOLUTE'),
            )
        ]
    if op_name == 'set_element_box':
        _require(
            entry,
            'object_id',
            'width_emu',
            'height_emu',
            'translate_x_emu',
            'translate_y_emu',
            index=index,
        )
        return [
            build_set_element_box(
                object_id=str(entry['object_id']),
                width_emu=entry['width_emu'],
                height_emu=entry['height_emu'],
                translate_x_emu=entry['translate_x_emu'],
                translate_y_emu=entry['translate_y_emu'],
                current_width_emu=entry.get('current_width_emu') or 0,
                current_height_emu=entry.get('current_height_emu') or 0,
            )
        ]
    if op_name == 'move_line':
        _require(entry, 'object_id', 'x1_emu', 'y1_emu', 'x2_emu', 'y2_emu', index=index)
        # current_*_emu are injected by SlidesClient.apply_ops from the live element.
        return [
            build_move_line(
                object_id=str(entry['object_id']),
                x1_emu=entry['x1_emu'],
                y1_emu=entry['y1_emu'],
                x2_emu=entry['x2_emu'],
                y2_emu=entry['y2_emu'],
                current_width_emu=entry.get('current_width_emu') or 0,
                current_height_emu=entry.get('current_height_emu') or 0,
            )
        ]
    if op_name == 'update_page_elements_z_order':
        _require(entry, 'object_ids', 'operation', index=index)
        ids = entry['object_ids']
        if not isinstance(ids, list):
            raise ValueError(f'invalid_input:ops[{index}] op=update_page_elements_z_order object_ids must be a list')
        return [
            build_update_page_elements_z_order(
                object_ids=[str(i) for i in ids],
                operation=str(entry['operation']),
            )
        ]
    if op_name == 'duplicate_object':
        _require(entry, 'object_id', index=index)
        return [build_duplicate_object(object_id=str(entry['object_id']))]
    if op_name == 'group_objects':
        _require(entry, 'object_ids', index=index)
        ids = entry['object_ids']
        if not isinstance(ids, list):
            raise ValueError(f'invalid_input:ops[{index}] op=group_objects object_ids must be a list')
        return [
            build_group_objects(
                object_ids=[str(i) for i in ids],
                group_object_id=str(entry.get('group_object_id') or ''),
            )
        ]
    if op_name == 'ungroup_objects':
        _require(entry, 'object_ids', index=index)
        ids = entry['object_ids']
        if not isinstance(ids, list):
            raise ValueError(f'invalid_input:ops[{index}] op=ungroup_objects object_ids must be a list')
        return [build_ungroup_objects(object_ids=[str(i) for i in ids])]
    if op_name == 'create_table':
        _require(
            entry,
            'page_id',
            'rows',
            'columns',
            'width_emu',
            'height_emu',
            'translate_x_emu',
            'translate_y_emu',
            index=index,
        )
        hint = str(entry.get('object_id') or '')
        if not hint:
            raise ValueError(f'invalid_input:ops[{index}] op=create_table missing required field: object_id')
        return build_create_table_requests(
            page_id=str(entry['page_id']),
            rows=int(entry['rows']),
            columns=int(entry['columns']),
            width_emu=entry['width_emu'],
            height_emu=entry['height_emu'],
            translate_x_emu=entry['translate_x_emu'],
            translate_y_emu=entry['translate_y_emu'],
            object_id=hint,
            number_columns=str(entry.get('number_columns') or ''),
            outer_border=bool(entry.get('outer_border')),
            values=entry.get('values'),
        )
    if op_name == 'write_table':
        _require(entry, 'object_id', 'range', 'values', index=index)
        return _build_write_table_requests(
            object_id=str(entry['object_id']),
            a1=str(entry['range']),
            values=entry['values'],
            table_rows=entry.get('table_rows'),
            table_columns=entry.get('table_columns'),
            table_element=entry.get('table_element'),
        )
    if op_name == 'format_table':
        _require(entry, 'object_id', 'range', index=index)
        return _build_format_table_requests(
            object_id=str(entry['object_id']),
            a1=str(entry['range']),
            text=entry.get('text'),
            fill=str(entry.get('fill') or ''),
            alignment=str(entry.get('alignment') or ''),
            borders=entry.get('borders'),
            table_rows=entry.get('table_rows'),
            table_columns=entry.get('table_columns'),
            table_element=entry.get('table_element'),
        )
    if op_name == 'insert_table_rows':
        _require(entry, 'object_id', 'at', 'count', index=index)
        rows = _row_indices(str(entry['at']))
        if len(rows) != 1:
            raise ValueError('invalid_input:insert_table_rows at must identify one row')
        return [
            build_insert_table_rows(
                object_id=str(entry['object_id']),
                cell_location={'rowIndex': rows[0], 'columnIndex': 0},
                insert_below=bool(entry.get('below', True)),
                number=int(entry['count']),
            )
        ]
    if op_name == 'delete_table_rows':
        _require(entry, 'object_id', 'range', index=index)
        return [
            build_delete_table_row(
                object_id=str(entry['object_id']),
                cell_location={'rowIndex': row_index, 'columnIndex': 0},
            )
            for row_index in reversed(_row_indices(str(entry['range'])))
        ]
    if op_name == 'insert_table_columns':
        _require(entry, 'object_id', 'at', 'count', index=index)
        columns = _column_indices(str(entry['at']))
        right = bool(entry.get('right', True))
        anchor = columns[-1] if right else columns[0]
        return [
            build_insert_table_columns(
                object_id=str(entry['object_id']),
                cell_location={'rowIndex': 0, 'columnIndex': anchor},
                insert_right=right,
                number=int(entry['count']),
            )
        ]
    if op_name == 'delete_table_columns':
        _require(entry, 'object_id', 'range', index=index)
        return [
            build_delete_table_column(
                object_id=str(entry['object_id']),
                cell_location={'rowIndex': 0, 'columnIndex': column_index},
            )
            for column_index in reversed(_column_indices(str(entry['range'])))
        ]
    if op_name in ('merge_cells', 'unmerge_cells'):
        _require(entry, 'object_id', 'range', index=index)
        span = parse_table_a1(str(entry['range']))
        table_rows = entry.get('table_rows')
        table_columns = entry.get('table_columns')
        if table_rows is not None and table_columns is not None:
            span = clip_span(span, int(table_rows), int(table_columns))
        table_range = _closed_table_range(span)
        builder = build_merge_table_cells if op_name == 'merge_cells' else build_unmerge_table_cells
        return [builder(object_id=str(entry['object_id']), table_range=table_range)]
    if op_name == 'set_table_row_column_size':
        _require(entry, 'object_id', index=index)
        has_rows = bool(entry.get('rows'))
        has_height = entry.get('height_emu') is not None
        has_columns = bool(entry.get('columns'))
        has_width = entry.get('width_emu') is not None
        row_mode = has_rows and has_height and not has_columns and not has_width
        column_mode = has_columns and has_width and not has_rows and not has_height
        if not row_mode and not column_mode:
            raise ValueError(
                'invalid_input:set_table_row_column_size requires exactly one of '
                'rows+height_emu or columns+width_emu'
            )
        if row_mode:
            return [
                build_update_table_row_properties(
                    object_id=str(entry['object_id']),
                    row_indices=_row_indices(str(entry['rows'])),
                    height_emu=entry['height_emu'],
                )
            ]
        return [
            build_update_table_column_properties(
                object_id=str(entry['object_id']),
                column_indices=_column_indices(str(entry['columns'])),
                width_emu=entry['width_emu'],
            )
        ]

    raise ValueError(f'invalid_input:unknown_op:{op_name}')
