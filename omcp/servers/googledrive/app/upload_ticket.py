# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""In-memory one-time upload tickets and shell-quoted curl commands for sandbox paths."""

import mimetypes
import os
import posixpath
import re
import secrets
import shlex
import threading
import time
from pathlib import Path
from typing import Any

from .drive_client import validate_file_name

DEFAULT_UPLOAD_MAX_BYTES = 268435456
UPLOAD_MAX_BYTES_CEILING = 536870912
TICKET_TTL_SEC = 600
MAX_PENDING_TICKETS = 8
MAX_IN_FLIGHT = 2
RECEIVE_DEADLINE_SEC = 120
UPLOAD_TEMP_DIR = Path('/tmp/mcp-googledrive-uploads')  # nosec B108 — fixed container path from spec

_UPLOAD_NOT_CONFIGURED = 'upload_not_configured:Drive upload is not configured'
_UPLOAD_UNAUTHORIZED = 'upload_unauthorized:Upload token is not valid'
_UPLOAD_BUSY_RECEIVE = 'upload_busy:Too many uploads are in progress'
_TOKEN_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')
_BEARER_PATTERN = re.compile(r'Bearer ([A-Za-z0-9_-]+)\Z', re.IGNORECASE)
_MIME_PATTERN = re.compile(
    r'^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$',
)

_tickets: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def public_port() -> int:
    """Return the configured HTTP port agents use to reach ``PUT /upload`` in the container."""
    raw = os.environ.get('GOOGLE_DRIVE_PUBLIC_PORT', '').strip()
    if not raw:
        raise ValueError(_UPLOAD_NOT_CONFIGURED)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(_UPLOAD_NOT_CONFIGURED) from exc
    if value < 1 or value > 65535:
        raise ValueError(_UPLOAD_NOT_CONFIGURED)
    return value


def upload_max_bytes() -> int:
    """Return the configured maximum raw upload size in bytes."""
    raw = os.environ.get('GOOGLE_DRIVE_UPLOAD_MAX_BYTES', '').strip()
    if not raw:
        return DEFAULT_UPLOAD_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(_UPLOAD_NOT_CONFIGURED) from exc
    if value < 1 or value > UPLOAD_MAX_BYTES_CEILING:
        raise ValueError(_UPLOAD_NOT_CONFIGURED)
    return value


def validate_local_path(path: str) -> str:
    """Reject sandbox paths with control characters or out-of-range length without touching the filesystem."""
    if not isinstance(path, str):
        raise ValueError('invalid_input:path must be a string')
    if not path or len(path) > 4096:
        raise ValueError('invalid_input:path must be between 1 and 4096 characters')
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise ValueError('invalid_input:path must not contain control characters')
    return path


def resolve_drive_name(path: str, name: str) -> str:
    """Derive the Drive object name from an explicit value or the POSIX basename of ``path``."""
    if name == '':
        base = posixpath.basename(path)
        if base in ('', '.', '..'):
            raise ValueError('invalid_input:name must not be empty')
        return base
    return validate_file_name(name)


def resolve_mime_type(drive_name: str, mime_type: str) -> str:
    """Normalize a MIME type for raw upload, rejecting native Google Workspace types."""
    if mime_type == '':
        guessed, _encoding = mimetypes.guess_type(drive_name)
        if guessed is None or guessed.lower().startswith('application/vnd.google-apps.'):
            return 'application/octet-stream'
        return guessed
    if len(mime_type) > 128 or not _MIME_PATTERN.fullmatch(mime_type):
        raise ValueError('invalid_input:mime_type must be a valid type/subtype')
    if mime_type.lower().startswith('application/vnd.google-apps.'):
        raise ValueError('invalid_input:mime_type must not be a native Google Workspace type')
    return mime_type


def describe_upload(path: str, name: str, mime_type: str) -> dict[str, str]:
    """Validate a sandbox path, Drive name, and MIME type without minting a ticket."""
    normalized_path = validate_local_path(path)
    drive_name = resolve_drive_name(normalized_path, name)
    return {'name': drive_name, 'mime': resolve_mime_type(drive_name, mime_type)}


def shell_command(path: str, token: str, port: int) -> str:
    """Build one shell-ready curl command with quoted path, auth header, and URL."""
    upload_url = f'http://127.0.0.1:{port}/upload'
    header = f'Authorization: Bearer {token}'
    return f'curl --fail-with-body -sS -T {shlex.quote(path)} ' f'-H {shlex.quote(header)} {shlex.quote(upload_url)}'


def _unconsumed_count() -> int:
    """Count tickets that have not started a receive. Assumes ``_lock`` is held."""
    return sum(1 for ticket in _tickets.values() if not ticket.get('consumed'))


def _in_flight_count() -> int:
    """Count receives currently holding a slot. Assumes ``_lock`` is held."""
    return sum(1 for ticket in _tickets.values() if ticket.get('in_flight'))


def _discard_temp(token: str) -> None:
    """Remove one expired ticket's temp file without recording the path."""
    if _TOKEN_PATTERN.fullmatch(token) is None:
        return
    try:
        (UPLOAD_TEMP_DIR / token).unlink(missing_ok=True)
    except OSError:
        return


def _sweep_expired(now: float | None = None) -> None:
    """Drop tickets whose TTL has elapsed. Assumes ``_lock`` is held.

    In-flight receives stay until they finish so the concurrency cap remains
    honest. Temp files for dropped tickets are removed when the token is a
    single safe path segment.
    """
    moment = time.time() if now is None else now
    expired = [
        token for token, ticket in _tickets.items() if ticket['expires_at'] <= moment and not ticket.get('in_flight')
    ]
    for token in expired:
        del _tickets[token]
        _discard_temp(token)


def discard_untracked_temps() -> None:
    """Delete temp files left behind when a restart drops the in-memory ticket map.

    Only direct children of the upload directory whose names match a ticket
    token are removed, and only when that token is not currently stored.
    """
    with _lock:
        if not UPLOAD_TEMP_DIR.is_dir():
            return
        live = set(_tickets)
        for child in UPLOAD_TEMP_DIR.iterdir():
            if not child.is_file() or child.name in live or _TOKEN_PATTERN.fullmatch(child.name) is None:
                continue
            try:
                child.unlink()
            except OSError:
                continue


def pending_count() -> int:
    """Return how many unconsumed, unexpired tickets are currently stored."""
    with _lock:
        _sweep_expired()
        return _unconsumed_count()


def reset_upload_state() -> None:
    """Clear all in-memory tickets. Intended for tests and process resets."""
    with _lock:
        _tickets.clear()


def mint_ticket(path: str, destination_folder_id: str, name: str, mime_type: str) -> dict[str, object]:
    """Mint one upload ticket and curl command without reading or validating the sandbox path on disk."""
    port = public_port()
    max_bytes = upload_max_bytes()
    normalized_path = validate_local_path(path)
    drive_name = resolve_drive_name(normalized_path, name)
    resolved_mime = resolve_mime_type(drive_name, mime_type)
    token = secrets.token_urlsafe(32)
    expires_at = time.time() + TICKET_TTL_SEC

    with _lock:
        _sweep_expired()
        if _unconsumed_count() >= MAX_PENDING_TICKETS:
            raise ValueError('upload_busy:Too many uploads are waiting')
        _tickets[token] = {
            'token': token,
            'folder_id': destination_folder_id,
            'name': drive_name,
            'mime_type': resolved_mime,
            'max_bytes': max_bytes,
            'expires_at': expires_at,
            'consumed': False,
            'in_flight': False,
        }

    return {
        'upload_url': f'http://127.0.0.1:{port}/upload',
        'token': token,
        'expires_in_sec': TICKET_TTL_SEC,
        'max_bytes': max_bytes,
        'name': drive_name,
        'mime': resolved_mime,
        'folder_id': destination_folder_id,
        'command': shell_command(normalized_path, token, port),
    }


def _bearer_token(authorization: str | None) -> str:
    """Return the bearer token or reject a missing or malformed Authorization header."""
    if not isinstance(authorization, str):
        raise ValueError(_UPLOAD_UNAUTHORIZED)
    match = _BEARER_PATTERN.fullmatch(authorization.strip())
    if match is None:
        raise ValueError(_UPLOAD_UNAUTHORIZED)
    return match.group(1)


def begin_receive(authorization: str | None) -> dict[str, Any]:
    """Consume one ticket and take an in-flight slot, or refuse without consuming it.

    ``authorization`` is the raw Authorization header. At most two receives run
    at once; a third is refused and that ticket stays usable. Expired tickets
    are swept before the lookup. Assumes the caller will ``finish_receive``.
    """
    token = _bearer_token(authorization)
    with _lock:
        _sweep_expired()
        ticket = _tickets.get(token)
        if ticket is None or ticket.get('consumed'):
            raise ValueError(_UPLOAD_UNAUTHORIZED)
        if _in_flight_count() >= MAX_IN_FLIGHT:
            raise ValueError(_UPLOAD_BUSY_RECEIVE)
        ticket['consumed'] = True
        ticket['in_flight'] = True
        return {
            'folder_id': ticket['folder_id'],
            'name': ticket['name'],
            'mime_type': ticket['mime_type'],
            'max_bytes': ticket['max_bytes'],
            'token': token,
        }


def finish_receive(token: str) -> None:
    """Clear the in-flight flag for one receive. Unknown tokens are ignored."""
    with _lock:
        ticket = _tickets.get(token)
        if ticket is None:
            return
        ticket['in_flight'] = False


def claim_temp_path(token: str) -> Path:
    """Return the temp file path for one receive token.

    The token must be a single path segment so it cannot escape ``UPLOAD_TEMP_DIR``.
    """
    if not isinstance(token, str) or _TOKEN_PATTERN.fullmatch(token) is None:
        raise ValueError(_UPLOAD_UNAUTHORIZED)
    return UPLOAD_TEMP_DIR / token
