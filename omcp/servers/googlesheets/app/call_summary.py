# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Build compact, identifier-free Google Sheets MCP call log summaries."""

import json
from typing import Any

from .ranges import strip_sheet_from_a1


def truncate_token(value: str, limit: int = 40) -> str:
    """Clip one summary value to ``limit`` characters plus an ellipsis when needed."""
    normalized = ' '.join(value.split())
    return normalized if len(normalized) <= limit else f'{normalized[:limit]}…'


def tokens_to_summary(*parts: tuple[str, str | int | None]) -> str:
    """Format non-empty key/value pairs as one space-separated summary line."""
    tokens: list[str] = []
    for key, value in parts:
        if value is None or value == '':
            continue
        tokens.append(f'{key}={truncate_token(str(value))}')
    return ' '.join(tokens)


def sheet_and_range_from_a1(range_notation: str) -> tuple[str | None, str | None]:
    """Split A1 notation into its sheet title and unqualified range when valid."""
    if not range_notation:
        return None, None
    try:
        sheet, a1_range = strip_sheet_from_a1(range_notation)
    except ValueError:
        return None, None
    return sheet, a1_range or None


def summary_cells_op(
    *,
    range_notation: str | None,
    result_json: str,
    sheet: str | None = None,
) -> str:
    """Summarize a read or write result without exposing identifiers or values."""
    arg_sheet, arg_range = sheet_and_range_from_a1(range_notation or '')
    fallback_sheet = _title_or_none(sheet or arg_sheet)
    try:
        payload: Any = json.loads(result_json)
    except TypeError:
        return tokens_to_summary(('sheet', fallback_sheet), ('range', arg_range))
    except ValueError:
        return tokens_to_summary(('sheet', fallback_sheet), ('range', arg_range))
    if not isinstance(payload, dict) or 'error' in payload or payload.get('success') is False:
        return tokens_to_summary(('sheet', fallback_sheet), ('range', arg_range))

    payload_sheet = payload.get('sheet') if isinstance(payload.get('sheet'), str) else fallback_sheet
    payload_sheet = _title_or_none(payload_sheet) or fallback_sheet
    payload_range = payload.get('range') or payload.get('updated_range') or arg_range
    result_sheet, result_range = sheet_and_range_from_a1(str(payload_range or ''))
    cells = payload.get('cells_returned', payload.get('updated_cells', payload.get('cells')))
    truncated = 1 if payload.get('truncated') else None
    return tokens_to_summary(
        ('sheet', payload_sheet or _title_or_none(result_sheet)),
        ('range', result_range or payload_range),
        ('cells', cells if isinstance(cells, int) else None),
        ('truncated', truncated),
    )


def _title_or_none(sheet: str | None) -> str | None:
    """Return a sheet title, or None when blank or a numeric sheet id."""
    if sheet is None:
        return None
    cleaned = sheet.strip()
    if not cleaned or cleaned.isdigit():
        return None
    return cleaned


def summary_structure(
    *,
    sheet: str | None = None,
    rows: int | None = None,
    cols: int | None = None,
    range_notation: str | None = None,
) -> str:
    """Summarize a sheet structure operation using its title and changed counts."""
    range_sheet, a1_range = sheet_and_range_from_a1(range_notation or '')
    visible_sheet = _title_or_none(sheet or range_sheet)
    return tokens_to_summary(
        ('sheet', visible_sheet),
        ('range', a1_range),
        ('rows', rows),
        ('cols', cols),
    )
