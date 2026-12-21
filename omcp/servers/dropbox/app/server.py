# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP tools for personal Dropbox folder operations."""

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

from fastmcp import FastMCP
from http_run import run_http  # pylint: disable=import-error
from starlette.requests import Request
from starlette.responses import Response
from tool_guard import (  # pylint: disable=import-error
    TRANSIENT_EXCEPTIONS,
    ToolFailure,
    run_tool,
)

from .auth import AuthConfigurationError, DropboxAuth
from .client import (
    ClientTransport,
    DropboxAuthProtocol,
    DropboxClient,
    _urllib_transport,
)
from .config import validate_runtime_config
from .failures import API_FAILURE, DropboxFailure
from .transfer_http import download, upload
from .transfer_ticket import mint_download, mint_upload

_STARTUP_CONFIG_INVALID = 'Dropbox runtime configuration is invalid'


def _auth_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout_sec: float,
) -> tuple[int, bytes]:
    """Map the shared HTTP transport to the token refresh surface (status and body only)."""
    status, _raw_headers, response_body = _urllib_transport(method, url, headers, body, timeout_sec)
    return status, response_body


def _failure_json(code: str, message: str) -> str:
    """Serialize the shared failure envelope without caller-derived text."""
    return json.dumps({'success': False, 'code': code, 'message': message})


def _safe_failure(exc: BaseException) -> str:
    """Map known Dropbox failures to the shared envelope."""
    if isinstance(exc, AuthConfigurationError):
        return _failure_json('auth_configuration', str(exc))
    if isinstance(exc, DropboxFailure):
        return _failure_json(exc.code, exc.message)
    return _failure_json('api_failure', API_FAILURE)


def _call(fn: Callable[[], str], *, tool: str) -> str:
    """Run one tool through tool_guard with no automatic retries."""

    def wrapped() -> str:
        """Return JSON text or raise ToolFailure with a stable envelope."""
        try:
            return fn()
        except TRANSIENT_EXCEPTIONS:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            raise ToolFailure(_safe_failure(exc)) from exc

    try:
        result = run_tool(wrapped, tool=tool, retries=0)
    except ToolFailure as exc:
        return cast(str, exc.payload)
    return cast(str, result)


def _mint_call(fn: Callable[[], str], *, tool: str) -> str:
    """Run one prepare tool; log ``minted`` without echoing the curl command or token."""

    def wrapped() -> str:
        """Return JSON text or raise ToolFailure with a stable envelope."""
        try:
            return fn()
        except TRANSIENT_EXCEPTIONS:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            raise ToolFailure(_safe_failure(exc)) from exc

    try:
        result = run_tool(wrapped, tool=tool, retries=0, summary='minted')
    except ToolFailure as exc:
        return cast(str, exc.payload)
    return cast(str, result)


def get_client() -> DropboxClient:
    """Build a Dropbox client from the mounted credential file and runtime limits."""
    raw = os.environ.get('DROPBOX_CREDENTIALS_FILE', '').strip()
    if not raw:
        raise AuthConfigurationError('Dropbox credentials are not configured')
    credentials_file = Path(raw)
    auth = cast(DropboxAuthProtocol, DropboxAuth(credentials_file, _auth_transport))
    transport: ClientTransport = _urllib_transport
    return DropboxClient(auth, transport, validate_runtime_config())


mcp = FastMCP(
    'Dropbox',
    instructions=(
        'List, inspect, create, move, and delete one personal Dropbox account. '
        'Run the returned command unchanged. '
        'Do not read, base64, or paste file bytes. '
        'Drive to Dropbox is the existing Drive download_file, then prepare_upload. '
        'Dropbox to Drive is prepare_download, then the existing Drive prepare_upload.'
    ),
)


@mcp.tool()
def list_folder(path: str, cursor: str = '') -> str:
    """List one folder page or continue from a cursor."""
    return _call(lambda: json.dumps(get_client().list_folder(path, cursor)), tool='list_folder')


@mcp.tool()
def get_metadata(path: str) -> str:
    """Return metadata for one Dropbox path."""
    return _call(lambda: json.dumps(get_client().get_metadata(path)), tool='get_metadata')


@mcp.tool()
def create_folder(path: str) -> str:
    """Create one folder without autorename."""
    return _call(lambda: json.dumps(get_client().create_folder(path)), tool='create_folder')


@mcp.tool()
def move_file(from_path: str, to_path: str) -> str:
    """Move one item without autorename."""
    return _call(lambda: json.dumps(get_client().move_file(from_path, to_path)), tool='move_file')


@mcp.tool()
def delete_file(path: str) -> str:
    """Delete one file. Folders are rejected."""
    return _call(lambda: json.dumps(get_client().delete_file(path)), tool='delete_file')


@mcp.tool()
def prepare_download(path: str, destination: str) -> str:
    """Return one curl command that downloads a Dropbox file into the sandbox."""
    return _mint_call(
        lambda: json.dumps({'success': True, **mint_download(path, destination)}),
        tool='prepare_download',
    )


@mcp.custom_route('/upload', methods=['PUT'])
async def put_upload(request: Request) -> Response:
    """Receive one prepared upload without reading a sandbox path."""
    return await upload(request)


@mcp.custom_route('/download', methods=['GET'])
async def get_download(request: Request) -> Response:
    """Stream one prepared Dropbox download to the client."""
    return await download(request)


@mcp.tool()
def prepare_upload(path: str, dropbox_path: str) -> str:
    """Return one curl command that uploads a sandbox file into Dropbox."""
    return _mint_call(
        lambda: json.dumps({'success': True, **mint_upload(path, dropbox_path)}),
        tool='prepare_upload',
    )


def run_server() -> None:
    """Validate runtime config, then serve /mcp through run_http on 0.0.0.0:9191."""
    try:
        validate_runtime_config()
    except ValueError:
        sys.stderr.write(f'{_STARTUP_CONFIG_INVALID}\n')
        raise SystemExit(1) from None
    run_http(mcp, host='0.0.0.0', port=9191)  # nosec B104


if __name__ == '__main__':
    run_server()
