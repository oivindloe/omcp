# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Slides + Drive API wrappers for the MCP tool layer."""

import base64
import io
import logging
import math
import re
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from googleapiclient.http import MediaIoBaseUpload

from .auth import get_drive_service, get_slides_service
from .ops import (
    build_create_image,
    build_create_line,
    build_create_paragraph_bullets,
    build_create_shape_requests,
    build_create_sheets_chart,
    build_create_slide,
    build_create_table_requests,
    build_create_text_box,
    build_delete_object,
    build_delete_paragraph_bullets,
    build_delete_slide,
    build_delete_text,
    build_duplicate_object,
    build_duplicate_slide,
    build_group_objects,
    build_insert_text,
    build_move_line,
    build_move_slide,
    build_op_requests,
    build_refresh_sheets_chart,
    build_reorder_slides,
    build_replace_all_text,
    build_replace_shape_text,
    build_reroute_line,
    build_set_element_box,
    build_set_placeholder_text,
    build_set_shape_text,
    build_ungroup_objects,
    build_update_line_category,
    build_update_line_properties,
    build_update_page_element_transform,
    build_update_page_elements_z_order,
    build_update_paragraph_style,
    build_update_shape_properties,
    build_update_table_border_properties,
    build_update_table_cell_properties,
    build_update_text_style,
    coerce_table_values,
    filter_sheets_charts,
    live_cell_text,
)
from .table_a1 import (
    TableSpan,
    clip_span,
    format_table_a1,
    offset_values,
    parse_table_a1,
)
from .text_ranges import resolve_text_range, shape_text_payload

# Notes live on slideProperties.notesPage; the placeholder text is needed both to
# read notes and to decide whether a deleteText is safe before inserting.
_NOTES_FIELDS = 'slides(objectId,slideProperties(notesPage(objectId,pageElements(objectId,shape(placeholder,text)))))'


def _nested_page_element_fields(leaf_fields: str, *, group_depth: int) -> str:
    """Build a finite partial-response mask for nested element-group children."""
    fields = leaf_fields
    for _unused in range(group_depth):
        fields = f'{leaf_fields},elementGroup(children({fields}))'
    return fields


# Slides partial-response masks cannot express unbounded recursive schemas.
# Three nested group levels cover practical decks while keeping both reads valid
# and bounded; deeper ids retain the existing not-found/upstream behavior.
_GROUP_FIELD_DEPTH = 3
# move_line needs the line's current size (the transform scale is relative to it)
# and its connections, which decide whether an endpoint move is allowed at all.
_LINE_ELEMENT_FIELDS = _nested_page_element_fields(
    'objectId,size,line(lineProperties(startConnection,endConnection))',
    group_depth=_GROUP_FIELD_DEPTH,
)
_LINE_FIELDS = ','.join(
    f'{collection}(pageElements({_LINE_ELEMENT_FIELDS}))' for collection in ('slides', 'layouts', 'masters')
)
_TYPE_ELEMENT_FIELDS = _nested_page_element_fields(
    'objectId,line',
    group_depth=_GROUP_FIELD_DEPTH,
)
_PAGE_ELEMENT_TYPE_FIELDS = ','.join(
    f'{collection}(pageElements({_TYPE_ELEMENT_FIELDS}))' for collection in ('slides', 'layouts', 'masters')
)
_BOX_ELEMENT_FIELDS = _nested_page_element_fields(
    'objectId,size,line',
    group_depth=_GROUP_FIELD_DEPTH,
)
_ELEMENT_BOX_FIELDS = ','.join(
    f'{collection}(pageElements({_BOX_ELEMENT_FIELDS}))' for collection in ('slides', 'layouts', 'masters')
)
# Tables only live at the top level of a slide, so this mask matches the lookup
# in _find_table_element rather than the recursive group masks above.
_TABLE_TEXT_TARGET_FIELDS = 'slides(pageElements(objectId,table(rows)))'
# Typed ops whose requests address a whole shape; Slides refuses them on a table
# id because the underlying request then needs a cellLocation.
_SHAPE_TEXT_OPS = frozenset(
    {
        'insert_text',
        'delete_text',
        'set_shape_text',
        'replace_shape_text',
        'update_text_style',
        'update_paragraph_style',
        'create_paragraph_bullets',
        'delete_paragraph_bullets',
    }
)
# Shape-text ops that never read live text, so a table id would otherwise reach
# Slides unchecked. The rest are refused by the live read they already perform.
_UNREAD_SHAPE_TEXT_OPS = frozenset(
    {
        'insert_text',
        'delete_text',
        'create_paragraph_bullets',
        'delete_paragraph_bullets',
    }
)
# Typed ops that create a new page element under a caller-supplied id. Those ids
# are not readable until batchUpdate runs, so live type preflights skip them.
_ELEMENT_CREATE_OPS = frozenset(
    {
        'create_shape',
        'create_image',
        'create_line',
        'create_table',
        'create_sheets_chart',
    }
)
_log = logging.getLogger(__name__)

_THUMBNAIL_MAX_BYTES = 2_000_000

# Drive ids are URL-safe base64-ish tokens; anything else must not reach a URL.
_DRIVE_FILE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,200}$')
_DRIVE_CONTENT_DOMAIN = 'googleusercontent.com'
_PROBE_SNIFF_BYTES = 512
# Probing runs inside the 45s tool soft timeout, ahead of the Slides insert, so
# the worst case (see probe_budget_sec) has to stay well under it.
_PROBE_TIMEOUT_SEC = 4
# A just-granted anyone/reader ACL can lag behind the first anonymous read.
_PROBE_ATTEMPTS = 2
_PROBE_RETRY_DELAY_SEC = 1.0
# How a Drive-backed image reached Slides, reported back to the caller.
_FETCH_SOURCE_PUBLIC_LINK = 'public_link'
# Slides refuses anything else at insert time, per its createImage docs.
_INSERTABLE_MIME_TYPES = frozenset({'image/png', 'image/jpeg', 'image/gif'})


def _fetch_thumbnail_png(url: str, *, max_size_bytes: int) -> bytes:
    """HTTP GET a signed Slides thumbnail while bounding bytes held in memory."""
    request = Request(url, method='GET')
    with urlopen(request, timeout=30) as response:  # nosec B310 - URL is issued by the Slides API.
        content = cast(bytes, response.read(max_size_bytes + 1))
    if len(content) > max_size_bytes:
        raise ValueError(f'thumbnail_too_large:thumbnail exceeds {max_size_bytes} bytes')
    if not content.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('thumbnail_invalid:thumbnail response is not PNG')
    return content


def _presentation_url(presentation_id: str) -> str:
    """Build the standard Google Slides edit URL for a presentation id."""
    return f'https://docs.google.com/presentation/d/{presentation_id}/edit'


def _shape_has_text(element: dict[str, Any]) -> bool:
    """Return True when a page element shape has non-whitespace textRun content."""
    shape = element.get('shape') or {}
    text = shape.get('text') or {}
    for item in text.get('textElements') or []:
        if not isinstance(item, dict):
            continue
        run = item.get('textRun') or {}
        content = run.get('content') or ''
        if isinstance(content, str) and content.strip():
            return True
    return False


def validate_drive_file_id(file_id: str) -> str:
    """Require a Drive id that is safe to interpolate into a fetch URL."""
    candidate = file_id.strip()
    if not candidate or not _DRIVE_FILE_ID_RE.match(candidate):
        raise ValueError(f'invalid_input:drive_file_id must be a Drive file id, got {file_id!r}')
    return candidate


def drive_public_image_url(file_id: str) -> str:
    """Return the anonymous image URL for a publicly readable Drive file.

    The Drive content CDN (``lh3.googleusercontent.com/d/<id>``) is a plain byte
    fetch, so it serves Shared Drive items, and Slides accepts it in practice.
    ``drive.google.com/uc?export=download`` is deliberately not offered as a
    fallback: Slides answered its createImage "image should be publicly
    accessible" 400 for that form even on a shared file. Why it refuses is not
    documented, and a successful anonymous GET of it here would say nothing
    about whether Slides can ingest it.
    """
    return f'https://lh3.googleusercontent.com/d/{file_id}'


def probe_budget_sec() -> float:
    """Worst-case seconds spent choosing a fetch URL before the Slides insert.

    Covers the already-public check and the post-grant verification attempts.
    Exposed so probing cannot quietly grow past the tool soft timeout
    (``GOOGLE_SLIDES_SOFT_TIMEOUT_SEC``, 45s by default), which also has to
    cover the Drive calls and the batchUpdate.
    """
    probes = 1 + _PROBE_ATTEMPTS
    return probes * _PROBE_TIMEOUT_SEC + (_PROBE_ATTEMPTS - 1) * _PROBE_RETRY_DELAY_SEC


def probe_public_image(
    url: str,
    *,
    opener: Callable[..., Any] = urlopen,
) -> tuple[bool, str]:
    """Check anonymously that a Drive URL serves image bytes Slides can read.

    Returns ``(fetchable, detail)``. ``detail`` separates a definitive refusal
    (``http_404``, ``not_image:…``) from losing the connection entirely
    (``transport_error:…``), because only the former proves the URL is unusable.
    Sends no credentials: Slides fetches the URL anonymously too.
    """
    if not _is_drive_content_url(url):
        # Redacted on purpose: a signed thumbnail URL is a bearer credential.
        raise ValueError('invalid_input:refusing to probe a non-Drive image URL')
    request = Request(url, method='GET', headers={'Accept-Encoding': 'identity'})
    try:
        with opener(request, timeout=_PROBE_TIMEOUT_SEC) as response:  # nosec B310 - host is pinned above.
            head = cast(bytes, response.read(_PROBE_SNIFF_BYTES))
            # urlopen follows redirects, so re-pin the host that actually served us.
            served = str(response.geturl())
    except HTTPError as exc:
        return False, f'http_{exc.code}'
    except (URLError, TimeoutError, OSError) as exc:
        return False, f'transport_error:{exc}'
    if not _is_drive_content_url(served):
        return False, f'redirected:{urlsplit(served).hostname}'
    if _is_image_payload(head):
        return True, 'ok'
    return False, f'not_image:{head[:24]!r}'


def _is_drive_content_url(url: str) -> bool:
    """Return True for an HTTPS googleusercontent URL safe to fetch anonymously.

    Signed ``thumbnailLink`` values land on assorted ``lh*`` hosts, so the check
    is by domain rather than one host. Userinfo, odd ports, and raw CR/LF are
    refused because the URL can carry an authorization token.
    """
    if '\r' in url or '\n' in url:
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or '').rstrip('.').lower()
    google_content_host = host == _DRIVE_CONTENT_DOMAIN or host.endswith(f'.{_DRIVE_CONTENT_DOMAIN}')
    return (
        parsed.scheme == 'https'
        and google_content_host
        and parsed.username is None
        and parsed.password is None
        and port in {None, 443}
    )


def _is_image_payload(head: bytes) -> bool:
    """Sniff the leading bytes for the image formats Slides accepts.

    Limited to PNG/JPEG/GIF on purpose: anything else (e.g. WEBP) would pass a
    byte fetch and then be refused by the Slides insert.
    """
    return head.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a'))


def require_insertable_mime_type(mime_type: str, *, subject: str = 'mime_type') -> str:
    """Return the MIME type if Slides can insert it, else fail with invalid_input."""
    normalized = mime_type.strip().lower()
    if normalized not in _INSERTABLE_MIME_TYPES:
        allowed = ', '.join(sorted(_INSERTABLE_MIME_TYPES))
        raise ValueError(f'invalid_input:{subject} is {mime_type!r}; Slides can insert only {allowed}')
    return normalized


def _failure_code(exc: BaseException) -> str:
    """Summarize a Google/transport failure as a short, URL-free code."""
    status = getattr(getattr(exc, 'resp', None), 'status', None)
    return f'google_http_{status}' if status else type(exc).__name__


def _new_text_box_object_id() -> str:
    """Allocate a unique Slides object id for a createShape TEXT_BOX hint."""
    return f'tbox_{uuid.uuid4().hex[:16]}'


def _new_shape_object_id() -> str:
    """Allocate a unique Slides object id for a createShape hint with text."""
    return f'shape_{uuid.uuid4().hex[:16]}'


def _new_table_object_id() -> str:
    """Allocate a unique Slides object id for in-batch table formatting."""
    return f'table_{uuid.uuid4().hex[:16]}'


def _table_range(span: TableSpan) -> dict[str, Any]:
    """Convert a closed TableSpan to a Slides TableRange."""
    if span.start_row is None or span.end_row is None or span.start_col is None or span.end_col is None:
        raise ValueError('invalid_input:table span must be closed')
    return {
        'location': {'rowIndex': span.start_row, 'columnIndex': span.start_col},
        'rowSpan': span.end_row - span.start_row,
        'columnSpan': span.end_col - span.start_col,
    }


def _iter_span_cells(span: TableSpan, element: dict[str, Any] | None = None) -> list[dict[str, int]]:
    """Return cell locations in row-major order for a closed table span.

    With ``element`` (a live table page element), cells that hold no text run
    are dropped: Slides fails the whole batchUpdate when a text or paragraph
    style targets a cell with no text.
    """
    if span.start_row is None or span.end_row is None or span.start_col is None or span.end_col is None:
        raise ValueError('invalid_input:table span must be closed')
    return [
        {'rowIndex': row, 'columnIndex': col}
        for row in range(span.start_row, span.end_row)
        for col in range(span.start_col, span.end_col)
        if element is None or live_cell_text(element, row, col)
    ]


def _table_text_target_error(object_id: str) -> ValueError:
    """Build the uniform failure for a shape-text request aimed at a table.

    Slides rejects insertText/deleteText/style requests whose objectId is a
    table unless they carry a cellLocation, so name the cell-aware table tools
    instead of letting a raw Google 400 reach the agent.
    """
    return ValueError(
        f'invalid_input:{object_id} is a table; use write_table for cell text, '
        'format_table for cell styling, and read_table to read cells'
    )


def _find_table_element(presentation: dict[str, Any], object_id: str) -> dict[str, Any]:
    """Find a table page element by object id in a presentation resource."""
    for slide in presentation.get('slides') or []:
        for element in slide.get('pageElements') or []:
            if element.get('objectId') == object_id and isinstance(element.get('table'), dict):
                return cast(dict[str, Any], element)
    raise ValueError(f'table_not_found:{object_id}')


def _table_dimensions(element: dict[str, Any]) -> tuple[int, int]:
    """Read positive table row/column dimensions from a page element."""
    table = element.get('table') or {}
    rows = int(table.get('rows') or len(table.get('tableRows') or []))
    columns = int(table.get('columns') or 0)
    if rows < 1 or columns < 1:
        raise ValueError(f'invalid_input:table {element.get("objectId", "")!r} has invalid dimensions')
    return rows, columns


def _extract_table_cell_text(cell: dict[str, Any]) -> str:
    """Concatenate text runs from one table cell and trim Slides' terminal newline."""
    parts: list[str] = []
    for item in (cell.get('text') or {}).get('textElements') or []:
        content = (item.get('textRun') or {}).get('content') if isinstance(item, dict) else None
        if isinstance(content, str):
            parts.append(content)
    return ''.join(parts).rstrip('\n')


def _table_cell(element: dict[str, Any], row_index: int, column_index: int) -> dict[str, Any]:
    """Return one table cell dict or empty if the live table omits that cell."""
    rows = (element.get('table') or {}).get('tableRows') or []
    if row_index >= len(rows) or not isinstance(rows[row_index], dict):
        return {}
    cells = rows[row_index].get('tableCells') or []
    if column_index >= len(cells) or not isinstance(cells[column_index], dict):
        return {}
    return cast(dict[str, Any], cells[column_index])


def _normalize_include(include: list[str] | str | None) -> set[str]:
    """Coerce include flags from a list, comma-separated string, or None."""
    if include is None:
        return set()
    if isinstance(include, str):
        return {part.strip() for part in include.split(',') if part.strip()}
    return {str(part).strip() for part in include if str(part).strip()}


def _computed_size(element: dict[str, Any]) -> dict[str, Any] | None:
    """Return the positive scaled local box, not rotated/sheared page bounds."""
    size = element.get('size') or {}
    transform = element.get('transform') or {}
    width = size.get('width') or {}
    height = size.get('height') or {}
    width_magnitude = width.get('magnitude')
    height_magnitude = height.get('magnitude')
    scale_x = transform.get('scaleX', 1)
    scale_y = transform.get('scaleY', 1)
    numeric_values = (width_magnitude, height_magnitude, scale_x, scale_y)
    if any(
        not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
        for value in numeric_values
    ):
        return None
    return {
        'width': {
            'magnitude': width_magnitude * abs(scale_x),
            'unit': width.get('unit', 'EMU'),
        },
        'height': {
            'magnitude': height_magnitude * abs(scale_y),
            'unit': height.get('unit', 'EMU'),
        },
    }


def _placeholder_entries(page_elements: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Collect placeholders with raw geometry and a scaled local box when usable."""
    entries: list[dict[str, Any]] = []
    for element in page_elements or []:
        placeholder = (element.get('shape') or {}).get('placeholder') or {}
        ptype = placeholder.get('type')
        if not ptype:
            continue
        entry: dict[str, Any] = {
            'object_id': element.get('objectId', ''),
            'type': ptype,
        }
        if 'index' in placeholder:
            entry['index'] = placeholder['index']
        if element.get('size') is not None:
            entry['size'] = element['size']
        if element.get('transform') is not None:
            entry['transform'] = element['transform']
        computed_size = _computed_size(element)
        if computed_size is not None:
            entry['computed_size'] = computed_size
        entries.append(entry)
    return entries


def _extract_shape_text(shape: dict[str, Any]) -> str:
    """Concatenate textRun content from a shape's textElements."""
    text = shape.get('text') or {}
    parts: list[str] = []
    for item in text.get('textElements') or []:
        if not isinstance(item, dict):
            continue
        run = item.get('textRun') or {}
        content = run.get('content')
        if isinstance(content, str):
            parts.append(content)
    return ''.join(parts)


def _find_shape_text(presentation: dict[str, Any], object_id: str) -> str:
    """Find a shape by object id and return its concatenated text-run content.

    A table id is refused with the cell-aware pointer: a table holds text per
    cell, so neither reading it as shape text nor the writes that follow this
    read are valid without a cellLocation.
    """
    for slide in presentation.get('slides') or []:
        for element in slide.get('pageElements') or []:
            if element.get('objectId') != object_id:
                continue
            if isinstance(element.get('table'), dict):
                raise _table_text_target_error(object_id)
            if isinstance(element.get('shape'), dict):
                return _extract_shape_text(element['shape'])
    raise ValueError(f'shape_not_found:{object_id}')


def _find_line_element(presentation: dict[str, Any], object_id: str) -> dict[str, Any]:
    """Find a line by object id on slides, layouts, or masters, including nested groups."""
    for collection in ('slides', 'layouts', 'masters'):
        for page in presentation.get(collection) or []:
            for element in _iter_page_elements(page.get('pageElements')):
                if element.get('objectId') == object_id and isinstance(element.get('line'), dict):
                    return element
    raise ValueError(f'line_not_found:{object_id}')


def _find_page_element(presentation: dict[str, Any], object_id: str) -> dict[str, Any]:
    """Find any page element by id across slides, layouts, masters, and nested groups."""
    for collection in ('slides', 'layouts', 'masters'):
        for page in presentation.get(collection) or []:
            for element in _iter_page_elements(page.get('pageElements')):
                if element.get('objectId') == object_id:
                    return element
    raise ValueError(f'object_not_found:{object_id}')


def _iter_page_elements(elements: list[dict[str, Any]] | None) -> Iterator[dict[str, Any]]:
    """Yield page elements recursively through nested element-group children."""
    for element in elements or []:
        yield element
        group = element.get('elementGroup') or {}
        yield from _iter_page_elements(group.get('children'))


def _line_box_size(element: dict[str, Any]) -> tuple[float, float]:
    """Read a page element's declared width/height magnitudes (EMU, 0 when absent)."""
    size = element.get('size') or {}
    width = (size.get('width') or {}).get('magnitude') or 0
    height = (size.get('height') or {}).get('magnitude') or 0
    return float(width), float(height)


def _connection_summary(conn: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a LineConnection to snake_case keys for agent replies."""
    if not conn:
        return None
    return {
        'connected_object_id': conn.get('connectedObjectId', ''),
        'connection_site_index': conn.get('connectionSiteIndex'),
    }


def _normalize_page_element(element: dict[str, Any]) -> dict[str, Any]:
    """Build an inspect summary preserving raw geometry plus scaled local size."""
    eid = element.get('objectId', '')
    summary: dict[str, Any] = {'object_id': eid}
    if element.get('size') is not None:
        summary['size'] = element['size']
    if element.get('transform') is not None:
        summary['transform'] = element['transform']
    computed_size = _computed_size(element)
    if computed_size is not None:
        summary['computed_size'] = computed_size

    if 'image' in element:
        summary['type'] = 'image'
    elif 'sheetsChart' in element:
        summary['type'] = 'sheetsChart'
    elif 'line' in element:
        summary['type'] = 'line'
        line = element.get('line') or {}
        props = line.get('lineProperties') or {}
        line_out: dict[str, Any] = {}
        if line.get('lineType'):
            line_out['line_type'] = line['lineType']
        if line.get('lineCategory'):
            line_out['line_category'] = line['lineCategory']
        start = _connection_summary(props.get('startConnection'))
        end = _connection_summary(props.get('endConnection'))
        if start:
            line_out['start_connection'] = start
        if end:
            line_out['end_connection'] = end
        if props:
            line_out['properties'] = {
                k: props[k] for k in ('weight', 'dashStyle', 'startArrow', 'endArrow', 'lineFill') if k in props
            }
        summary['line'] = line_out
    elif 'elementGroup' in element:
        summary['type'] = 'group'
    elif 'table' in element:
        summary['type'] = 'table'
        table = element.get('table') or {}
        summary['rows'] = int(table.get('rows') or len(table.get('tableRows') or []))
        summary['cols'] = int(table.get('columns') or 0)
    elif 'shape' in element:
        summary['type'] = 'shape'
        shape = element.get('shape') or {}
        text = _extract_shape_text(shape)
        if text:
            summary['text'] = text
            summary['paragraphs'] = shape_text_payload(text)['paragraphs']
        placeholder = shape.get('placeholder') or {}
        if placeholder.get('type'):
            summary['placeholder'] = {
                'type': placeholder['type'],
                **({'index': placeholder['index']} if 'index' in placeholder else {}),
            }
        shape_props = shape.get('shapeProperties') or {}
        if shape_props.get('autofit'):
            summary['autofit'] = shape_props['autofit']
    else:
        summary['type'] = next(iter(k for k in element if k != 'objectId'), 'unknown')
    return summary


def _normalize_layout(layout: dict[str, Any]) -> dict[str, Any]:
    """Normalize one layouts[] entry to object_id, name, and placeholder details."""
    props = layout.get('layoutProperties') or {}
    return {
        'object_id': layout.get('objectId', ''),
        'name': props.get('name', ''),
        'placeholders': _placeholder_entries(layout.get('pageElements')),
    }


def _normalize_master(master: dict[str, Any], layouts: list[dict[str, Any]]) -> dict[str, Any]:
    """Normalize one masters[] entry and attach linked layout object ids."""
    master_id = master.get('objectId', '')
    props = master.get('masterProperties') or {}
    layout_ids = [
        layout.get('objectId', '')
        for layout in layouts
        if (layout.get('layoutProperties') or {}).get('masterObjectId') == master_id
    ]
    return {
        'object_id': master_id,
        'name': props.get('displayName', ''),
        'layout_ids': [lid for lid in layout_ids if lid],
    }


def _notes_body_element(slide: dict[str, Any]) -> dict[str, Any] | None:
    """Find the notes page's BODY placeholder element, the only plain-notes target.

    Assumes the caller fetched ``slideProperties.notesPage`` page elements with
    their shape placeholders; returns None when the slide has no notes page or
    no BODY placeholder on it.
    """
    notes_page = (slide.get('slideProperties') or {}).get('notesPage') or {}
    for element in notes_page.get('pageElements') or []:
        placeholder = (element.get('shape') or {}).get('placeholder') or {}
        if placeholder.get('type') == 'BODY':
            return cast(dict[str, Any], element)
    return None


def _notes_text(slide: dict[str, Any]) -> str:
    """Return a slide's plain speaker notes without Slides' terminal newline."""
    element = _notes_body_element(slide)
    if element is None:
        return ''
    return _extract_shape_text(element.get('shape') or {}).rstrip('\n')


def _normalize_slide_summary(slide: dict[str, Any], index: int) -> dict[str, Any]:
    """Build a compact slide summary used by get_presentation_state."""
    props = slide.get('slideProperties') or {}
    return {
        'object_id': slide.get('objectId', ''),
        'index': index,
        'layout_object_id': props.get('layoutObjectId', ''),
    }


def _collect_charts(slides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect embedded sheetsChart elements across all slides."""
    return filter_sheets_charts(slides)


class SlidesClient:  # pylint: disable=too-many-public-methods
    """Google Slides + Drive wrappers for the MCP tool layer."""

    def __init__(
        self,
        slides: Any | None = None,
        drive: Any | None = None,
        thumbnail_fetcher: Callable[..., bytes] | None = None,
        image_probe: Callable[[str], tuple[bool, str]] | None = None,
        probe_sleeper: Callable[[float], None] | None = None,
    ) -> None:
        """Optionally inject discovery clients, thumbnail fetcher, and image probe."""
        self._slides = slides
        self._drive = drive
        self._thumbnail_fetcher = thumbnail_fetcher or _fetch_thumbnail_png
        self._image_probe = image_probe or probe_public_image
        self._probe_sleeper = probe_sleeper or time.sleep

    @property
    def slides(self) -> Any:
        """Lazy Slides API presentations resource."""
        if self._slides is None:
            self._slides = get_slides_service()
        presentations = getattr(self._slides, 'presentations', None)
        # Discovery clients expose presentations(); tests may inject the resource.
        if callable(presentations):
            return presentations()  # pylint: disable=not-callable
        return self._slides

    @property
    def drive(self) -> Any:
        """Lazy Drive API discovery client."""
        if self._drive is None:
            self._drive = get_drive_service()
        return self._drive

    def get_presentation(self, presentation_id: str, fields: str | None = None) -> dict[str, Any]:
        """Raw presentations.get with optional field mask."""
        kwargs: dict[str, Any] = {'presentationId': presentation_id}
        if fields:
            kwargs['fields'] = fields
        return cast(dict[str, Any], self.slides.get(**kwargs).execute())

    def get_presentation_info(self, presentation_id: str) -> dict[str, Any]:
        """Return title, slide count, page size, and a masters summary."""
        result = self.get_presentation(
            presentation_id,
            fields='presentationId,title,pageSize,slides.objectId,masters(objectId,masterProperties)',
        )
        pid = result.get('presentationId', presentation_id)
        masters = [
            {
                'object_id': master.get('objectId', ''),
                'name': (master.get('masterProperties') or {}).get('displayName', ''),
            }
            for master in result.get('masters') or []
        ]
        return {
            'presentation_id': pid,
            'title': result.get('title', ''),
            'url': _presentation_url(pid),
            'slide_count': len(result.get('slides') or []),
            'page_size': result.get('pageSize') or {},
            'masters': masters,
        }

    def list_layouts(self, presentation_id: str) -> list[dict[str, Any]]:
        """List layouts with object_id, name, and placeholder geometry when present."""
        result = self.get_presentation(
            presentation_id,
            fields=('layouts(objectId,layoutProperties,' 'pageElements(objectId,size,transform,shape(placeholder)))'),
        )
        return [_normalize_layout(layout) for layout in result.get('layouts') or []]

    def list_masters(self, presentation_id: str) -> list[dict[str, Any]]:
        """List masters with display names and linked layout object ids."""
        result = self.get_presentation(
            presentation_id,
            fields=('masters(objectId,masterProperties),' 'layouts(objectId,layoutProperties(masterObjectId,name))'),
        )
        layouts = result.get('layouts') or []
        return [_normalize_master(master, layouts) for master in result.get('masters') or []]

    def get_slide(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Return one slide's enriched elements, placeholders, and speaker notes."""
        result = self.get_presentation(
            presentation_id,
            fields=(
                'slides(objectId,'
                'pageElements(objectId,size,transform,'
                'shape(placeholder,text,shapeProperties(autofit)),'
                'image,sheetsChart,line,elementGroup,table(rows,columns)),'
                'slideProperties(layoutObjectId,'
                'notesPage(objectId,pageElements(objectId,shape(placeholder,text)))))'
            ),
        )
        slide = next(
            (entry for entry in (result.get('slides') or []) if entry.get('objectId') == slide_id),
            None,
        )
        if slide is None:
            raise ValueError(f'slide_not_found:{slide_id}')
        elements = [_normalize_page_element(element) for element in slide.get('pageElements') or []]
        placeholders = _placeholder_entries(slide.get('pageElements'))
        props = slide.get('slideProperties') or {}
        notes_text = _notes_text(slide)
        return {
            'object_id': slide_id,
            'layout_object_id': props.get('layoutObjectId', ''),
            'elements': elements,
            'placeholders': placeholders,
            'notes': bool(notes_text.strip()),
            'notes_text': notes_text,
        }

    def get_shape_text(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Fetch a shape's live text and return code-point paragraph summaries.

        The mask also carries table presence so this one read can refuse a
        table id without a second type lookup.
        """
        result = self.get_presentation(
            presentation_id,
            fields='slides(pageElements(objectId,shape(text),table(rows)))',
        )
        return {**shape_text_payload(_find_shape_text(result, object_id)), 'object_id': object_id}

    def _notes_body(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Fetch one slide's notes BODY placeholder element.

        Notes are plain text only: the BODY placeholder that Slides templates
        ship on every notes page is the single read/write target. A slide
        without one is rejected as ``invalid_input`` rather than synthesizing a
        text box on the notes page.
        """
        result = self.get_presentation(presentation_id, fields=_NOTES_FIELDS)
        slide = next(
            (entry for entry in (result.get('slides') or []) if entry.get('objectId') == slide_id),
            None,
        )
        if slide is None:
            raise ValueError(f'slide_not_found:{slide_id}')
        element = _notes_body_element(slide)
        if element is None:
            raise ValueError(f'invalid_input:slide {slide_id} has no notes BODY placeholder')
        if not element.get('objectId'):
            raise ValueError(f'invalid_input:slide {slide_id} notes placeholder has no object id')
        return element

    def get_notes(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Read one slide's plain speaker notes text (empty string when unset)."""
        element = self._notes_body(presentation_id, slide_id)
        text = _extract_shape_text(element.get('shape') or {}).rstrip('\n')
        return {'slide_id': slide_id, 'notes_text': text}

    def set_notes(self, presentation_id: str, slide_id: str, text: str) -> dict[str, Any]:
        """Replace one slide's speaker notes with plain text (no notes formatting).

        Skips deleteText when the notes box holds no non-whitespace text, since
        Slides rejects deleting from an empty shape.
        """
        element = self._notes_body(presentation_id, slide_id)
        requests = build_set_shape_text(
            object_id=str(element['objectId']),
            text=text,
            clear_existing=_shape_has_text(element),
        )
        if requests:
            self.batch_update(presentation_id, requests)
        return {'slide_id': slide_id, 'notes_text': text}

    def clear_notes(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Delete all speaker notes text on one slide, keeping the placeholder."""
        return self.set_notes(presentation_id, slide_id, '')

    def get_thumbnail(
        self,
        presentation_id: str,
        page_object_id: str,
        thumbnail_size: str = '',
    ) -> dict[str, Any]:
        """Fetch bounded PNG bytes from a page thumbnail's temporary content URL.

        google-api-python-client flattens nested query objects with underscores
        (thumbnailProperties_thumbnailSize), not a nested dict.
        """
        kwargs: dict[str, Any] = {
            'presentationId': presentation_id,
            'pageObjectId': page_object_id,
            'thumbnailProperties_thumbnailSize': thumbnail_size or 'MEDIUM',
        }
        result = cast(
            dict[str, Any],
            self.slides.pages().getThumbnail(**kwargs).execute(),
        )
        content_url = str(result.get('contentUrl') or '')
        if not content_url:
            raise ValueError('thumbnail_unavailable:Slides did not return a content URL')
        content = self._thumbnail_fetcher(content_url, max_size_bytes=_THUMBNAIL_MAX_BYTES)
        if len(content) > _THUMBNAIL_MAX_BYTES:
            raise ValueError(f'thumbnail_too_large:thumbnail exceeds {_THUMBNAIL_MAX_BYTES} bytes')
        if not content.startswith(b'\x89PNG'):
            raise ValueError('thumbnail_invalid:thumbnail response is not PNG')
        out: dict[str, Any] = {
            'content': content,
            'media_type': 'image/png',
            'content_url': content_url,
        }
        if 'width' in result:
            out['width'] = result['width']
        if 'height' in result:
            out['height'] = result['height']
        return out

    def get_presentation_state(
        self,
        presentation_id: str,
        include: list[str] | str | None = None,
    ) -> dict[str, Any]:
        """Snapshot slide summaries; optionally include layouts, masters, charts."""
        wanted = _normalize_include(include)
        result = self.get_presentation(presentation_id)
        slides = result.get('slides') or []
        state: dict[str, Any] = {
            'presentation_id': result.get('presentationId', presentation_id),
            'title': result.get('title', ''),
            'slides': [_normalize_slide_summary(slide, index) for index, slide in enumerate(slides)],
        }
        if 'layouts' in wanted:
            state['layouts'] = [_normalize_layout(layout) for layout in result.get('layouts') or []]
        if 'masters' in wanted:
            layouts = result.get('layouts') or []
            state['masters'] = [_normalize_master(master, layouts) for master in result.get('masters') or []]
        if 'charts' in wanted:
            state['charts'] = _collect_charts(slides)
        return state

    def share_presentation(
        self,
        presentation_id: str,
        email: str | None = None,
        role: str = 'reader',
        make_public: bool = False,
    ) -> dict[str, Any]:
        """Share a presentation with someone or make it public via Drive ACL."""
        drive = self.drive

        if make_public:
            permission: dict[str, Any] = {'type': 'anyone', 'role': role}
        elif email:
            permission = {'type': 'user', 'role': role, 'emailAddress': email}
        else:
            raise ValueError('invalid_input:email or make_public=True is required')

        result = cast(
            dict[str, Any],
            drive.permissions()
            .create(
                fileId=presentation_id,
                body=permission,
                sendNotificationEmail=bool(email),
            )
            .execute(),
        )

        return {
            'permission_id': result.get('id', ''),
            'role': role,
            'type': 'public' if make_public else 'user',
            'email': email or 'anyone',
        }

    def batch_update(self, presentation_id: str, requests: list[dict[str, Any]]) -> dict[str, Any]:
        """Send pre-built request dicts in one presentations.batchUpdate call."""
        return cast(
            dict[str, Any],
            self.slides.batchUpdate(
                presentationId=presentation_id,
                body={'requests': requests},
            ).execute(),
        )

    def create_slide(
        self,
        presentation_id: str,
        layout_id: str = '',
        predefined_layout: str = '',
        insertion_index: int | None = None,
        object_id_hint: str = '',
    ) -> dict[str, Any]:
        """Insert a slide using layout_id (preferred) or predefined_layout."""
        request = build_create_slide(
            layout_id=layout_id,
            predefined_layout=predefined_layout,
            insertion_index=insertion_index,
            object_id_hint=object_id_hint,
        )
        result = self.batch_update(presentation_id, [request])
        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createSlide') or {}
        return {'object_id': created.get('objectId', object_id_hint)}

    def duplicate_slide(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Clone a slide in-deck via duplicateObject."""
        result = self.batch_update(presentation_id, [build_duplicate_slide(slide_id=slide_id)])
        replies = result.get('replies') or [{}]
        duplicated = (replies[0] or {}).get('duplicateObject') or {}
        return {'object_id': duplicated.get('objectId', '')}

    def delete_slide(self, presentation_id: str, slide_id: str) -> dict[str, Any]:
        """Remove a slide page via deleteObject."""
        self.batch_update(presentation_id, [build_delete_slide(slide_id=slide_id)])
        return {'object_id': slide_id}

    def move_slide(
        self,
        presentation_id: str,
        slide_id: str,
        insertion_index: int,
    ) -> dict[str, Any]:
        """Move one slide to insertion_index via updateSlidesPosition."""
        self.batch_update(
            presentation_id,
            [build_move_slide(slide_id=slide_id, insertion_index=insertion_index)],
        )
        return {'object_id': slide_id, 'insertion_index': insertion_index}

    def _slide_ids_in_presentation_order(
        self,
        presentation_id: str,
        slide_ids: list[str],
    ) -> list[str]:
        """Return ``slide_ids`` sorted into the deck's current order.

        Google's updateSlidesPosition requires the ID list in presentation
        order (the list selects a block to move; insertion_index is the
        destination). Unknown or duplicate IDs are rejected locally.
        """
        if len(slide_ids) != len(set(slide_ids)):
            raise ValueError('invalid_input:slide_ids must not contain duplicates')
        result = self.get_presentation(presentation_id, fields='slides.objectId')
        order = [str(slide.get('objectId') or '') for slide in result.get('slides') or [] if slide.get('objectId')]
        index = {sid: i for i, sid in enumerate(order)}
        missing = [sid for sid in slide_ids if sid not in index]
        if missing:
            raise ValueError('invalid_input:slide_ids not in presentation: ' + ', '.join(missing))
        return sorted(slide_ids, key=lambda sid: index[sid])

    def reorder_slides(
        self,
        presentation_id: str,
        slide_ids: list[str],
        insertion_index: int,
    ) -> dict[str, Any]:
        """Move the given slides as a block to insertion_index (current-order IDs)."""
        ordered = self._slide_ids_in_presentation_order(presentation_id, slide_ids)
        self.batch_update(
            presentation_id,
            [build_reorder_slides(slide_ids=ordered, insertion_index=insertion_index)],
        )
        return {'slide_ids': ordered, 'insertion_index': insertion_index}

    def list_placeholders(self, presentation_id: str, slide_id: str) -> list[dict[str, Any]]:
        """List placeholder object_id + type on one slide."""
        slide = self.get_slide(presentation_id, slide_id)
        return list(slide.get('placeholders') or [])

    def _resolve_placeholder(
        self,
        presentation_id: str,
        slide_id: str,
        *,
        placeholder_type: str = '',
        object_id: str = '',
    ) -> str:
        """Resolve a placeholder object id by type or explicit object_id.

        Assumes at most one of type/object_id is used for matching; object_id
        wins when both are provided. Raises ambiguous_placeholder when type
        matches more than one element, placeholder_not_found when none match.
        """
        placeholders = self.list_placeholders(presentation_id, slide_id)
        if object_id:
            if not any(ph.get('object_id') == object_id for ph in placeholders):
                raise ValueError(f'placeholder_not_found:{object_id}')
            return object_id
        if not placeholder_type:
            raise ValueError('invalid_input:placeholder_type or object_id is required')
        matches = [ph for ph in placeholders if ph.get('type') == placeholder_type]
        if not matches:
            raise ValueError(f'placeholder_not_found:{placeholder_type}')
        if len(matches) > 1:
            raise ValueError(f'ambiguous_placeholder:{placeholder_type}')
        return str(matches[0]['object_id'])

    def set_placeholder_text(
        self,
        presentation_id: str,
        slide_id: str,
        text: str,
        placeholder_type: str = '',
        object_id: str = '',
    ) -> dict[str, Any]:
        """Fill or clear a slide placeholder by type or object_id.

        Skips deleteText when the shape has no existing text so empty layout
        placeholders from createSlide do not fail the batchUpdate.
        """
        target_id = self._resolve_placeholder(
            presentation_id,
            slide_id,
            placeholder_type=placeholder_type,
            object_id=object_id,
        )
        result = self.get_presentation(
            presentation_id,
            fields='slides(objectId,pageElements(objectId,shape(placeholder,text)))',
        )
        slide = next(
            (entry for entry in (result.get('slides') or []) if entry.get('objectId') == slide_id),
            None,
        )
        if slide is None:
            raise ValueError(f'slide_not_found:{slide_id}')
        raw_element = next(
            (el for el in (slide.get('pageElements') or []) if el.get('objectId') == target_id),
            None,
        )
        clear_existing = _shape_has_text(raw_element) if raw_element else False
        # Clearing an already-empty shape is a no-op (avoid deleteText 400).
        if not text and not clear_existing:
            return {'object_id': target_id, 'text': text}
        requests = build_set_placeholder_text(
            object_id=target_id,
            text=text,
            clear_existing=clear_existing,
        )
        if requests:
            self.batch_update(presentation_id, requests)
        return {'object_id': target_id, 'text': text}

    def apply_ops(self, presentation_id: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
        """Compose typed ops into API requests and send one batchUpdate.

        Empty/unknown ops, generic transforms targeting lines, and shape-text
        ops targeting tables are rejected before mutation. Endpoint-derived
        ``move_line`` remains a trusted path.
        """
        if not ops:
            raise ValueError('invalid_input:ops must be a non-empty list')
        transform_object_ids: list[str] = []
        set_element_box_object_ids: list[str] = []
        shape_text_object_ids: list[str] = []
        unread_shape_text_object_ids: list[str] = []
        created_element_ids: set[str] = set()
        created_line_ids: set[str] = set()
        created_table_ids: set[str] = set()
        for index, entry in enumerate(ops):
            if not isinstance(entry, dict):
                raise ValueError(f'invalid_input:ops[{index}] must be an object')
            op_name = str(entry.get('op') or entry.get('type') or '')
            if op_name in _ELEMENT_CREATE_OPS:
                created_object_id = entry.get('object_id')
                if isinstance(created_object_id, str) and created_object_id:
                    created_element_ids.add(created_object_id)
                    if op_name == 'create_line':
                        created_line_ids.add(created_object_id)
                    if op_name == 'create_table':
                        created_table_ids.add(created_object_id)
            if op_name in _SHAPE_TEXT_OPS:
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                shape_text_object_ids.append(object_id)
                # Ops that read live shape text below are refused by that read;
                # only the rest need a type lookup of their own.
                skips_live_read = op_name in _UNREAD_SHAPE_TEXT_OPS or (
                    op_name == 'set_shape_text' and not bool(entry.get('clear_existing', True))
                )
                if skips_live_read:
                    unread_shape_text_object_ids.append(object_id)
            if op_name == 'update_page_element_transform':
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                transform_object_ids.append(object_id)
            if op_name == 'set_element_box':
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                set_element_box_object_ids.append(object_id)
        for object_id in transform_object_ids:
            if object_id in created_line_ids:
                raise ValueError(
                    f'invalid_input:update_page_element_transform cannot target line {object_id}; '
                    'use move_line with absolute endpoints'
                )
        for object_id in set_element_box_object_ids:
            if object_id in created_line_ids:
                raise ValueError(
                    f'invalid_input:set_element_box cannot target line {object_id}; '
                    'use move_line with absolute endpoints'
                )
        for object_id in shape_text_object_ids:
            # A table created earlier in this batch cannot be read from Slides yet.
            if object_id in created_table_ids:
                raise _table_text_target_error(object_id)
        self.reject_table_text_targets(
            presentation_id,
            [object_id for object_id in unread_shape_text_object_ids if object_id not in created_element_ids],
        )
        self.reject_line_transforms(presentation_id, transform_object_ids)

        requests: list[dict[str, Any]] = []
        # Track shapes created earlier in this same batch because they cannot be
        # read from Slides until batchUpdate executes.
        created_shape_has_text: dict[str, bool] = {}
        for index, entry in enumerate(ops):
            resolved_entry = dict(entry)
            op_name = str(entry.get('op') or entry.get('type') or '')
            if op_name in {'update_text_style', 'update_paragraph_style', 'replace_shape_text'}:
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                live_text = self.get_shape_text(presentation_id, object_id)['text']
                resolved_entry['text_range'] = resolve_text_range(live_text, entry.get('range'))
            if op_name == 'move_line':
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                # The transform scale is relative to the line's live size, so read it first.
                width, height = _line_box_size(self._free_line_element(presentation_id, object_id))
                resolved_entry['current_width_emu'] = width
                resolved_entry['current_height_emu'] = height
            if op_name == 'set_element_box':
                object_id = str(entry['object_id'])
                width, height = _line_box_size(self._box_element(presentation_id, object_id))
                resolved_entry['current_width_emu'] = width
                resolved_entry['current_height_emu'] = height
            if op_name == 'create_shape':
                text = str(entry.get('text') or '')
                hint = str(entry.get('object_id') or (_new_shape_object_id() if text else ''))
                resolved_entry['object_id'] = hint
            if op_name == 'create_table':
                hint = str(entry.get('object_id') or _new_table_object_id())
                resolved_entry['object_id'] = hint
            if op_name == 'set_shape_text':
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                if bool(entry.get('clear_existing', True)):
                    clear_existing = created_shape_has_text.get(object_id)
                    if clear_existing is None:
                        clear_existing = bool(self.get_shape_text(presentation_id, object_id)['text'])
                    resolved_entry['clear_existing'] = clear_existing
            if op_name in {'write_table', 'format_table', 'merge_cells', 'unmerge_cells'}:
                object_id = entry.get('object_id')
                if not isinstance(object_id, str) or not object_id:
                    raise ValueError(f'invalid_input:ops[{index}] op={op_name} missing required field: object_id')
                table_element = _find_table_element(self.get_presentation(presentation_id), object_id)
                rows, columns = _table_dimensions(table_element)
                resolved_entry['table_rows'] = rows
                resolved_entry['table_columns'] = columns
                resolved_entry['table_element'] = table_element
            requests.extend(build_op_requests(resolved_entry, index=index))
            if op_name == 'create_shape' and resolved_entry['object_id']:
                created_shape_has_text[str(resolved_entry['object_id'])] = bool(resolved_entry.get('text'))
            if op_name == 'set_shape_text':
                object_id = str(resolved_entry['object_id'])
                text = str(resolved_entry.get('text') or '')
                if bool(resolved_entry.get('clear_existing', True)):
                    created_shape_has_text[object_id] = bool(text)
                elif text:
                    created_shape_has_text[object_id] = True
        if not requests:
            return {'success': True, 'request_count': 0, 'replies': []}
        result = self.batch_update(presentation_id, requests)
        return {
            'success': True,
            'request_count': len(requests),
            'replies': result.get('replies', []),
        }

    def create_shape(
        self,
        presentation_id: str,
        page_id: str,
        shape_type: str,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
        object_id: str = '',
        text: str = '',
    ) -> dict[str, Any]:
        """Create a shape on a slide; optionally insert text in the same batch.

        When ``text`` is non-empty and ``object_id`` is empty, a unique client
        hint id is generated so insertText can reference the new shape in-batch.
        """
        hint = object_id or (_new_shape_object_id() if text else '')
        requests = build_create_shape_requests(
            page_id=page_id,
            shape_type=shape_type,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=hint,
            text=text,
        )
        result = self.batch_update(presentation_id, requests)
        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createShape') or {}
        return {'object_id': created.get('objectId', hint)}

    def set_shape_text(
        self,
        presentation_id: str,
        object_id: str,
        text: str,
        clear_existing: bool = True,
    ) -> dict[str, Any]:
        """Replace or clear text, skipping deleteText for an empty shape."""
        if clear_existing:
            # This read also refuses table ids, so no extra type lookup is needed.
            clear_existing = bool(self.get_shape_text(presentation_id, object_id)['text'])
        else:
            self.reject_table_text_targets(presentation_id, [object_id])
        requests = build_set_shape_text(
            object_id=object_id,
            text=text,
            clear_existing=clear_existing,
        )
        if requests:
            self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'text': text}

    def replace_shape_text(
        self,
        presentation_id: str,
        object_id: str,
        text: str,
        range_obj: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Replace one required helper range after resolving against live shape text."""
        live_text = self.get_shape_text(presentation_id, object_id)['text']
        text_range = resolve_text_range(live_text, range_obj)
        requests = build_replace_shape_text(object_id=object_id, text=text, text_range=text_range)
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'text': text}

    def set_paragraph_style(
        self,
        presentation_id: str,
        object_id: str,
        style: dict[str, Any],
        fields: str = '',
        range_obj: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve and update paragraph style on a shape's live text."""
        live_text = self.get_shape_text(presentation_id, object_id)['text']
        request = build_update_paragraph_style(
            object_id=object_id,
            style=style,
            fields=fields,
            text_range=resolve_text_range(live_text, range_obj),
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def create_paragraph_bullets(
        self,
        presentation_id: str,
        object_id: str,
        bullet_preset: str,
        text_range: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply a bullet preset to a shape's text range."""
        self.reject_table_text_targets(presentation_id, [object_id])
        request = build_create_paragraph_bullets(
            object_id=object_id,
            bullet_preset=bullet_preset,
            text_range=text_range,
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def delete_paragraph_bullets(
        self,
        presentation_id: str,
        object_id: str,
        text_range: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Remove bullets from a shape's text range."""
        self.reject_table_text_targets(presentation_id, [object_id])
        request = build_delete_paragraph_bullets(
            object_id=object_id,
            text_range=text_range,
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def create_line(
        self,
        presentation_id: str,
        page_id: str,
        x1_emu: float | int,
        y1_emu: float | int,
        x2_emu: float | int,
        y2_emu: float | int,
        category: str = 'STRAIGHT',
        object_id: str = '',
    ) -> dict[str, Any]:
        """Create a line from page-relative EMU endpoints; identical points are invalid."""
        request = build_create_line(
            page_id=page_id,
            x1_emu=x1_emu,
            y1_emu=y1_emu,
            x2_emu=x2_emu,
            y2_emu=y2_emu,
            category=category,
            object_id=object_id,
        )
        result = self.batch_update(presentation_id, [request])
        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createLine') or {}
        return {'object_id': created.get('objectId', object_id)}

    def set_line_properties(
        self,
        presentation_id: str,
        object_id: str,
        line_properties: dict[str, Any],
        fields: str = '',
    ) -> dict[str, Any]:
        """Update line style, arrows, and start/end connections."""
        request = build_update_line_properties(
            object_id=object_id,
            line_properties=line_properties,
            fields=fields,
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def set_line_category(
        self,
        presentation_id: str,
        object_id: str,
        line_category: str,
    ) -> dict[str, Any]:
        """Change a line's category (STRAIGHT / BENT / CURVED)."""
        request = build_update_line_category(object_id=object_id, line_category=line_category)
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id, 'line_category': line_category}

    def reroute_line(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Reroute a connector to the nearest connection sites."""
        self.batch_update(presentation_id, [build_reroute_line(object_id=object_id)])
        return {'object_id': object_id}

    def _free_line_element(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Fetch a line element, refusing connectors that must not be moved by endpoint.

        A connected line is routed by Slides from its connection sites, so an
        absolute transform would be discarded on the next reroute; the caller
        is sent to set_line_properties instead.
        """
        result = self.get_presentation(presentation_id, fields=_LINE_FIELDS)
        element = _find_line_element(result, object_id)
        properties = (element.get('line') or {}).get('lineProperties') or {}
        if properties.get('startConnection') or properties.get('endConnection'):
            raise ValueError(
                f'invalid_input:line {object_id} is a connector; '
                'move the connected shapes or use set_line_properties to change its connections'
            )
        return element

    def move_line(
        self,
        presentation_id: str,
        object_id: str,
        x1_emu: float | int,
        y1_emu: float | int,
        x2_emu: float | int,
        y2_emu: float | int,
    ) -> dict[str, Any]:
        """Move/resize a free line so it spans two page-relative EMU endpoints."""
        element = self._free_line_element(presentation_id, object_id)
        width, height = _line_box_size(element)
        request = build_move_line(
            object_id=object_id,
            x1_emu=x1_emu,
            y1_emu=y1_emu,
            x2_emu=x2_emu,
            y2_emu=y2_emu,
            current_width_emu=width,
            current_height_emu=height,
        )
        self.batch_update(presentation_id, [request])
        return {
            'object_id': object_id,
            'x1_emu': x1_emu,
            'y1_emu': y1_emu,
            'x2_emu': x2_emu,
            'y2_emu': y2_emu,
        }

    def update_page_element_transform(
        self,
        presentation_id: str,
        object_id: str,
        transform: dict[str, Any],
        apply_mode: str = 'ABSOLUTE',
    ) -> dict[str, Any]:
        """Transform a non-line element after one focused type preflight."""
        self.reject_line_transforms(presentation_id, [object_id])
        request = build_update_page_element_transform(
            object_id=object_id,
            transform=transform,
            apply_mode=apply_mode,
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def _box_element(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Fetch one box-resizable element and refuse lines before mutation."""
        result = self.get_presentation(presentation_id, fields=_ELEMENT_BOX_FIELDS)
        element = _find_page_element(result, object_id)
        if isinstance(element.get('line'), dict):
            raise ValueError(
                f'invalid_input:set_element_box cannot target line {object_id}; '
                'use move_line with absolute endpoints'
            )
        return element

    def set_element_box(
        self,
        presentation_id: str,
        object_id: str,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
    ) -> dict[str, Any]:
        """Set a non-line element's requested position and scaled local box in EMU."""
        width, height = _line_box_size(self._box_element(presentation_id, object_id))
        request = build_set_element_box(
            object_id=object_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            current_width_emu=width,
            current_height_emu=height,
        )
        self.batch_update(presentation_id, [request])
        return {
            'object_id': object_id,
            'width_emu': width_emu,
            'height_emu': height_emu,
            'translate_x_emu': translate_x_emu,
            'translate_y_emu': translate_y_emu,
            'computed_size': {
                'width': {'magnitude': width_emu, 'unit': 'EMU'},
                'height': {'magnitude': height_emu, 'unit': 'EMU'},
            },
        }

    def reject_table_text_targets(self, presentation_id: str, object_ids: list[str]) -> None:
        """Refuse shape-text writes aimed at table ids using one bounded read.

        Only paths that do not already read live shape text need this: that
        read refuses tables on its own. Missing ids are left to the mutation
        API so its established not-found behavior is preserved.
        """
        wanted = {object_id for object_id in object_ids if object_id}
        if not wanted:
            return
        result = self.get_presentation(presentation_id, fields=_TABLE_TEXT_TARGET_FIELDS)
        for slide in result.get('slides') or []:
            for element in slide.get('pageElements') or []:
                if element.get('objectId') in wanted and isinstance(element.get('table'), dict):
                    raise _table_text_target_error(str(element['objectId']))

    def reject_line_transforms(self, presentation_id: str, object_ids: list[str]) -> None:
        """Reject public generic transforms for lines using one bounded type read.

        Missing ids are left to the mutation API so its established not-found
        behavior is preserved.
        """
        wanted = set(object_ids)
        if not wanted:
            return
        result = self.get_presentation(presentation_id, fields=_PAGE_ELEMENT_TYPE_FIELDS)
        for collection in ('slides', 'layouts', 'masters'):
            for page in result.get(collection) or []:
                for element in _iter_page_elements(page.get('pageElements')):
                    object_id = element.get('objectId')
                    if object_id in wanted and isinstance(element.get('line'), dict):
                        raise ValueError(
                            f'invalid_input:update_page_element_transform cannot target line {object_id}; '
                            'use move_line with absolute endpoints'
                        )

    def update_page_elements_z_order(
        self,
        presentation_id: str,
        object_ids: list[str],
        operation: str,
    ) -> dict[str, Any]:
        """Change stacking order for one or more page elements."""
        request = build_update_page_elements_z_order(object_ids=object_ids, operation=operation)
        self.batch_update(presentation_id, [request])
        return {'object_ids': list(object_ids), 'operation': operation}

    def duplicate_object(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Clone a page element via duplicateObject."""
        result = self.batch_update(presentation_id, [build_duplicate_object(object_id=object_id)])
        replies = result.get('replies') or [{}]
        duplicated = (replies[0] or {}).get('duplicateObject') or {}
        return {'object_id': duplicated.get('objectId', '')}

    def group_objects(
        self,
        presentation_id: str,
        object_ids: list[str],
        group_object_id: str = '',
    ) -> dict[str, Any]:
        """Group page elements; return the group object id when available."""
        request = build_group_objects(object_ids=object_ids, group_object_id=group_object_id)
        result = self.batch_update(presentation_id, [request])
        replies = result.get('replies') or [{}]
        grouped = (replies[0] or {}).get('groupObjects') or {}
        return {'object_id': grouped.get('objectId', group_object_id)}

    def ungroup_objects(self, presentation_id: str, object_ids: list[str]) -> dict[str, Any]:
        """Ungroup one or more group object ids."""
        self.batch_update(presentation_id, [build_ungroup_objects(object_ids=object_ids)])
        return {'object_ids': list(object_ids)}

    def create_table(
        self,
        presentation_id: str,
        page_id: str,
        rows: int,
        columns: int,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
        object_id: str = '',
        number_columns: str = '',
        outer_border: bool = False,
        values: list[list[Any]] | str | None = None,
    ) -> dict[str, Any]:
        """Create a table and apply Circuit typography, header, and border defaults.

        Defaults only style cells that ``values`` fills in this same batch; see
        ``build_create_table_requests`` for why empty cells cannot be styled.
        """
        hint = object_id or _new_table_object_id()
        requests = build_create_table_requests(
            page_id=page_id,
            rows=rows,
            columns=columns,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=hint,
            number_columns=number_columns,
            outer_border=outer_border,
            values=values,
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': hint}

    def read_table(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Read table cell strings, dimensions, and merged top-left A1 spans."""
        element = _find_table_element(self.get_presentation(presentation_id), object_id)
        rows, columns = _table_dimensions(element)
        values = [['' for _ in range(columns)] for _ in range(rows)]
        merges: list[str] = []
        table_rows = (element.get('table') or {}).get('tableRows') or []
        for row_index, table_row in enumerate(table_rows[:rows]):
            column_index = 0
            for cell in table_row.get('tableCells') or []:
                if column_index >= columns:
                    break
                values[row_index][column_index] = _extract_table_cell_text(cell)
                row_span = int(cell.get('rowSpan') or 1)
                column_span = int(cell.get('columnSpan') or 1)
                if row_span > 1 or column_span > 1:
                    merge = TableSpan(
                        start_row=row_index,
                        end_row=min(rows, row_index + row_span),
                        start_col=column_index,
                        end_col=min(columns, column_index + column_span),
                    )
                    merges.append(format_table_a1(merge))
                column_index += column_span
        return {
            'object_id': object_id,
            'rows': rows,
            'cols': columns,
            'values': values,
            'merges': merges,
        }

    def write_table(
        self,
        presentation_id: str,
        object_id: str,
        range: str,
        values: list[list[Any]] | str,
    ) -> dict[str, Any]:
        """Replace table cell text from an A1 origin/range after bounds validation."""
        if not range:
            raise ValueError('invalid_input:range is required')
        values = coerce_table_values(values)
        element = _find_table_element(self.get_presentation(presentation_id), object_id)
        rows, columns = _table_dimensions(element)
        span = clip_span(parse_table_a1(range), rows, columns)
        cells = offset_values(span, values, rows=rows, cols=columns)
        requests: list[dict[str, Any]] = []
        for row_index, column_index, value in cells:
            location = {'rowIndex': row_index, 'columnIndex': column_index}
            cell = _table_cell(element, row_index, column_index)
            if _extract_table_cell_text(cell).strip():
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
        if requests:
            self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range, 'updated_cells': len(cells)}

    def format_table(
        self,
        presentation_id: str,
        object_id: str,
        range: str,
        text: dict[str, Any] | None = None,
        fill: str = '',
        alignment: str = '',
        borders: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Format a table A1 range with text, fill, alignment, and border options."""
        if not range:
            raise ValueError('invalid_input:range is required')
        element = _find_table_element(self.get_presentation(presentation_id), object_id)
        rows, columns = _table_dimensions(element)
        span = clip_span(parse_table_a1(range), rows, columns)
        requests: list[dict[str, Any]] = []
        if fill:
            requests.append(
                build_update_table_cell_properties(
                    object_id=object_id,
                    table_range=_table_range(span),
                    table_cell_properties={
                        'tableCellBackgroundFill': {'solidFill': {'color': fill}},
                    },
                    fields='tableCellBackgroundFill.solidFill.color',
                )
            )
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
                fields = ','.join(style.keys())
                for location in _iter_span_cells(span, element):
                    requests.append(
                        build_update_text_style(
                            object_id=object_id,
                            style=style,
                            fields=fields,
                            cell_location=location,
                        )
                    )
        if alignment:
            alignments = {
                'LEFT': 'START',
                'CENTER': 'CENTER',
                'RIGHT': 'END',
                'JUSTIFIED': 'JUSTIFIED',
            }
            normalized_alignment = alignments.get(alignment.upper())
            if normalized_alignment is None:
                raise ValueError(f'invalid_input:unsupported table alignment {alignment!r}')
            for location in _iter_span_cells(span, element):
                requests.append(
                    build_update_paragraph_style(
                        object_id=object_id,
                        style={'alignment': normalized_alignment},
                        fields='alignment',
                        cell_location=location,
                    )
                )
        border_positions = {
            'top': 'TOP',
            'bottom': 'BOTTOM',
            'left': 'LEFT',
            'right': 'RIGHT',
            'inner_horizontal': 'INNER_HORIZONTAL',
            'inner_vertical': 'INNER_VERTICAL',
        }
        for name, spec in (borders or {}).items():
            position = border_positions.get(name)
            if position is None:
                raise ValueError(f'invalid_input:unsupported table border {name!r}')
            properties: dict[str, Any]
            if spec is False:
                properties = {'tableBorderFill': {'propertyState': 'NOT_RENDERED'}}
                fields = 'tableBorderFill.propertyState'
            elif isinstance(spec, dict):
                if not spec.get('color'):
                    raise ValueError(f'invalid_input:border {name!r} requires color')
                properties = {
                    'tableBorderFill': {'solidFill': {'color': spec['color']}},
                }
                fields = 'tableBorderFill.solidFill.color'
                if spec.get('weight_pt') is not None:
                    properties['weight'] = {'magnitude': spec['weight_pt'], 'unit': 'PT'}
                    fields += ',weight'
            else:
                raise ValueError(f'invalid_input:border {name!r} must be an object or false')
            requests.append(
                build_update_table_border_properties(
                    object_id=object_id,
                    table_range=_table_range(span),
                    border_position=position,
                    table_border_properties=properties,
                    fields=fields,
                )
            )
        if requests:
            self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range, 'request_count': len(requests)}

    def insert_table_rows(
        self,
        presentation_id: str,
        object_id: str,
        at: str,
        count: int,
        below: bool = True,
    ) -> dict[str, Any]:
        """Insert rows above or below one A1 row location."""
        requests = build_op_requests(
            {
                'op': 'insert_table_rows',
                'object_id': object_id,
                'at': at,
                'count': count,
                'below': below,
            }
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'at': at, 'inserted_rows': count}

    def insert_table_columns(
        self,
        presentation_id: str,
        object_id: str,
        at: str,
        count: int,
        right: bool = True,
    ) -> dict[str, Any]:
        """Insert columns to the left or right of an A1 column span."""
        requests = build_op_requests(
            {
                'op': 'insert_table_columns',
                'object_id': object_id,
                'at': at,
                'count': count,
                'right': right,
            }
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'at': at, 'inserted_columns': count}

    def delete_table_rows(self, presentation_id: str, object_id: str, range: str) -> dict[str, Any]:
        """Delete an A1 row span from bottom to top to preserve indices."""
        requests = build_op_requests({'op': 'delete_table_rows', 'object_id': object_id, 'range': range})
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range, 'deleted_rows': len(requests)}

    def delete_table_columns(self, presentation_id: str, object_id: str, range: str) -> dict[str, Any]:
        """Delete an A1 column span from right to left to preserve indices."""
        requests = build_op_requests({'op': 'delete_table_columns', 'object_id': object_id, 'range': range})
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range, 'deleted_columns': len(requests)}

    def merge_cells(self, presentation_id: str, object_id: str, range: str) -> dict[str, Any]:
        """Merge all table cells in an A1 range clipped to the live table."""
        element = _find_table_element(self.get_presentation(presentation_id), object_id)
        rows, columns = _table_dimensions(element)
        requests = build_op_requests(
            {
                'op': 'merge_cells',
                'object_id': object_id,
                'range': range,
                'table_rows': rows,
                'table_columns': columns,
            }
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range}

    def unmerge_cells(self, presentation_id: str, object_id: str, range: str) -> dict[str, Any]:
        """Unmerge table cells intersecting an A1 range clipped to the live table."""
        element = _find_table_element(self.get_presentation(presentation_id), object_id)
        rows, columns = _table_dimensions(element)
        requests = build_op_requests(
            {
                'op': 'unmerge_cells',
                'object_id': object_id,
                'range': range,
                'table_rows': rows,
                'table_columns': columns,
            }
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'range': range}

    def set_table_row_column_size(
        self,
        presentation_id: str,
        object_id: str,
        rows: str = '',
        height_emu: float | int | None = None,
        columns: str = '',
        width_emu: float | int | None = None,
    ) -> dict[str, Any]:
        """Set row heights or column widths, requiring exactly one sizing mode."""
        requests = build_op_requests(
            {
                'op': 'set_table_row_column_size',
                'object_id': object_id,
                'rows': rows,
                'height_emu': height_emu,
                'columns': columns,
                'width_emu': width_emu,
            }
        )
        self.batch_update(presentation_id, requests)
        return {'object_id': object_id, 'rows': rows, 'columns': columns}

    def create_text_box(
        self,
        presentation_id: str,
        page_id: str,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
        object_id: str = '',
        text: str = '',
    ) -> dict[str, Any]:
        """Create a TEXT_BOX; optionally insert text in the same batchUpdate.

        When ``text`` is non-empty and ``object_id`` is empty, a unique client
        hint id is generated so insertText can reference the new shape in-batch
        without colliding with other boxes on the same slide.
        """
        hint = object_id or (_new_text_box_object_id() if text else '')
        requests: list[dict[str, Any]] = [
            build_create_text_box(
                page_id=page_id,
                width_emu=width_emu,
                height_emu=height_emu,
                translate_x_emu=translate_x_emu,
                translate_y_emu=translate_y_emu,
                object_id=hint,
            )
        ]
        if text:
            requests.append(build_insert_text(object_id=hint, text=text))
        result = self.batch_update(presentation_id, requests)
        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createShape') or {}
        return {'object_id': created.get('objectId', hint)}

    def set_text_style(
        self,
        presentation_id: str,
        object_id: str,
        style: dict[str, Any],
        fields: str = '',
        range_obj: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve and update text style on a shape's live text."""
        live_text = self.get_shape_text(presentation_id, object_id)['text']
        request = build_update_text_style(
            object_id=object_id,
            style=style,
            fields=fields,
            text_range=resolve_text_range(live_text, range_obj),
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def set_shape_properties(
        self,
        presentation_id: str,
        object_id: str,
        shape_properties: dict[str, Any],
        fields: str = '',
    ) -> dict[str, Any]:
        """Update shape fill/outline properties; hex colors normalize."""
        request = build_update_shape_properties(
            object_id=object_id,
            shape_properties=shape_properties,
            fields=fields,
        )
        self.batch_update(presentation_id, [request])
        return {'object_id': object_id}

    def create_image(
        self,
        presentation_id: str,
        page_id: str,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
        url: str = '',
        drive_file_id: str = '',
        image_base64: str = '',
        object_id: str = '',
        mime_type: str = 'image/png',
        revoke_public_after: bool = True,
        delete_staging_after: bool = True,
        destination_folder_id: str = '',
    ) -> dict[str, Any]:
        """Insert an image from exactly one of url, drive_file_id, or image_base64.

        Slides fetches the image URL itself, anonymously, so Drive/base64 paths
        must hand it a URL that needs no credentials. A Drive file that is
        already readable by link is used as-is; otherwise a temporary
        anyone/reader ACL is granted and revoked after the insert by default.
        Slides stores its own copy of the bytes, so revoking does not affect the
        deck.

        A ``drive_file_id`` is checked against Drive metadata before anything is
        shared, so pointing this at a non-image (a deck, a spreadsheet) cannot
        briefly expose it. Drive renders previews for those under the same image
        URL, so the check is what distinguishes them.

        Base64 staging must land in ``destination_folder_id`` (a Shared Drive
        folder the SA can write); My Drive has no service-account quota. On
        insert failure an ACL granted here is always revoked and a staging file
        created here is always removed.
        """
        sources = [bool(url), bool(drive_file_id), bool(image_base64)]
        if sum(sources) != 1:
            raise ValueError('invalid_input:exactly one of url, drive_file_id, or image_base64 is required')

        staged_id = ''
        permission_id = ''
        fetch_url = url
        fetch_source = ''
        used_drive = False
        acl_file_id = ''
        if drive_file_id:
            # Both checks run before any Drive mutation: a bad id must not reach
            # a URL, and a non-image must not be made public even briefly.
            drive_file_id = validate_drive_file_id(drive_file_id)
            self._require_insertable_image(drive_file_id)

        try:
            if image_base64:
                folder = destination_folder_id.strip()
                if not folder:
                    raise ValueError(
                        'invalid_input:destination_folder_id is required for image_base64 '
                        '(Shared Drive folder; service accounts have no My Drive quota)'
                    )
                staged_id = self._upload_image_base64(
                    image_base64,
                    mime_type=require_insertable_mime_type(mime_type or 'image/png'),
                    destination_folder_id=folder,
                )

            def image_request(resolved_url: str) -> dict[str, Any]:
                """Build the createImage request once a fetch URL is resolved."""
                return build_create_image(
                    page_id=page_id,
                    url=resolved_url,
                    width_emu=width_emu,
                    height_emu=height_emu,
                    translate_x_emu=translate_x_emu,
                    translate_y_emu=translate_y_emu,
                    object_id=object_id,
                )

            source_file_id = drive_file_id or staged_id
            if source_file_id:
                acl_file_id = source_file_id
                used_drive = True
                result, fetch_url, fetch_source, permission_id = self._insert_drive_image(
                    source_file_id,
                    presentation_id=presentation_id,
                    make_request=image_request,
                )
            else:
                result = self.batch_update(presentation_id, [image_request(fetch_url)])
        except Exception:
            # Staging created here is always removed; an ACL granted for the
            # insert is revoked by _insert_drive_image, which owns it. Cleanup is
            # best-effort so it cannot replace the actionable failure, but a file
            # left behind is logged because the reply cannot report it.
            if staged_id and not self._remove_staging_file(staged_id)[0]:
                _log.error(
                    'slides staging file %s could not be removed after a failed insert; delete it manually',
                    staged_id,
                )
            raise

        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createImage') or {}
        out: dict[str, Any] = {'object_id': created.get('objectId', object_id)}
        if staged_id:
            out['drive_file_id'] = staged_id
        if used_drive:
            out['fetch_source'] = fetch_source
            out['fetch_url'] = fetch_url
        if used_drive and permission_id:
            out['temporary_public_acl'] = True

        # The image is already in the deck, so cleanup must not fail the call.
        # Any failure is reported instead, since it leaves the file public or
        # leaves staging behind for someone to clean up.
        if revoke_public_after and permission_id and acl_file_id:
            try:
                self._revoke_drive_permission(acl_file_id, permission_id)
                out['temporary_public_acl'] = False
            except Exception as exc:  # pylint: disable=broad-except
                out['acl_revoke_failed'] = True
                out['acl_revoke_error'] = _failure_code(exc)
        if delete_staging_after and staged_id:
            removed, detail = self._remove_staging_file(staged_id)
            if removed:
                out.pop('drive_file_id', None)
                if detail:
                    # Trashed rather than deleted, so the id is still reachable.
                    out['drive_file_id'] = staged_id
                    out['staging_trashed'] = True
            else:
                out['staging_delete_failed'] = True
                out['staging_delete_error'] = detail
        return out

    def _insert_drive_image(
        self,
        file_id: str,
        *,
        presentation_id: str,
        make_request: Callable[[str], dict[str, Any]],
    ) -> tuple[dict[str, Any], str, str, str]:
        """Insert a Drive-backed image, sharing the file only if it has to.

        Returns ``(result, fetch_url, fetch_source, permission_id)``. Owns any
        ACL it grants: on failure the grant is revoked here, so the permission
        id never has to survive an exception.
        """
        fetch_url, fetch_source = self._unshared_fetch_url(file_id)
        permission_id = ''
        try:
            if not fetch_url:
                # Nothing readable without sharing. The permission id is assigned
                # before verification so every later failure can revoke it.
                permission_id = self._grant_public_read(file_id)
                fetch_url = self._verified_fetch_url(file_id)
                fetch_source = _FETCH_SOURCE_PUBLIC_LINK
            result = self.batch_update(presentation_id, [make_request(fetch_url)])
        except Exception:
            # Revoking must not replace the actionable failure, but a file left
            # public has to be logged: unlike the success path, the caller gets
            # no reply to report it in.
            if permission_id:
                try:
                    self._revoke_drive_permission(file_id, permission_id)
                except Exception as revoke_exc:  # pylint: disable=broad-except
                    _log.error(
                        'slides left drive file %s publicly readable after a failed insert (%s); revoke it manually',
                        file_id,
                        _failure_code(revoke_exc),
                    )
            raise
        return result, fetch_url, fetch_source, permission_id

    def _unshared_fetch_url(self, file_id: str) -> tuple[str, str]:
        """Return a URL Slides can fetch without changing the file's sharing.

        Only an already-public file qualifies; ``('', '')`` means the caller has
        to grant a temporary ACL. Never raises, because a negative answer simply
        falls through to that grant.

        Drive's signed ``thumbnailLink`` was tried here previously. Slides
        rejects those URLs outright, so probing one only cost a wasted metadata
        call, probe, and failed insert per image.
        """
        public_url = drive_public_image_url(file_id)
        try:
            fetchable, _detail = self._image_probe(public_url)
        except Exception:  # pylint: disable=broad-except
            return '', ''
        if fetchable:
            # Already shared by someone else: do not grant, so we never revoke
            # a permission the owner set up deliberately.
            return public_url, _FETCH_SOURCE_PUBLIC_LINK
        return '', ''

    def _require_insertable_image(self, file_id: str) -> str:
        """Fail unless Drive reports a file Slides can actually insert.

        Runs before any sharing, because Drive serves rendered previews of
        Docs/Sheets/Slides under the same image URL: without this check,
        pointing ``create_image`` at a deck would briefly make that deck
        publicly readable and then insert a picture of its first slide.
        """
        try:
            metadata = self.drive.files().get(fileId=file_id, fields='mimeType', supportsAllDrives=True).execute()
        except Exception as exc:  # pylint: disable=broad-except
            raise ValueError(
                f'invalid_input:drive_file_id {file_id} is not readable by the service account '
                f'({_failure_code(exc)}); share the file with the SA or check the id'
            ) from exc
        mime_type = str((metadata or {}).get('mimeType') or '') if isinstance(metadata, dict) else ''
        return require_insertable_mime_type(mime_type, subject=f'drive_file_id {file_id}')

    def _remove_staging_file(self, file_id: str) -> tuple[bool, str]:
        """Delete a staging file, falling back to trashing it.

        Returns ``(removed, detail)``: ``detail`` is ``'trashed'`` when only the
        fallback worked and a failure code when neither did. A Shared Drive
        Contributor can add files but not delete them, so the fallback is what
        keeps staging from piling up under that role.
        """
        try:
            self._delete_drive_file(file_id)
            return True, ''
        except Exception as delete_exc:  # pylint: disable=broad-except
            delete_code = _failure_code(delete_exc)
        try:
            self.drive.files().update(
                fileId=file_id,
                body={'trashed': True},
                supportsAllDrives=True,
            ).execute()
        except Exception as trash_exc:  # pylint: disable=broad-except
            return False, f'{delete_code}+{_failure_code(trash_exc)}'
        return True, 'trashed'

    def _grant_public_read(self, file_id: str) -> str:
        """Grant anyone/reader on a Drive file and return the new permission id.

        Kept separate from URL verification so the caller owns the permission id
        before anything can fail, and can always revoke it. A grant that reports
        no id cannot be revoked by id, so it is logged rather than lost.
        """
        result = cast(
            dict[str, Any],
            self.drive.permissions()
            .create(
                fileId=file_id,
                body={'type': 'anyone', 'role': 'reader'},
                supportsAllDrives=True,
            )
            .execute(),
        )
        permission_id = str(result.get('id') or '')
        if not permission_id:
            _log.error(
                'slides granted public read on drive file %s but got no permission id back; revoke it manually',
                file_id,
            )
        return permission_id

    def _verified_fetch_url(self, file_id: str) -> str:
        """Return the Drive URL once it anonymously serves image bytes.

        Retried because a freshly granted ACL can lag behind the first read. A
        transport failure (our own egress, not Google's answer) is not proof the
        URL is bad and cannot change on retry, so it returns immediately and
        leaves Slides as the authority.
        """
        url = drive_public_image_url(file_id)
        detail = ''
        for attempt in range(_PROBE_ATTEMPTS):
            fetchable, detail = self._image_probe(url)
            if fetchable:
                return url
            if detail.startswith('transport_error'):
                return url
            if attempt + 1 < _PROBE_ATTEMPTS:
                self._probe_sleeper(_PROBE_RETRY_DELAY_SEC)
        raise ValueError(
            'image_not_fetchable:Drive file is not publicly readable as a PNG/JPEG/GIF '
            f'after granting anyone/reader ({url} -> {detail}). Pass a public url= '
            'instead, or check whether the Drive sharing policy blocks link sharing '
            'for this folder.'
        )

    def _revoke_drive_permission(self, file_id: str, permission_id: str) -> None:
        """Remove a Drive permission (Shared Drives supported)."""
        self.drive.permissions().delete(
            fileId=file_id,
            permissionId=permission_id,
            supportsAllDrives=True,
        ).execute()

    def _delete_drive_file(self, file_id: str) -> None:
        """Delete a Drive file (Shared Drives supported)."""
        self.drive.files().delete(fileId=file_id, supportsAllDrives=True).execute()

    def _upload_image_base64(
        self,
        image_base64: str,
        *,
        mime_type: str,
        destination_folder_id: str,
    ) -> str:
        """Decode base64 and upload a staging file into a Shared Drive folder."""
        try:
            raw = base64.b64decode(image_base64, validate=False)
        except (ValueError, TypeError) as exc:
            raise ValueError(f'invalid_input:image_base64 is not valid base64: {exc}') from exc
        media = MediaIoBaseUpload(io.BytesIO(raw), mimetype=mime_type, resumable=False)
        name = f'slides-mcp-staging-{uuid.uuid4().hex[:12]}'
        result = cast(
            dict[str, Any],
            self.drive.files()
            .create(
                body={'name': name, 'mimeType': mime_type, 'parents': [destination_folder_id]},
                media_body=media,
                fields='id',
                supportsAllDrives=True,
            )
            .execute(),
        )
        file_id = result.get('id') or ''
        if not file_id:
            raise ValueError('invalid_input:Drive staging upload returned no file id')
        return str(file_id)

    def delete_object(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Delete a page element (or page) by object id."""
        self.batch_update(presentation_id, [build_delete_object(object_id=object_id)])
        return {'object_id': object_id}

    def create_sheets_chart(
        self,
        presentation_id: str,
        spreadsheet_id: str,
        chart_id: int,
        page_id: str,
        width_emu: float | int,
        height_emu: float | int,
        translate_x_emu: float | int,
        translate_y_emu: float | int,
        linking_mode: str = 'LINKED',
        object_id: str = '',
    ) -> dict[str, Any]:
        """Embed a Sheets chart onto a slide; SA needs Editor on both files."""
        request = build_create_sheets_chart(
            spreadsheet_id=spreadsheet_id,
            chart_id=chart_id,
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            linking_mode=linking_mode,
            object_id=object_id,
        )
        result = self.batch_update(presentation_id, [request])
        replies = result.get('replies') or [{}]
        created = (replies[0] or {}).get('createSheetsChart') or {}
        return {'object_id': created.get('objectId', object_id)}

    def refresh_sheets_chart(self, presentation_id: str, object_id: str) -> dict[str, Any]:
        """Refresh a LINKED sheetsChart page element from its source spreadsheet."""
        self.batch_update(presentation_id, [build_refresh_sheets_chart(object_id=object_id)])
        return {'object_id': object_id}

    def list_sheets_charts(self, presentation_id: str, slide_id: str = '') -> list[dict[str, Any]]:
        """List sheetsChart elements deck-wide, or on one slide when slide_id is set."""
        result = self.get_presentation(
            presentation_id,
            fields='slides(objectId,pageElements(objectId,sheetsChart))',
        )
        return filter_sheets_charts(result.get('slides') or [], slide_id=slide_id)

    def replace_all_text(
        self,
        presentation_id: str,
        find_text: str,
        replace_text: str,
        match_case: bool = False,
        page_object_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Deck-wide (or page-scoped) find/replace via replaceAllText."""
        request = build_replace_all_text(
            find_text=find_text,
            replace_text=replace_text,
            match_case=match_case,
            page_object_ids=page_object_ids,
        )
        result = self.batch_update(presentation_id, [request])
        replies = result.get('replies') or [{}]
        replaced = (replies[0] or {}).get('replaceAllText') or {}
        return {
            'occurrences_changed': replaced.get('occurrencesChanged', 0),
        }


_client: SlidesClient | None = None


def get_client() -> SlidesClient:
    """Get the global SlidesClient instance."""
    global _client  # pylint: disable=global-statement
    if _client is None:
        _client = SlidesClient()
    return _client
