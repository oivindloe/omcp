# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""In-memory transfer tickets and shell-quoted curl commands for sandbox paths."""

import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .client import validate_dropbox_path
from .config import download_max_bytes, public_port, upload_max_bytes
from .failures import (
    DOWNLOAD_NOT_CONFIGURED,
    INVALID_INPUT_PATH,
    TRANSFER_BUSY,
    TRANSFER_UNAUTHORIZED,
    UPLOAD_NOT_CONFIGURED,
    DropboxFailure,
)

TICKET_TTL_SEC = 600
MAX_PENDING_TICKETS = 8
MAX_IN_FLIGHT = 2
RECEIVE_BODY_DEADLINE_SEC = 120.0
UPLOAD_TEMP_DIR = Path('/tmp/mcp-dropbox-uploads')  # nosec B108 — fixed container path from spec
_BEARER_PATTERN = re.compile(r'^Bearer ([A-Za-z0-9_-]+)$', re.IGNORECASE)

_tickets: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class Ticket:
    """One accepted transfer. kind is 'download' or 'upload'."""

    kind: str
    dropbox_path: str
    sandbox_path: str
    max_bytes: int


def validate_sandbox_path(path: str) -> str:
    """Reject sandbox paths with control characters or out-of-range length without touching the filesystem."""
    if not isinstance(path, str) or len(path) < 1 or len(path) > 4096:
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise DropboxFailure('invalid_input', INVALID_INPUT_PATH)
    return path


def _single_quote(value: str) -> str:
    """Wrap one argument in single quotes so paths and URLs stay one shell token."""
    escaped = value.replace("'", "'\"'\"'")
    return f"'{escaped}'"


def _download_command(destination: str, token: str, port: int) -> str:
    """Build one GET download curl line with quoted destination, header, and URL."""
    download_url = f'http://127.0.0.1:{port}/download'
    header = f'Authorization: Bearer {token}'
    return (
        f'curl --fail-with-body -sS -o {_single_quote(destination)} '
        f'-H {_single_quote(header)} {_single_quote(download_url)}'
    )


def _upload_command(sandbox_path: str, token: str, port: int) -> str:
    """Build one PUT upload curl line with quoted sandbox path, header, and URL."""
    upload_url = f'http://127.0.0.1:{port}/upload'
    header = f'Authorization: Bearer {token}'
    return (
        f'curl --fail-with-body -sS -T {_single_quote(sandbox_path)} '
        f'-H {_single_quote(header)} {_single_quote(upload_url)}'
    )


def _unconsumed_count() -> int:
    """Count tickets that have not started a receive. Assumes ``_lock`` is held."""
    return sum(1 for ticket in _tickets.values() if not ticket.get('consumed'))


def _in_flight_count() -> int:
    """Count receives currently holding a slot. Assumes ``_lock`` is held."""
    return sum(1 for ticket in _tickets.values() if ticket.get('in_flight'))


def _sweep_expired(now: float | None = None) -> None:
    """Drop expired unconsumed tickets. In-flight receives stay until they finish."""
    moment = time.time() if now is None else now
    expired = [
        token for token, ticket in _tickets.items() if ticket['expires_at'] <= moment and not ticket.get('in_flight')
    ]
    for token in expired:
        del _tickets[token]


def _lookup_token(received: str) -> str | None:
    """Return the stored token key matching ``received`` using a constant-time compare."""
    for token in _tickets:
        if secrets.compare_digest(received, token):
            return token
    return None


def pending_count() -> int:
    """Return how many unconsumed, unexpired tickets are currently stored."""
    with _lock:
        _sweep_expired()
        return _unconsumed_count()


def reset_transfer_state() -> None:
    """Clear all in-memory tickets. Intended for tests and process resets."""
    with _lock:
        _tickets.clear()


def mint_download(dropbox_path: str, destination: str) -> dict[str, object]:
    """Store one download ticket. Do not stat destination."""
    try:
        port = public_port()
        max_bytes = download_max_bytes()
    except ValueError as exc:
        raise DropboxFailure('download_not_configured', DOWNLOAD_NOT_CONFIGURED) from exc
    validated_dropbox = validate_dropbox_path(dropbox_path, allow_root=False)
    validated_destination = validate_sandbox_path(destination)
    token = secrets.token_urlsafe(32)
    expires_at = time.time() + TICKET_TTL_SEC

    with _lock:
        _sweep_expired()
        if _unconsumed_count() >= MAX_PENDING_TICKETS:
            raise DropboxFailure('transfer_busy', TRANSFER_BUSY)
        _tickets[token] = {
            'kind': 'download',
            'dropbox_path': validated_dropbox,
            'sandbox_path': validated_destination,
            'max_bytes': max_bytes,
            'expires_at': expires_at,
            'consumed': False,
            'in_flight': False,
        }

    return {
        'expires_in_sec': TICKET_TTL_SEC,
        'max_bytes': max_bytes,
        'command': _download_command(validated_destination, token, port),
    }


def mint_upload(sandbox_path: str, dropbox_path: str) -> dict[str, object]:
    """Store one upload ticket. Do not stat sandbox_path."""
    try:
        port = public_port()
        max_bytes = upload_max_bytes()
    except ValueError as exc:
        raise DropboxFailure('upload_not_configured', UPLOAD_NOT_CONFIGURED) from exc
    validated_sandbox = validate_sandbox_path(sandbox_path)
    validated_dropbox = validate_dropbox_path(dropbox_path, allow_root=False)
    token = secrets.token_urlsafe(32)
    expires_at = time.time() + TICKET_TTL_SEC

    with _lock:
        _sweep_expired()
        if _unconsumed_count() >= MAX_PENDING_TICKETS:
            raise DropboxFailure('transfer_busy', TRANSFER_BUSY)
        _tickets[token] = {
            'kind': 'upload',
            'dropbox_path': validated_dropbox,
            'sandbox_path': validated_sandbox,
            'max_bytes': max_bytes,
            'expires_at': expires_at,
            'consumed': False,
            'in_flight': False,
        }

    return {
        'expires_in_sec': TICKET_TTL_SEC,
        'max_bytes': max_bytes,
        'command': _upload_command(validated_sandbox, token, port),
    }


def bearer_token(authorization: str | None) -> str:
    """Return the bearer token from an Authorization header."""
    if not isinstance(authorization, str):
        raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
    match = _BEARER_PATTERN.match(authorization.strip())
    if match is None:
        raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
    return match.group(1)


def claim_upload_temp(token: str) -> Path:
    """Return the upload temp path for one receive token."""
    UPLOAD_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    return UPLOAD_TEMP_DIR / token


def begin_receive(token: str, *, kind: str | None = None) -> Ticket:
    """Consume one ticket or raise transfer_unauthorized / transfer_busy."""
    with _lock:
        _sweep_expired()
        stored = _lookup_token(token)
        ticket = _tickets.get(stored) if stored is not None else None
        if ticket is None:
            raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
        if ticket.get('expires_at', 0) <= time.time():
            if stored is not None:
                del _tickets[stored]
            raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
        if ticket.get('consumed'):
            raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
        if kind is not None and ticket.get('kind') != kind:
            raise DropboxFailure('transfer_unauthorized', TRANSFER_UNAUTHORIZED)
        if _in_flight_count() >= MAX_IN_FLIGHT:
            raise DropboxFailure('transfer_busy', TRANSFER_BUSY)
        ticket['consumed'] = True
        ticket['in_flight'] = True
        return Ticket(
            kind=str(ticket['kind']),
            dropbox_path=str(ticket['dropbox_path']),
            sandbox_path=str(ticket['sandbox_path']),
            max_bytes=int(ticket['max_bytes']),
        )


def begin_receive_authorization(authorization: str | None, *, kind: str) -> tuple[Ticket, str]:
    """Parse Authorization and consume one ticket of the expected kind."""
    token = bearer_token(authorization)
    return begin_receive(token, kind=kind), token


def finish_receive(token: str | None = None) -> None:
    """Release one in-flight slot. Call from a finally block."""
    with _lock:
        if token is not None:
            stored = _lookup_token(token)
            if stored is not None and stored in _tickets:
                _tickets[stored]['in_flight'] = False
            return
        for ticket in _tickets.values():
            if ticket.get('in_flight'):
                ticket['in_flight'] = False
                break
