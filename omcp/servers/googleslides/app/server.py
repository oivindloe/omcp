# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Google Slides MCP Server — FastMCP tools for decks, slides, and placeholders."""

import base64
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any, cast

from async_jobs import JobFailure, run_job, wait_job  # pylint: disable=import-error
from call_log import CallStatus, log_tool_call  # pylint: disable=import-error
from fastmcp import FastMCP
from googleapiclient.errors import HttpError
from http_run import run_http  # pylint: disable=import-error
from tool_guard import ToolFailure, run_tool  # pylint: disable=import-error

from .export_client import export_result_max_bytes, get_export_client
from .schema_types import BatchOpsArg, IncludeArg, JsonListArg, JsonObjectArg
from .slides_client import get_client

logger = logging.getLogger(__name__)


def _error_response(exc: ValueError) -> str:
    """Convert a ValueError into a stable JSON failure payload."""
    message = str(exc)
    code = message.split(':', 1)[0] if message else 'invalid_input'
    return json.dumps({'success': False, 'code': code, 'message': message})


def _field_violation_summary(details: Any) -> str:
    """Prefer fieldViolations text from Google error details when present."""
    if not isinstance(details, list):
        return ''
    parts: list[str] = []
    for item in details:
        if not isinstance(item, dict):
            continue
        for violation in item.get('fieldViolations') or []:
            if not isinstance(violation, dict):
                continue
            field = violation.get('field') or ''
            description = violation.get('description') or ''
            if field and description:
                parts.append(f'{field}: {description}')
            elif description:
                parts.append(str(description))
            elif field:
                parts.append(str(field))
    return '; '.join(parts)


def _http_error_payload(exc: HttpError) -> str:
    """Map a Google HttpError to {success, code, message} JSON."""
    status = getattr(getattr(exc, 'resp', None), 'status', None) or 0
    code = f'google_http_{status}' if status else 'google_http'
    message = ''
    try:
        content = getattr(exc, 'content', b'') or b''
        if isinstance(content, bytes):
            body = json.loads(content.decode('utf-8'))
        elif isinstance(content, str):
            body = json.loads(content)
        else:
            body = {}
        err = body.get('error') if isinstance(body, dict) else None
        if isinstance(err, dict):
            message = _field_violation_summary(err.get('details')) or str(err.get('message') or '')
    except TypeError:
        message = ''
    except ValueError:
        message = ''
    except UnicodeDecodeError:
        message = ''
    if not message:
        message = str(exc).strip() or 'Google API request failed'
    logger.error('googleslides HttpError: %s', exc, extra={'dontFailTest': True})
    return json.dumps({'success': False, 'code': code, 'message': message})


def _map_guard_error(result: dict[str, Any]) -> str:
    """Convert tool_guard {error: …} into structured failure JSON when possible."""
    raw = str(result.get('error') or '')
    if 'HttpError' in raw or raw.startswith('<HttpError'):
        # Prefer status embedded in the string: "<HttpError 400 when ..."
        status = 0
        parts = raw.split()
        for part in parts:
            if part.isdigit():
                status = int(part)
                break
        code = f'google_http_{status}' if status else 'google_http'
        return json.dumps({'success': False, 'code': code, 'message': raw})
    return json.dumps({'success': False, 'code': 'api_failure', 'message': raw or 'unknown failure'})


def _parse_json_arg(raw: str, label: str) -> list[Any]:
    """Parse a JSON-string tool arg that must be a list; map failures to invalid_input."""
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{label} is not valid JSON: {exc}') from exc
    if not isinstance(parsed, list):
        raise ValueError(f'invalid_input:{label} must be a JSON list')
    return parsed


def _coerce_json_list(raw: str | list[Any], label: str) -> list[Any]:
    """Accept a native list or JSON list string for list-shaped tool args."""
    if isinstance(raw, list):
        return raw
    return _parse_json_arg(raw, label)


def _coerce_json_obj(raw: str | dict[str, Any], label: str) -> dict[str, Any]:
    """Accept a native dict or JSON object string for object-shaped tool args."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{label} is not valid JSON: {exc}') from exc
    if not isinstance(parsed, dict):
        raise ValueError(f'invalid_input:{label} must be a JSON object')
    return parsed


def _coerce_include(raw: str | list[Any] | None) -> list[str] | None:
    """Accept include as native list, JSON array string, or comma-separated string."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = raw.strip()
    if not text:
        return None
    if text[:1] in ('[', '{'):
        return [str(item).strip() for item in _parse_json_arg(text, 'include') if str(item).strip()]
    return [part.strip() for part in text.split(',') if part.strip()]


def _soft_timeout_sec() -> float:
    """Agent-facing soft timeout; distinct from GOOGLE_SLIDES_TIMEOUT_SEC (HTTP)."""
    raw = os.environ.get('GOOGLE_SLIDES_SOFT_TIMEOUT_SEC', '').strip()
    if not raw:
        return 45.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_SLIDES_SOFT_TIMEOUT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_SLIDES_SOFT_TIMEOUT_SEC must be > 0, got {value}')
    return value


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
    """Dispatch a tool body as a soft-timeout job; map catch-all failures to JSON."""
    release = threading.Event()

    def wrapped() -> str:
        """Catch Google HttpError before tool_guard stringifies it."""
        try:
            return fn()
        except HttpError as exc:
            raise ToolFailure(_http_error_payload(exc)) from exc

    def guarded() -> str:
        """Run tool_guard inside the worker; failures become JobFailure."""
        if async_mode:
            # Hold until run_job has emitted pending so a fast export cannot race.
            release.wait()
        try:
            result = run_tool(wrapped, tool=tool, summary=summary)
        except ToolFailure as exc:
            raise JobFailure(exc.payload) from exc
        if isinstance(result, dict) and 'error' in result:
            raise JobFailure(_map_guard_error(result))
        return cast(str, result)

    run_kwargs: dict[str, Any] = {
        'soft_timeout_sec': 0.0 if async_mode else _soft_timeout_sec(),
        'tool_name': tool,
        'defer_result': lambda result: async_mode or _large_encoded_json(result),
    }
    if max_result_bytes is not None:
        run_kwargs['max_result_bytes'] = max_result_bytes
    try:
        out = run_job(guarded, **run_kwargs)
    finally:
        release.set()
    if isinstance(out, dict):
        return json.dumps(out)
    return cast(str, out)


mcp = FastMCP(
    'Google Slides',
    instructions=(
        'Google Slides content editing MCP. Create or copy deck files through the '
        'standalone googledrive MCP create_file or copy_file, with '
        'destination_folder_id required. For a themed base deck, use copy_file before '
        'editing here. Use native table tools for editable tables. Then list_layouts / '
        'list_masters / get_presentation_state, then '
        'create_slide with layout_id, then fill placeholders. For native diagrams: '
        'create_shape with text + set_shape_properties (hex fills), set_paragraph_style '
        'for centered labels, create_line from endpoints + set_line_properties '
        '(startConnection/endConnection), set_element_box for EMU resize (not scale '
        'math), get_slide / get_thumbnail to verify. Whole-deck PDF/PPTX/ODP/TXT '
        'exports use export; page PNGs stay on get_thumbnail.'
    ),
)


@mcp.tool()
def get_presentation_info(presentation_id: str) -> str:
    """Get presentation title, slide count, page size, and masters summary.

    Args:
        presentation_id: The presentation id (from the URL).

    Returns:
        JSON with presentation metadata and URL.
    """

    def body() -> str:
        client = get_client()
        result = client.get_presentation_info(presentation_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_presentation_info')


@mcp.tool()
def share_presentation(
    presentation_id: str,
    email: str = '',
    role: str = 'reader',
    make_public: bool = False,
) -> str:
    """Share a presentation with someone or make it publicly accessible.

    Args:
        presentation_id: The presentation id.
        email: Email address to share with (optional if make_public=True).
        role: Permission level - "reader", "writer", or "commenter".
        make_public: If True, makes the deck accessible to anyone with the link.

    Returns:
        JSON with sharing result.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.share_presentation(
                presentation_id=presentation_id,
                email=email if email else None,
                role=role,
                make_public=make_public,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='share_presentation')


# =============================================================================
# Theme / layout inspect
# =============================================================================


@mcp.tool()
def list_layouts(presentation_id: str) -> str:
    """List layouts with object ids, names, and placeholder geometry.

    Args:
        presentation_id: The presentation id.

    Returns:
        JSON {"layouts": [{object_id, name, placeholders: [{object_id, type,
        size?, transform?}, ...]}, ...]}.
    """

    def body() -> str:
        client = get_client()
        layouts = client.list_layouts(presentation_id)
        return json.dumps({'layouts': layouts}, indent=2)

    return _call(body, tool='list_layouts')


@mcp.tool()
def list_masters(presentation_id: str) -> str:
    """List masters and the layout ids linked to each master.

    Args:
        presentation_id: The presentation id.

    Returns:
        JSON {"masters": [{object_id, name, layout_ids}, ...]}.
    """

    def body() -> str:
        client = get_client()
        masters = client.list_masters(presentation_id)
        return json.dumps({'masters': masters}, indent=2)

    return _call(body, tool='list_masters')


@mcp.tool()
def get_slide(presentation_id: str, slide_id: str) -> str:
    """Inspect one slide: enriched elements, placeholders, and speaker notes.

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.

    Returns:
        JSON with object_id, layout_object_id, elements (type/text/size/transform/
        line connections when present), placeholders, notes (bool), notes_text.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_slide(presentation_id, slide_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_slide')


@mcp.tool()
def get_shape_text(presentation_id: str, object_id: str) -> str:
    """Inspect one shape's text and zero-based paragraph map.

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.

    Returns:
        JSON with text and paragraphs containing index/start/end/content.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_shape_text(presentation_id, object_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_shape_text')


@mcp.tool()
def get_thumbnail(
    presentation_id: str,
    page_object_id: str,
    thumbnail_size: str = 'MEDIUM',
) -> str:
    """Get bounded PNG bytes for a slide or page as base64 JSON.

    Args:
        presentation_id: The presentation id.
        page_object_id: Slide/page object id.
        thumbnail_size: Slides ThumbnailSize (default MEDIUM; e.g. LARGE).

    Returns:
        JSON with media_type, data_base64, dimensions, and metadata content_url.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_thumbnail(
                presentation_id,
                page_object_id=page_object_id,
                thumbnail_size=thumbnail_size or 'MEDIUM',
            )
            content = result.pop('content')
            result['data_base64'] = base64.b64encode(content).decode('ascii')
            return json.dumps(result, indent=2)
        except ValueError as exc:
            return _error_response(exc)

    return _call(body, tool='get_thumbnail')


@mcp.tool()
def export(presentation_id: str, mime_type: str = 'application/pdf', async_mode: bool = False) -> str:
    """Export a whole deck as bounded base64 JSON.

    Args:
        presentation_id: The presentation URL id.
        mime_type: Canonical MIME or pdf, pptx, odp, or txt. Defaults to PDF.
        async_mode: Always return job_pending so large content is polled.

    Returns:
        A common download envelope, job_pending, or a stable failure payload.
    """

    def body() -> str:
        """Run one deck export and map expected validation failures."""
        try:
            return get_export_client().export(presentation_id, mime_type)
        except ValueError as exc:
            return _error_response(exc)

    return _call(
        body,
        tool='export',
        async_mode=async_mode,
        max_result_bytes=export_result_max_bytes(),
    )


@mcp.tool()
def get_presentation_state(presentation_id: str, include: IncludeArg | str = '') -> str:
    """Snapshot slide summaries; optionally include layouts, masters, or charts.

    Args:
        presentation_id: The presentation id.
        include: Subset of layouts, masters, charts (comma-separated string,
            JSON list string, or native list). Slide summaries are always returned.

    Returns:
        JSON with presentation_id, title, slides, plus selected include sections.
    """

    def body() -> str:
        client = get_client()
        try:
            wanted = _coerce_include(include)
        except ValueError as exc:
            return _error_response(exc)
        result = client.get_presentation_state(presentation_id, include=wanted)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_presentation_state')


# =============================================================================
# Slide CRUD + placeholders
# =============================================================================


@mcp.tool()
def create_slide(
    presentation_id: str,
    layout_id: str = '',
    predefined_layout: str = '',
    insertion_index: int | None = None,
    object_id_hint: str = '',
) -> str:
    """Insert a slide using layout_id (preferred) or predefined_layout.

    Args:
        presentation_id: The presentation id.
        layout_id: Presentation-specific layout object id (preferred).
        predefined_layout: Fallback Google predefined layout name.
        insertion_index: Optional zero-based insertion index.
        object_id_hint: Optional object id for the new slide.

    Returns:
        JSON with object_id of the created slide.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.create_slide(
                presentation_id,
                layout_id=layout_id,
                predefined_layout=predefined_layout,
                insertion_index=insertion_index,
                object_id_hint=object_id_hint,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_slide')


@mcp.tool()
def duplicate_slide(presentation_id: str, slide_id: str) -> str:
    """Clone a slide in-deck.

    Args:
        presentation_id: The presentation id.
        slide_id: Object id of the slide to duplicate.

    Returns:
        JSON with object_id of the new slide.
    """

    def body() -> str:
        client = get_client()
        result = client.duplicate_slide(presentation_id, slide_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='duplicate_slide')


@mcp.tool()
def delete_slide(presentation_id: str, slide_id: str) -> str:
    """Remove a slide from the presentation.

    Args:
        presentation_id: The presentation id.
        slide_id: Object id of the slide to delete.

    Returns:
        JSON with the deleted slide object_id.
    """

    def body() -> str:
        client = get_client()
        result = client.delete_slide(presentation_id, slide_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_slide')


@mcp.tool()
def move_slide(presentation_id: str, slide_id: str, insertion_index: int) -> str:
    """Move one slide to a new insertion index.

    Args:
        presentation_id: The presentation id.
        slide_id: Object id of the slide to move.
        insertion_index: Zero-based destination index.

    Returns:
        JSON with object_id and insertion_index.
    """

    def body() -> str:
        client = get_client()
        result = client.move_slide(presentation_id, slide_id, insertion_index)
        return json.dumps(result, indent=2)

    return _call(body, tool='move_slide')


@mcp.tool()
def reorder_slides(
    presentation_id: str,
    slide_ids: JsonListArg,
    insertion_index: int,
) -> str:
    """Move selected slides as a block to insertion_index.

    ``slide_ids`` names which slides to move, not the desired new order.
    Google requires those IDs in current presentation order; this tool sorts
    them that way before calling the API. Use ``move_slide`` for a single id.

    Args:
        presentation_id: The presentation id.
        slide_ids: JSON list (or native list) of slide object ids to move.
        insertion_index: Zero-based destination index for the block.

    Returns:
        JSON with slide_ids (in current-deck order as sent to Google) and insertion_index.
    """

    def body() -> str:
        client = get_client()
        try:
            ids = [str(item) for item in _coerce_json_list(slide_ids, 'slide_ids')]
            result = client.reorder_slides(presentation_id, ids, insertion_index)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='reorder_slides')


@mcp.tool()
def list_placeholders(presentation_id: str, slide_id: str) -> str:
    """List placeholder object ids and types on a slide.

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.

    Returns:
        JSON {"placeholders": [{object_id, type}, ...]}.
    """

    def body() -> str:
        client = get_client()
        try:
            placeholders = client.list_placeholders(presentation_id, slide_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps({'placeholders': placeholders}, indent=2)

    return _call(body, tool='list_placeholders')


@mcp.tool()
def set_placeholder_text(
    presentation_id: str,
    slide_id: str,
    text: str,
    placeholder_type: str = '',
    object_id: str = '',
) -> str:
    """Fill or clear a placeholder by type or object_id.

    Empty text clears existing content. Prefer object_id when a type appears
    more than once on the slide (ambiguous_placeholder otherwise).

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.
        text: Replacement text; empty string clears the placeholder.
        placeholder_type: Placeholder type to match (e.g. TITLE, BODY).
        object_id: Explicit placeholder object id (preferred when ambiguous).

    Returns:
        JSON with object_id and text, or failure JSON on resolve failures.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_placeholder_text(
                presentation_id,
                slide_id,
                text,
                placeholder_type=placeholder_type,
                object_id=object_id,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_placeholder_text')


# =============================================================================
# Speaker notes (plain text only)
# =============================================================================


@mcp.tool()
def get_notes(presentation_id: str, slide_id: str) -> str:
    """Read one slide's speaker notes as plain text.

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.

    Returns:
        JSON with slide_id and notes_text (empty string when notes are unset).
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.get_notes(presentation_id, slide_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='get_notes')


@mcp.tool()
def set_notes(presentation_id: str, slide_id: str, text: str) -> str:
    """Replace one slide's speaker notes with plain text.

    Notes carry no formatting: the whole notes body is replaced. The slide's
    notes page must have a BODY placeholder (template decks do); slides without
    one fail with invalid_input.

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.
        text: Replacement notes text; empty string clears the notes.

    Returns:
        JSON with slide_id and notes_text, or failure JSON on resolve failures.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_notes(presentation_id, slide_id, text)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_notes')


@mcp.tool()
def clear_notes(presentation_id: str, slide_id: str) -> str:
    """Delete all speaker notes text on one slide.

    Args:
        presentation_id: The presentation id.
        slide_id: Page object id of the slide.

    Returns:
        JSON with slide_id and an empty notes_text, or failure JSON.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.clear_notes(presentation_id, slide_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='clear_notes')


# =============================================================================
# Content primitives
# =============================================================================


@mcp.tool()
def create_table(
    presentation_id: str,
    page_id: str,
    rows: int,
    columns: int,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
    object_id: str = '',
    number_columns: str = '',
    outer_border: bool = False,
    values: JsonListArg | str = '',
) -> str:
    """Create a native table with Circuit default typography and header styling.

    Args:
        presentation_id: The presentation id.
        page_id: Slide object id on which to create the table.
        rows: Positive table row count.
        columns: Positive table column count.
        width_emu: Table width in EMU.
        height_emu: Table height in EMU.
        translate_x_emu: X translate in EMU.
        translate_y_emu: Y translate in EMU.
        object_id: Optional table object id; generated when omitted.
        number_columns: Optional table A1 columns (for example C:E) to right-align.
        outer_border: Add #223C2D borders when true.
        values: Optional 2D values written from A1 in the same batch (insert-only).

    Returns:
        JSON with object_id of the created table.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_values: list[list[Any]] | None = None
            if values not in ('', None):
                parsed = _coerce_json_list(values, 'values')
                parsed_values = parsed if isinstance(parsed, list) else None
            result = client.create_table(
                presentation_id,
                page_id=page_id,
                rows=rows,
                columns=columns,
                width_emu=width_emu,
                height_emu=height_emu,
                translate_x_emu=translate_x_emu,
                translate_y_emu=translate_y_emu,
                object_id=object_id,
                number_columns=number_columns,
                outer_border=outer_border,
                values=parsed_values,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_table')


@mcp.tool()
def read_table(presentation_id: str, object_id: str) -> str:
    """Read native table values, dimensions, and merged A1 spans.

    Args:
        presentation_id: The presentation id.
        object_id: Table page element object id.

    Returns:
        JSON with object_id, values, rows, cols, and merges.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.read_table(presentation_id, object_id=object_id)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='read_table')


@mcp.tool()
def write_table(
    presentation_id: str,
    object_id: str,
    range: str = '',
    values: JsonListArg | str = '',
) -> str:
    """Replace native table cell text from the origin of a required A1 range.

    Args:
        presentation_id: The presentation id.
        object_id: Table page element object id.
        range: Required table A1 range or origin.
        values: Two-dimensional native list or JSON list string.

    Returns:
        JSON with object_id, range, and updated_cells.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed = _coerce_json_list(values, 'values')
            result = client.write_table(
                presentation_id,
                object_id=object_id,
                range=range,
                values=parsed,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='write_table')


@mcp.tool()
def format_table(
    presentation_id: str,
    object_id: str,
    range: str,
    text: JsonObjectArg | str = '',
    fill: str = '',
    alignment: str = '',
    borders: JsonObjectArg | str = '',
) -> str:
    """Format a native table range with text, fill, alignment, and borders.

    Args:
        presentation_id: The presentation id.
        object_id: Table page element object id.
        range: Required table A1 range.
        text: Optional object with font, size, bold, and foreground.
        fill: Optional table-cell fill hex color.
        alignment: LEFT, CENTER, RIGHT, or JUSTIFIED.
        borders: Optional border map; values are color/weight objects or false.

    Returns:
        JSON with object_id, range, and request_count.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_text = _coerce_json_obj(text, 'text') if text else None
            parsed_borders = _coerce_json_obj(borders, 'borders') if borders else None
            result = client.format_table(
                presentation_id,
                object_id=object_id,
                range=range,
                text=parsed_text,
                fill=fill,
                alignment=alignment,
                borders=parsed_borders,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='format_table')


@mcp.tool()
def insert_table_rows(
    presentation_id: str,
    object_id: str,
    at: str,
    count: int,
    below: bool = True,
) -> str:
    """Insert table rows above or below an A1 row such as ``2`` or ``2:2``."""

    def body() -> str:
        client = get_client()
        try:
            result = client.insert_table_rows(
                presentation_id,
                object_id=object_id,
                at=at,
                count=count,
                below=below,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='insert_table_rows')


@mcp.tool()
def insert_table_columns(
    presentation_id: str,
    object_id: str,
    at: str,
    count: int,
    right: bool = True,
) -> str:
    """Insert table columns left or right of an A1 column/span such as ``B:C``."""

    def body() -> str:
        client = get_client()
        try:
            result = client.insert_table_columns(
                presentation_id,
                object_id=object_id,
                at=at,
                count=count,
                right=right,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='insert_table_columns')


@mcp.tool()
def delete_table_rows(presentation_id: str, object_id: str, range: str) -> str:
    """Delete all rows in an A1 row range, processing bottom to top."""

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_table_rows(presentation_id, object_id=object_id, range=range)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_table_rows')


@mcp.tool()
def delete_table_columns(presentation_id: str, object_id: str, range: str) -> str:
    """Delete all columns in an A1 column range, processing right to left."""

    def body() -> str:
        client = get_client()
        try:
            result = client.delete_table_columns(presentation_id, object_id=object_id, range=range)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_table_columns')


@mcp.tool()
def merge_cells(presentation_id: str, object_id: str, range: str) -> str:
    """Merge cells in a closed table A1 range."""

    def body() -> str:
        client = get_client()
        try:
            result = client.merge_cells(presentation_id, object_id=object_id, range=range)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='merge_cells')


@mcp.tool()
def unmerge_cells(presentation_id: str, object_id: str, range: str) -> str:
    """Unmerge cells intersecting a closed table A1 range."""

    def body() -> str:
        client = get_client()
        try:
            result = client.unmerge_cells(presentation_id, object_id=object_id, range=range)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='unmerge_cells')


@mcp.tool()
def set_table_row_column_size(
    presentation_id: str,
    object_id: str,
    rows: str = '',
    height_emu: int | None = None,
    columns: str = '',
    width_emu: int | None = None,
) -> str:
    """Set exactly one of row heights or column widths in EMU."""

    def body() -> str:
        client = get_client()
        try:
            result = client.set_table_row_column_size(
                presentation_id,
                object_id=object_id,
                rows=rows,
                height_emu=height_emu,
                columns=columns,
                width_emu=width_emu,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_table_row_column_size')


@mcp.tool()
def replace_all_text(
    presentation_id: str,
    find_text: str,
    replace_text: str,
    match_case: bool = False,
    page_object_ids: JsonListArg | str = '',
) -> str:
    """Replace all matching text in the presentation (optionally page-scoped).

    Args:
        presentation_id: The presentation id.
        find_text: Substring to find.
        replace_text: Replacement text (empty clears matches).
        match_case: When True, match is case-sensitive.
        page_object_ids: Optional JSON list (or native list) of page object ids
            to limit the replace; empty means deck-wide.

    Returns:
        JSON with occurrences_changed.
    """

    def body() -> str:
        client = get_client()
        try:
            pages: list[str] | None = None
            if page_object_ids:
                pages = [str(item) for item in _coerce_json_list(page_object_ids, 'page_object_ids')]
            result = client.replace_all_text(
                presentation_id,
                find_text=find_text,
                replace_text=replace_text,
                match_case=match_case,
                page_object_ids=pages,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='replace_all_text')


@mcp.tool()
def create_shape(
    presentation_id: str,
    page_id: str,
    shape_type: str,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
    object_id: str = '',
    text: str = '',
) -> str:
    """Create a shape on a slide using an absolute EMU box.

    Args:
        presentation_id: The presentation id.
        page_id: Slide (page) object id.
        shape_type: Slides shapeType (e.g. RECTANGLE, ELLIPSE, TEXT_BOX).
        width_emu: Box width in EMU.
        height_emu: Box height in EMU.
        translate_x_emu: X translate in EMU.
        translate_y_emu: Y translate in EMU.
        object_id: Optional object id for the new shape.
        text: Optional label text inserted in the same batchUpdate.

    Returns:
        JSON with object_id of the created shape.
    """

    def body() -> str:
        client = get_client()
        result = client.create_shape(
            presentation_id,
            page_id=page_id,
            shape_type=shape_type,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=object_id,
            text=text,
        )
        return json.dumps(result, indent=2)

    return _call(body, tool='create_shape')


@mcp.tool()
def set_shape_text(
    presentation_id: str,
    object_id: str,
    text: str,
    clear_existing: bool = True,
) -> str:
    """Replace or clear text inside a shape, safely handling empty shapes.

    Table cells are not shapes: a table object id is refused with a pointer to
    write_table, format_table, and read_table.

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        text: Replacement text; empty clears when clear_existing is true.
        clear_existing: When True, delete ALL existing text before insert.

    Returns:
        JSON with object_id and text.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.set_shape_text(
                presentation_id,
                object_id=object_id,
                text=text,
                clear_existing=clear_existing,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_shape_text')


@mcp.tool()
def replace_shape_text(
    presentation_id: str,
    object_id: str,
    text: str,
    range: JsonObjectArg,
) -> str:
    """Replace text inside one required helper-selected shape range.

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        text: Replacement text; empty deletes the selected text.
        range: One helper selector: paragraph, paragraphs, match, start/end, or
            text_range as a raw Slides API escape hatch.

    Returns:
        JSON with object_id and replacement text.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_range = _coerce_json_obj(range, 'range')
            result = client.replace_shape_text(
                presentation_id,
                object_id=object_id,
                text=text,
                range_obj=parsed_range,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='replace_shape_text')


@mcp.tool()
def set_paragraph_style(
    presentation_id: str,
    object_id: str,
    style: JsonObjectArg,
    fields: str = '',
    range: JsonObjectArg | str = '',
) -> str:
    """Update paragraph style on a shape (alignment, spacing, indents, …).

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        style: ParagraphStyle fields (native dict or JSON string).
        fields: Field mask; defaults to keys present in style.
        range: Optional helper range object; ``text_range`` inside it is the
            raw Slides API escape hatch. Defaults to ALL.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_style = _coerce_json_obj(style, 'style')
            parsed_range: dict[str, Any] | None = None
            if range:
                parsed_range = _coerce_json_obj(range, 'range')
            result = client.set_paragraph_style(
                presentation_id,
                object_id=object_id,
                style=parsed_style,
                fields=fields,
                range_obj=parsed_range,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_paragraph_style')


@mcp.tool()
def create_paragraph_bullets(
    presentation_id: str,
    object_id: str,
    bullet_preset: str,
    text_range: JsonObjectArg | str = '',
) -> str:
    """Apply a bullet preset to a shape's text range.

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        bullet_preset: Slides BulletPreset (e.g. BULLET_DISC_CIRCLE_SQUARE).
        text_range: Optional TextRange; defaults to ALL.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_range: dict[str, Any] | None = None
            if text_range:
                parsed_range = _coerce_json_obj(text_range, 'text_range')
            result = client.create_paragraph_bullets(
                presentation_id,
                object_id=object_id,
                bullet_preset=bullet_preset,
                text_range=parsed_range,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_paragraph_bullets')


@mcp.tool()
def delete_paragraph_bullets(
    presentation_id: str,
    object_id: str,
    text_range: JsonObjectArg | str = '',
) -> str:
    """Remove bullets from a shape's text range.

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        text_range: Optional TextRange; defaults to ALL.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_range: dict[str, Any] | None = None
            if text_range:
                parsed_range = _coerce_json_obj(text_range, 'text_range')
            result = client.delete_paragraph_bullets(
                presentation_id,
                object_id=object_id,
                text_range=parsed_range,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_paragraph_bullets')


@mcp.tool()
def create_line(
    presentation_id: str,
    page_id: str,
    x1_emu: int,
    y1_emu: int,
    x2_emu: int,
    y2_emu: int,
    category: str = 'STRAIGHT',
    object_id: str = '',
) -> str:
    """Create a line or connector from page-relative EMU endpoints.

    Identical endpoints are invalid.

    Args:
        presentation_id: The presentation id.
        page_id: Slide (page) object id.
        x1_emu: Start X in page-relative EMU.
        y1_emu: Start Y in page-relative EMU.
        x2_emu: End X in page-relative EMU.
        y2_emu: End Y in page-relative EMU.
        category: STRAIGHT (default), BENT, or CURVED.
        object_id: Optional object id for the new line.

    Returns:
        JSON with object_id of the created line.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.create_line(
                presentation_id,
                page_id=page_id,
                x1_emu=x1_emu,
                y1_emu=y1_emu,
                x2_emu=x2_emu,
                y2_emu=y2_emu,
                category=category or 'STRAIGHT',
                object_id=object_id,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_line')


@mcp.tool()
def set_line_properties(
    presentation_id: str,
    object_id: str,
    line_properties: JsonObjectArg,
    fields: str = '',
) -> str:
    """Update line weight, dash, arrows, fill, and start/end connections.

    Args:
        presentation_id: The presentation id.
        object_id: Line object id.
        line_properties: LineProperties (native dict or JSON). Connections use
            connectedObjectId + connectionSiteIndex; fill colors are OpaqueColor.
        fields: Field mask; defaults to ``*`` when empty.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed = _coerce_json_obj(line_properties, 'line_properties')
            result = client.set_line_properties(
                presentation_id,
                object_id=object_id,
                line_properties=parsed,
                fields=fields,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_line_properties')


@mcp.tool()
def set_line_category(
    presentation_id: str,
    object_id: str,
    line_category: str,
) -> str:
    """Change a line's category (STRAIGHT / BENT / CURVED).

    Args:
        presentation_id: The presentation id.
        object_id: Line object id.
        line_category: New LineCategory value.

    Returns:
        JSON with object_id and line_category.
    """

    def body() -> str:
        client = get_client()
        result = client.set_line_category(
            presentation_id,
            object_id=object_id,
            line_category=line_category,
        )
        return json.dumps(result, indent=2)

    return _call(body, tool='set_line_category')


@mcp.tool()
def reroute_line(presentation_id: str, object_id: str) -> str:
    """Reroute a connector to the nearest connection sites on its endpoints.

    Args:
        presentation_id: The presentation id.
        object_id: Line object id.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        result = client.reroute_line(presentation_id, object_id=object_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='reroute_line')


@mcp.tool()
def move_line(
    presentation_id: str,
    object_id: str,
    x1_emu: int,
    y1_emu: int,
    x2_emu: int,
    y2_emu: int,
) -> str:
    """Move a free (unconnected) line so it spans two page-relative EMU endpoints.

    Args:
        presentation_id: The presentation id.
        object_id: Line object id.
        x1_emu: Start point X in EMU.
        y1_emu: Start point Y in EMU.
        x2_emu: End point X in EMU.
        y2_emu: End point Y in EMU.

    Returns:
        JSON with object_id and the endpoints, or invalid_input when the line
        is a connector (change its connections with set_line_properties).
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.move_line(
                presentation_id,
                object_id,
                x1_emu,
                y1_emu,
                x2_emu,
                y2_emu,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='move_line')


@mcp.tool()
def set_element_box(
    presentation_id: str,
    object_id: str,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
) -> str:
    """Set a non-line element's position and scaled local box in EMU.

    Args:
        presentation_id: The presentation id.
        object_id: Page element object id.
        width_emu: Requested positive rendered width in EMU.
        height_emu: Requested positive rendered height in EMU.
        translate_x_emu: Requested page-relative X position in EMU.
        translate_y_emu: Requested page-relative Y position in EMU.

    Returns:
        JSON with the requested geometry and computed_size.
    """

    def body() -> str:
        """Call the client and map invalid geometry to the standard response."""
        client = get_client()
        try:
            result = client.set_element_box(
                presentation_id,
                object_id,
                width_emu,
                height_emu,
                translate_x_emu,
                translate_y_emu,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_element_box')


@mcp.tool()
def update_page_element_transform(
    presentation_id: str,
    object_id: str,
    transform: JsonObjectArg,
    apply_mode: str = 'ABSOLUTE',
) -> str:
    """Move, resize, or rotate a non-line page element.

    Line ids return ``invalid_input`` because generic affine transforms can
    shear lines. Move free lines with ``move_line`` and absolute endpoints.

    Args:
        presentation_id: The presentation id.
        object_id: Page element object id.
        transform: AffineTransform dict (native or JSON); typically EMU unit.
        apply_mode: ABSOLUTE (default) or RELATIVE.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed = _coerce_json_obj(transform, 'transform')
            result = client.update_page_element_transform(
                presentation_id,
                object_id=object_id,
                transform=parsed,
                apply_mode=apply_mode or 'ABSOLUTE',
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='update_page_element_transform')


@mcp.tool()
def update_page_elements_z_order(
    presentation_id: str,
    object_ids: JsonListArg,
    operation: str,
) -> str:
    """Change stacking order for page elements.

    Args:
        presentation_id: The presentation id.
        object_ids: JSON list (or native list) of page element object ids.
        operation: ZOrderOperation (e.g. BRING_TO_FRONT, SEND_BACKWARD).

    Returns:
        JSON with object_ids and operation.
    """

    def body() -> str:
        client = get_client()
        try:
            ids = [str(item) for item in _coerce_json_list(object_ids, 'object_ids')]
            result = client.update_page_elements_z_order(
                presentation_id,
                object_ids=ids,
                operation=operation,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='update_page_elements_z_order')


@mcp.tool()
def duplicate_object(presentation_id: str, object_id: str) -> str:
    """Clone a page element (use duplicate_slide for whole slides).

    Args:
        presentation_id: The presentation id.
        object_id: Page element object id to duplicate.

    Returns:
        JSON with object_id of the new element.
    """

    def body() -> str:
        client = get_client()
        result = client.duplicate_object(presentation_id, object_id=object_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='duplicate_object')


@mcp.tool()
def group_objects(
    presentation_id: str,
    object_ids: JsonListArg,
    group_object_id: str = '',
) -> str:
    """Group two or more page elements.

    Args:
        presentation_id: The presentation id.
        object_ids: JSON list (or native list) of child object ids.
        group_object_id: Optional id hint for the new group.

    Returns:
        JSON with object_id of the group.
    """

    def body() -> str:
        client = get_client()
        try:
            ids = [str(item) for item in _coerce_json_list(object_ids, 'object_ids')]
            result = client.group_objects(
                presentation_id,
                object_ids=ids,
                group_object_id=group_object_id,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='group_objects')


@mcp.tool()
def ungroup_objects(presentation_id: str, object_ids: JsonListArg) -> str:
    """Ungroup one or more group objects.

    Args:
        presentation_id: The presentation id.
        object_ids: JSON list (or native list) of group object ids.

    Returns:
        JSON with object_ids.
    """

    def body() -> str:
        client = get_client()
        try:
            ids = [str(item) for item in _coerce_json_list(object_ids, 'object_ids')]
            result = client.ungroup_objects(presentation_id, object_ids=ids)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='ungroup_objects')


@mcp.tool()
def create_text_box(
    presentation_id: str,
    page_id: str,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
    object_id: str = '',
    text: str = '',
) -> str:
    """Create a text box on a slide; optionally set initial text.

    Args:
        presentation_id: The presentation id.
        page_id: Slide (page) object id.
        width_emu: Box width in EMU.
        height_emu: Box height in EMU.
        translate_x_emu: X translate in EMU.
        translate_y_emu: Y translate in EMU.
        object_id: Optional object id (required for stable in-batch text insert
            when callers care about the id; otherwise generated when text is set).
        text: Optional initial text inserted in the same batchUpdate.

    Returns:
        JSON with object_id of the created text box.
    """

    def body() -> str:
        client = get_client()
        result = client.create_text_box(
            presentation_id,
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            object_id=object_id,
            text=text,
        )
        return json.dumps(result, indent=2)

    return _call(body, tool='create_text_box')


@mcp.tool()
def set_text_style(
    presentation_id: str,
    object_id: str,
    style: JsonObjectArg,
    fields: str = '',
    range: JsonObjectArg | str = '',
) -> str:
    """Update text style on a shape (font, bold, foregroundColor, …).

    Args:
        presentation_id: The presentation id.
        object_id: Shape or text-box object id.
        style: TextStyle fields (native dict or JSON string). Hex colors under
            *Color keys are normalized to opaqueColor rgb.
        fields: Field mask; defaults to the keys present in style.
        range: Optional helper range object; defaults to ALL.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed = _coerce_json_obj(style, 'style')
            parsed_range: dict[str, Any] | None = None
            if range:
                parsed_range = _coerce_json_obj(range, 'range')
            result = client.set_text_style(
                presentation_id,
                object_id=object_id,
                style=parsed,
                fields=fields,
                range_obj=parsed_range,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_text_style')


@mcp.tool()
def set_shape_properties(
    presentation_id: str,
    object_id: str,
    shape_properties: JsonObjectArg,
    fields: str = '',
) -> str:
    """Update shape properties (fill, outline, …).

    Args:
        presentation_id: The presentation id.
        object_id: Shape object id.
        shape_properties: ShapeProperties (native dict or JSON string). Hex
            under solidFill.color become OpaqueColor; text *Color keys stay
            OptionalColor. ``autofit`` (e.g. autofitType TEXT_AUTOFIT) passes
            through; the field mask is rewritten to writable
            ``autofit.autofitType`` (never ``*``, which includes read-only
            autofit scale fields).
        fields: Field mask; defaults to the keys present in shape_properties.

    Returns:
        JSON with object_id.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed = _coerce_json_obj(shape_properties, 'shape_properties')
            result = client.set_shape_properties(
                presentation_id,
                object_id=object_id,
                shape_properties=parsed,
                fields=fields,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='set_shape_properties')


@mcp.tool()
def create_image(
    presentation_id: str,
    page_id: str,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
    url: str = '',
    drive_file_id: str = '',
    image_base64: str = '',
    object_id: str = '',
    mime_type: str = 'image/png',
    revoke_public_after: bool = True,
    delete_staging_after: bool = True,
    destination_folder_id: str = '',
) -> str:
    """Insert an image from exactly one of url, drive_file_id, or image_base64.

    Args:
        presentation_id: The presentation id.
        page_id: Slide (page) object id.
        width_emu: Box width in EMU.
        height_emu: Box height in EMU.
        translate_x_emu: X translate in EMU.
        translate_y_emu: Y translate in EMU.
        url: Publicly reachable image URL (PNG/JPEG/GIF). No Drive sharing.
        drive_file_id: Drive file id the SA can read, of MIME image/png,
            image/jpeg, or image/gif. Inserted via an existing public ACL when
            the file already has one, else a temporary anyone/reader grant that
            is revoked after the insert.
        image_base64: Raw image bytes as base64 (staged to Drive then inserted).
        object_id: Optional object id for the new image.
        mime_type: MIME for base64 uploads: image/png (default), image/jpeg, or
            image/gif.
        revoke_public_after: Remove an ACL granted by this call (default true).
            Slides stores its own copy, so revoking does not affect the deck;
            pass false only to keep the file publicly readable by link.
        delete_staging_after: Remove the staging Drive file after insert
            (default true, base64 only).
        destination_folder_id: Required for ``image_base64``. Shared Drive folder
            the service account can write; My Drive has no SA quota.

    Returns:
        JSON with object_id and, on Drive/base64 paths, fetch_source
        (``public_link``) plus fetch_url. base64 returns drive_file_id when
        staging is kept or could only be trashed (``staging_trashed``). A
        ``drive_file_id`` that is unreadable, or not an insertable image type,
        fails locally as ``invalid_input`` before anything is shared; one that
        cannot be read anonymously returns ``image_not_fetchable`` before any
        Slides call. Post-insert cleanup problems surface as
        ``acl_revoke_failed`` / ``staging_delete_failed`` (with
        ``*_error`` codes) rather than failing the insert.
    """

    def body() -> str:
        client = get_client()
        try:
            result = client.create_image(
                presentation_id,
                page_id=page_id,
                width_emu=width_emu,
                height_emu=height_emu,
                translate_x_emu=translate_x_emu,
                translate_y_emu=translate_y_emu,
                url=url,
                drive_file_id=drive_file_id,
                image_base64=image_base64,
                object_id=object_id,
                mime_type=mime_type or 'image/png',
                revoke_public_after=revoke_public_after,
                delete_staging_after=delete_staging_after,
                destination_folder_id=destination_folder_id,
            )
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='create_image')


@mcp.tool()
def delete_object(presentation_id: str, object_id: str) -> str:
    """Delete a page element (or page) by object id.

    Args:
        presentation_id: The presentation id.
        object_id: Object id to delete.

    Returns:
        JSON with the deleted object_id.
    """

    def body() -> str:
        client = get_client()
        result = client.delete_object(presentation_id, object_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='delete_object')


@mcp.tool()
def batch_update(presentation_id: str, ops: BatchOpsArg) -> str:
    """Run typed content ops in one presentations.batchUpdate call.

    Args:
        presentation_id: The presentation id.
        ops: List of typed op dicts (native list or JSON string). Each has an
            ``op`` (or ``type``) key. Supported ops:
            create_slide, delete_object, insert_text, delete_text, create_shape,
            create_image, update_text_style, update_shape_properties,
            replace_all_text, update_slides_position, create_sheets_chart,
            refresh_sheets_chart, set_shape_text, replace_shape_text,
            update_paragraph_style,
            create_paragraph_bullets, delete_paragraph_bullets, create_line,
            update_line_properties, update_line_category, reroute_line, move_line,
            set_element_box, update_page_element_transform, update_page_elements_z_order,
            duplicate_object, group_objects, ungroup_objects, create_table,
            write_table, format_table, insert_table_rows, delete_table_rows,
            insert_table_columns, delete_table_columns, merge_cells,
            unmerge_cells, set_table_row_column_size.
            Empty list or unknown op → invalid_input before the API.

    Returns:
        JSON {"success", "request_count", "replies": [...]} or failure JSON.
    """

    def body() -> str:
        client = get_client()
        try:
            parsed_ops = _coerce_json_list(ops, 'ops')
            # Coerce entries that arrived as JSON strings inside the list.
            normalized: list[Any] = []
            for index, raw_entry in enumerate(parsed_ops):
                entry: Any = raw_entry
                if isinstance(entry, str):
                    try:
                        entry = json.loads(entry)
                    except ValueError as exc:
                        raise ValueError(f'invalid_input:ops[{index}] is not valid JSON: {exc}') from exc
                normalized.append(entry)
            result = client.apply_ops(presentation_id, normalized)
        except ValueError as exc:
            return _error_response(exc)
        return json.dumps(result, indent=2)

    return _call(body, tool='batch_update')


# =============================================================================
# Embedded Sheets charts
# =============================================================================


@mcp.tool()
def create_sheets_chart(
    presentation_id: str,
    spreadsheet_id: str,
    chart_id: int,
    page_id: str,
    width_emu: int,
    height_emu: int,
    translate_x_emu: int,
    translate_y_emu: int,
    linking_mode: str = 'LINKED',
    object_id: str = '',
) -> str:
    """Embed a Google Sheets chart onto a slide.

    The service account needs Editor access on both the presentation and the
    source spreadsheet. Prefer LINKED so refresh_sheets_chart can update data.

    Args:
        presentation_id: The presentation id.
        spreadsheet_id: Source spreadsheet id that owns the chart.
        chart_id: Numeric chart id from Sheets (list_charts / get_chart).
        page_id: Slide (page) object id to place the chart on.
        width_emu: Box width in EMU.
        height_emu: Box height in EMU.
        translate_x_emu: X translate in EMU.
        translate_y_emu: Y translate in EMU.
        linking_mode: LINKED (default) or NOT_LINKED.
        object_id: Optional object id for the new chart element.

    Returns:
        JSON with object_id of the created sheetsChart element.
    """

    def body() -> str:
        client = get_client()
        result = client.create_sheets_chart(
            presentation_id,
            spreadsheet_id=spreadsheet_id,
            chart_id=chart_id,
            page_id=page_id,
            width_emu=width_emu,
            height_emu=height_emu,
            translate_x_emu=translate_x_emu,
            translate_y_emu=translate_y_emu,
            linking_mode=linking_mode or 'LINKED',
            object_id=object_id,
        )
        return json.dumps(result, indent=2)

    return _call(body, tool='create_sheets_chart')


@mcp.tool()
def refresh_sheets_chart(presentation_id: str, object_id: str) -> str:
    """Refresh a LINKED embedded Sheets chart from its source spreadsheet.

    Args:
        presentation_id: The presentation id.
        object_id: Page element object id of the sheetsChart (from
            list_sheets_charts or create_sheets_chart).

    Returns:
        JSON with the refreshed object_id.
    """

    def body() -> str:
        client = get_client()
        result = client.refresh_sheets_chart(presentation_id, object_id=object_id)
        return json.dumps(result, indent=2)

    return _call(body, tool='refresh_sheets_chart')


@mcp.tool()
def list_sheets_charts(presentation_id: str, slide_id: str = '') -> str:
    """List embedded Sheets chart elements on a slide or the whole deck.

    Args:
        presentation_id: The presentation id.
        slide_id: Optional slide object id; empty means all slides.

    Returns:
        JSON {"charts": [{object_id, slide_object_id, spreadsheet_id, chart_id}, ...]}.
    """

    def body() -> str:
        client = get_client()
        charts = client.list_sheets_charts(presentation_id, slide_id=slide_id)
        return json.dumps({'charts': charts}, indent=2)

    return _call(body, tool='list_sheets_charts')


@mcp.tool()
def get_async_result(job_id: str) -> str:
    """Wait for a prior Slides job and return its original payload."""
    started = time.monotonic()

    def body() -> tuple[str, CallStatus]:
        """Map one registry snapshot to original bytes and call-log status."""
        info = wait_job(job_id, soft_timeout_sec=_soft_timeout_sec())
        if info.get('status') == 'done':
            result = info['result']
            return (result if isinstance(result, str) else json.dumps(result)), 'ok'
        if info.get('code') == 'job_pending':
            return json.dumps(info), 'wait'
        if info.get('code') == 'job_failed' and 'result' in info:
            result = info['result']
            return (result if isinstance(result, str) else json.dumps(result)), 'fail'
        return json.dumps(info), 'fail'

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


def run_server() -> None:
    """Serve Google Slides tools over FastMCP HTTP."""
    host = os.environ.get('MCP_HTTP_HOST', '0.0.0.0')  # nosec B104
    port = int(os.environ.get('MCP_HTTP_PORT', '9191'))
    run_http(mcp, host=host, port=port)


if __name__ == '__main__':
    run_server()
