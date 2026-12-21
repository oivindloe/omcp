# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Shape-text summaries and agent-friendly Google Slides text-range resolution."""

from typing import Any


def to_utf16_index(text: str, code_points: int) -> int:
    """Convert a Python code-point offset to a Slides UTF-16 code-unit offset."""
    return len(text[:code_points].encode('utf-16-le')) // 2


def shape_text_payload(text: str) -> dict[str, Any]:
    """Return shape text with zero-based paragraph offsets and newline-preserving content."""
    paragraphs: list[dict[str, Any]] = []
    start = 0
    pieces = text.split('\n')
    contents = [f'{piece}\n' for piece in pieces[:-1]]
    if pieces[-1]:
        contents.append(pieces[-1])
    for index, content in enumerate(contents):
        end = start + len(content)
        paragraphs.append({'index': index, 'start': start, 'end': end, 'content': content})
        start = end
    return {'text': text, 'paragraphs': paragraphs}


def _invalid(message: str) -> ValueError:
    """Build a consistently prefixed invalid-input failure."""
    return ValueError(f'invalid_input:{message}')


def _checked_index(value: Any, *, name: str, text_length: int, allow_end: bool = True) -> int:
    """Validate an integer code-point offset or paragraph index."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise _invalid(f'{name} must be an integer')
    upper = text_length if allow_end else text_length - 1
    if value < 0 or value > upper:
        raise _invalid(f'{name} out of range: {value}')
    return value


def _fixed_range(text: str, start: int, end: int) -> dict[str, Any]:
    """Convert a validated code-point span into a Slides FIXED_RANGE."""
    if end < start:
        raise _invalid('end must be greater than or equal to start')
    return {
        'type': 'FIXED_RANGE',
        'startIndex': to_utf16_index(text, start),
        'endIndex': to_utf16_index(text, end),
    }


def _paragraph_indexes(value: Any) -> list[int]:
    """Normalize a paragraph selector into the paragraph indexes it covers."""
    if not isinstance(value, list) or not value:
        raise _invalid('paragraphs must be a non-empty list of integers')
    if any(not isinstance(item, int) or isinstance(item, bool) for item in value):
        raise _invalid('paragraphs must contain only integers')
    if len(value) == 2:
        start, end = value
        if end < start:
            raise _invalid('paragraph range end must not precede start')
        return list(range(start, end + 1))
    if value != list(range(value[0], value[-1] + 1)):
        raise _invalid('paragraphs must be contiguous')
    return value


def resolve_text_range(text: str, range_obj: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve one helper selector against text into a Slides API TextRange."""
    if not range_obj:
        return {'type': 'ALL'}
    if not isinstance(range_obj, dict):
        raise _invalid('range must be an object')

    modes = [key for key in ('paragraph', 'paragraphs', 'match', 'text_range') if key in range_obj]
    if 'start' in range_obj or 'end' in range_obj:
        modes.append('start/end')
    if len(modes) != 1:
        raise _invalid('range must specify exactly one selection mode')

    mode = modes[0]
    if mode == 'text_range':
        raw = range_obj['text_range']
        if not isinstance(raw, dict):
            raise _invalid('text_range must be an object')
        return dict(raw)

    if mode == 'match':
        match = range_obj['match']
        if not isinstance(match, str) or not match:
            raise _invalid('ambiguous_match: match must be a non-empty string')
        start = text.find(match)
        if start < 0 or text.find(match, start + 1) >= 0:
            raise _invalid('ambiguous_match: match must occur exactly once')
        return _fixed_range(text, start, start + len(match))

    if mode == 'start/end':
        start = _checked_index(range_obj.get('start', 0), name='start', text_length=len(text))
        end = _checked_index(range_obj.get('end', len(text)), name='end', text_length=len(text))
        return _fixed_range(text, start, end)

    paragraphs = shape_text_payload(text)['paragraphs']
    if mode == 'paragraph':
        indexes = [
            _checked_index(range_obj['paragraph'], name='paragraph', text_length=len(paragraphs), allow_end=False)
        ]
    else:
        indexes = _paragraph_indexes(range_obj['paragraphs'])
        for index in indexes:
            _checked_index(index, name='paragraph', text_length=len(paragraphs), allow_end=False)
    first = paragraphs[indexes[0]]
    last = paragraphs[indexes[-1]]
    return _fixed_range(text, first['start'], last['end'])
