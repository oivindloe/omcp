# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""FastMCP tools for core Google Docs reads, edits, and Drive exports."""

import base64
import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any, cast

from async_jobs import JobFailure, run_job, wait_job  # pylint: disable=import-error
from call_log import CallStatus, log_tool_call  # pylint: disable=import-error
from drive_media import download_json  # pylint: disable=import-error
from fastmcp import FastMCP
from googleapiclient.errors import HttpError
from http_run import run_http  # pylint: disable=import-error
from pydantic import TypeAdapter, ValidationError
from tool_guard import (  # pylint: disable=import-error
    TRANSIENT_EXCEPTIONS,
    ToolFailure,
    run_tool,
)

from .auth import AuthConfigurationError
from .docs_client import get_client
from .drive_client import (
    export_filename,
    get_drive_client,
    validate_document_id,
    validate_export_mime_type,
)

# This bound is part of the server module's tool-input surface and is consumed
# by callers that construct strict thumbnail options.
# pylint: disable-next=unused-import
from .schema_types import (
    THUMBNAIL_MAX_BYTES,
    DocumentFragment,
    DocumentId,
    DocumentTree,
    ExportMimeType,
    NonEmptyFind,
    PermissionsSummary,
    PositiveIndex,
    ReplaceOptions,
    RequiredRevisionId,
    SuggestionCommentAction,
    TabId,
    ThumbnailOptions,
    ThumbnailResult,
    UpdateOperation,
    WriteMode,
    schema_mismatch_path,
)

# Serialized JSON responses larger than one MiB move through shared polling.
SYNC_EXPORT_MAX_BYTES = 1024 * 1024
# Bound agent-facing schema diagnostics. Paths only; values can be document text.
SCHEMA_MISMATCH_DETAIL_LIMIT = 8
_REVISION_ID_ADAPTER = TypeAdapter(RequiredRevisionId)
_TAB_ID_ADAPTER = TypeAdapter(TabId)


def _soft_timeout_sec() -> float:
    """Return the agent-facing wait before a running job becomes pollable."""
    raw = os.environ.get('GOOGLE_DOCS_SOFT_TIMEOUT_SEC', '').strip()
    if not raw:
        return 45.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'GOOGLE_DOCS_SOFT_TIMEOUT_SEC must be a positive number, got {raw!r}') from exc
    if value <= 0:
        raise ValueError(f'GOOGLE_DOCS_SOFT_TIMEOUT_SEC must be > 0, got {value}')
    return value


def _failure_json(code: str, message: str) -> str:
    """Serialize a stable failure without credential or transport details."""
    return json.dumps({'success': False, 'code': code, 'message': message})


def _schema_mismatch(exc: ValidationError) -> str:
    """Name rejected response fields without echoing their values.

    Pydantic's rendered message, ``input``, and map keys can contain document text
    or other upstream payload. Agents get schema field names, indexes, and the
    error type only.
    """
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    details = [
        {
            'path': schema_mismatch_path(tuple(error.get('loc') or ())),
            'type': str(error.get('type') or 'invalid'),
        }
        for error in errors[:SCHEMA_MISMATCH_DETAIL_LIMIT]
    ]
    payload: dict[str, Any] = {
        'success': False,
        'code': 'schema_mismatch',
        'message': 'Google response did not match the supported schema',
        'details': details,
    }
    if len(errors) > SCHEMA_MISMATCH_DETAIL_LIMIT:
        payload['details_truncated'] = True
    return json.dumps(payload)


def _is_revision_conflict(exc: HttpError, status: int) -> bool:
    """Recognize Google requiredRevisionId precondition failures without exposing content."""
    if status not in {400, 409, 412}:
        return False
    try:
        payload = json.loads(bytes(exc.content).decode('utf-8'))
    except AttributeError:
        return False
    except TypeError:
        return False
    except UnicodeDecodeError:
        return False
    except ValueError:
        return False
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return False
    reasons = error.get('errors') or []
    failed_precondition = error.get('status') == 'FAILED_PRECONDITION' or any(
        isinstance(item, dict) and item.get('reason') == 'failedPrecondition' for item in reasons
    )
    message = error.get('message')
    return failed_precondition and isinstance(message, str) and 'revision' in message.lower()


def _safe_failure(exc: BaseException) -> str:
    """Map expected inputs and Google statuses while hiding sensitive details."""
    if isinstance(exc, ValidationError):
        return _schema_mismatch(exc)
    if isinstance(exc, AuthConfigurationError):
        return _failure_json(
            'auth_configuration',
            'Personal OAuth credentials need re-consent with Google Docs and Drive read-only scopes',
        )
    if isinstance(exc, ValueError):
        raw = str(exc)
        if raw.startswith('invalid_input:'):
            return _failure_json('invalid_input', raw.split(':', 1)[1].strip())
        if raw.startswith('unsupported_input:'):
            return _failure_json('unsupported_input', raw.split(':', 1)[1].strip())
        if raw.startswith('export_too_large:'):
            return _failure_json('export_too_large', 'Drive export exceeds the configured hard size limit')
        if raw.startswith('thumbnail_unavailable:'):
            return _failure_json('thumbnail_unavailable', 'No safe thumbnail is available for this document')
    if isinstance(exc, RuntimeError) and str(exc).startswith('suggestion_not_saved:'):
        return _failure_json('suggestion_not_saved', str(exc).split(':', 1)[1].strip())
    if isinstance(exc, HttpError):
        status = int(getattr(getattr(exc, 'resp', None), 'status', 0) or 0)
        if _is_revision_conflict(exc, status):
            return _failure_json(
                'revision_conflict',
                'The document revision changed; read the latest revision and retry the write',
            )
        code = f'google_http_{status}' if status else 'google_http'
        message = f'Google API request failed (HTTP {status})' if status else 'Google API request failed'
        return _failure_json(code, message)
    return _failure_json('api_failure', 'Google Docs operation failed')


def _call(
    fn: Callable[[], str],
    *,
    tool: str,
    soft_timeout_sec: float | None = None,
    force_async: bool = False,
    retries: int = 2,
    defer_result: Callable[[str], bool] | None = None,
) -> str:
    """Run one guarded tool body through the canonical async job registry.

    ``force_async`` holds the worker behind a one-way gate until ``run_job`` has
    emitted its pending envelope. This removes the race where a very fast
    explicitly asynchronous export could complete before a zero-second wait.
    """
    release = threading.Event()

    def wrapped() -> str:
        """Turn all body failures into safe, operator-visible ToolFailure values."""
        try:
            return fn()
        except TRANSIENT_EXCEPTIONS:
            # tool_guard owns transport retries; sanitization happens only after
            # its retry budget is exhausted.
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            raise ToolFailure(_safe_failure(exc)) from exc

    def guarded() -> str:
        """Map tool_guard failures to async job failures without changing bytes."""
        if force_async:
            release.wait()
        try:
            result = run_tool(wrapped, tool=tool, retries=retries)
        except ToolFailure as exc:
            raise JobFailure(exc.payload) from exc
        if isinstance(result, dict) and 'error' in result:
            raise JobFailure(_failure_json('api_failure', 'Google Docs operation failed'))
        return cast(str, result)

    timeout = _soft_timeout_sec() if soft_timeout_sec is None else soft_timeout_sec
    try:
        outcome = run_job(
            guarded,
            soft_timeout_sec=timeout,
            tool_name=tool,
            defer_result=defer_result,
        )
    finally:
        release.set()
    return json.dumps(outcome) if isinstance(outcome, dict) else cast(str, outcome)


def _unknown_option_names(exc: ValidationError) -> list[str]:
    """Return extra-forbid field names without leaking Pydantic internals."""
    names: list[str] = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        if error.get('type') != 'extra_forbidden':
            continue
        loc = error.get('loc') or ()
        name = loc[-1] if loc else None
        if isinstance(name, str) and name.isidentifier() and name not in names:
            names.append(name)
    return names


def _invalid_tool_input(exc: ValidationError) -> ValueError:
    """Map tool-input model failures to a stable invalid_input ValueError."""
    extras = _unknown_option_names(exc)
    if extras:
        return ValueError(f'invalid_input:unknown option: {", ".join(extras)}')
    return ValueError('invalid_input:Invalid tool input')


def _validate_write_mode(write_mode: str) -> WriteMode:
    """Reject unknown write modes before a mutating client call."""
    if write_mode not in {'edit', 'suggest'}:
        raise ValueError('invalid_input:write_mode must be edit or suggest')
    return cast(WriteMode, write_mode)


def _validate_revision_id(required_revision_id: str | None) -> str | None:
    """Validate optional optimistic concurrency input for direct tool calls."""
    if required_revision_id is None:
        return None
    try:
        return _REVISION_ID_ADAPTER.validate_python(required_revision_id)
    except ValidationError as exc:
        raise ValueError('invalid_input:required_revision_id must be a non-empty revision id') from exc


def _validate_tab_id(tab_id: str | None) -> str | None:
    """Validate an optional tab selector before client dispatch."""
    if tab_id is None:
        return None
    try:
        return _TAB_ID_ADAPTER.validate_python(tab_id)
    except ValidationError as exc:
        raise ValueError('invalid_input:tab_id must be a non-empty tab id') from exc


def _coerce_object(raw: str | dict[str, Any] | None, label: str) -> dict[str, Any]:
    """Accept a native object or JSON object string for one tool argument."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'invalid_input:{label} is not valid JSON') from exc
    if not isinstance(value, dict):
        raise ValueError(f'invalid_input:{label} must be a JSON object')
    return value


def _coerce_updates(
    raw: str | list[UpdateOperation] | list[dict[str, Any]],
) -> list[UpdateOperation]:
    """Accept native typed operations or a JSON-encoded operation list."""
    if isinstance(raw, list):
        value: Any = raw
    else:
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise ValueError('invalid_input:updates is not valid JSON') from exc
    if not isinstance(value, list) or not value:
        raise ValueError('invalid_input:updates must be a non-empty JSON list')
    try:
        return [item if isinstance(item, UpdateOperation) else UpdateOperation.model_validate(item) for item in value]
    except ValidationError as exc:
        raise ValueError('invalid_input:each update must be a supported typed operation') from exc


mcp = FastMCP(
    'Google Docs',
    instructions=(
        'Use get_document for the full recursive tab tree. read_range clips one tab body, '
        'defaulting to the first tab; header, footer, and footnote indexes are separate segments. '
        'insert_text, replace_text, or typed batch_update for edits. write_mode suggest '
        'turns that whole batch into suggestions. accept_suggestion commits one suggestion; '
        'reject_suggestion and delete_suggestion remove it. reply_to_suggestion, '
        'update_suggestion_reply, and delete_suggestion_reply comment on a suggestion thread. '
        'required_revision_id provides optimistic revision control, not idempotency. Image insertion accepts '
        'public HTTP(S) URLs; base64 requires hosting and is not operationally supported. '
        'Export and thumbnail responses contain base64 data and never signed URLs. '
        'Use list_permissions for a bounded Drive access summary. Create or copy document '
        'files through googledrive create_file or copy_file, always with '
        'destination_folder_id required. '
        'Poll job_pending via get_async_result.'
    ),
)


@mcp.tool()
def get_document(document_id: str) -> str:
    """Return every mapped tab and bounded document-tab collection."""

    def body() -> str:
        """Fetch and validate the document before serializing it."""
        document = DocumentTree.model_validate(get_client().get_document(document_id))
        return json.dumps({'success': True, 'document': document.model_dump(exclude_none=True)})

    return _call(body, tool='get_document')


@mcp.tool()
def read_range(
    document_id: str,
    start_index: PositiveIndex,
    end_index: PositiveIndex,
    tab_id: TabId | None = None,
) -> str:
    """Return a UTF-16 body fragment, defaulting to the first document tab."""

    def body() -> str:
        """Validate ordered bounds and serialize the mapped fragment."""
        if start_index < 1:
            raise ValueError('invalid_input:start_index must be >= 1')
        if end_index <= start_index:
            raise ValueError('invalid_input:end_index must be greater than start_index')
        normalized_tab_id = _validate_tab_id(tab_id)
        tab_kwargs = {'tab_id': normalized_tab_id} if normalized_tab_id is not None else {}
        fragment = DocumentFragment.model_validate(
            get_client().read_range(document_id, start_index, end_index, **tab_kwargs)
        )
        return json.dumps({'success': True, 'fragment': fragment.model_dump(exclude_none=True)})

    return _call(body, tool='read_range')


@mcp.tool()
def insert_text(
    document_id: str,
    index: PositiveIndex,
    text: str,
    style: str | dict[str, Any] | None = None,
    required_revision_id: RequiredRevisionId | None = None,
    write_mode: WriteMode = 'edit',
) -> str:
    """Insert optionally styled text, directly or as a suggestion."""

    def body() -> str:
        """Parse style input and dispatch the insertion."""
        if index < 1:
            raise ValueError('invalid_input:index must be >= 1')
        mode = _validate_write_mode(write_mode)
        parsed_style = _coerce_object(style, 'style') or None
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        mode_kwargs = {'write_mode': mode} if mode == 'suggest' else {}
        result = get_client().insert_text(
            document_id,
            index,
            text,
            style=parsed_style,
            **revision_kwargs,
            **mode_kwargs,
        )
        return json.dumps({'success': True, **result})

    return _call(body, tool='insert_text', retries=0)


@mcp.tool()
def replace_text(
    document_id: str,
    find: NonEmptyFind,
    replace: str,
    options: str | dict[str, Any] | None = None,
    required_revision_id: RequiredRevisionId | None = None,
    write_mode: WriteMode = 'edit',
) -> str:
    """Replace matching text directly, or leave the replacement as a suggestion."""

    def body() -> str:
        """Validate replace options and dispatch replaceAllText."""
        if not find:
            raise ValueError('invalid_input:find must not be empty')
        mode = _validate_write_mode(write_mode)
        try:
            parsed = ReplaceOptions.model_validate(_coerce_object(options, 'options'))
        except ValidationError as exc:
            raise _invalid_tool_input(exc) from exc
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        mode_kwargs = {'write_mode': mode} if mode == 'suggest' else {}
        result = get_client().replace_text(
            document_id,
            find,
            replace,
            options=parsed,
            **revision_kwargs,
            **mode_kwargs,
        )
        return json.dumps({'success': True, **result})

    return _call(body, tool='replace_text', retries=0)


@mcp.tool()
def batch_update(
    document_id: str,
    updates: str | list[UpdateOperation],
    required_revision_id: RequiredRevisionId | None = None,
    write_mode: WriteMode = 'edit',
) -> str:
    """Submit typed edits directly, or as suggestions when write_mode is suggest."""

    def body() -> str:
        """Validate typed operations and dispatch one non-retried mutation."""
        mode = _validate_write_mode(write_mode)
        normalized_revision_id = _validate_revision_id(required_revision_id)
        mode_kwargs = {'write_mode': mode} if mode == 'suggest' else {}
        result = get_client().batch_update(
            document_id,
            _coerce_updates(updates),
            required_revision_id=normalized_revision_id,
            **mode_kwargs,
        )
        return json.dumps({'success': True, **result})

    return _call(body, tool='batch_update', retries=0)


def _suggestion_call(tool: str, fn: Callable[[], dict[str, Any]]) -> str:
    """Serialize one non-retried suggestion-thread tool result."""

    def body() -> str:
        """Dispatch the thread action and return its suggestion metadata."""
        return json.dumps({'success': True, **fn()})

    return _call(body, tool=tool, retries=0)


@mcp.tool()
def accept_suggestion(
    document_id: str,
    suggestion_id: str,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Commit one suggestion thread into the document."""

    def invoke() -> dict[str, Any]:
        """Forward the suggestion id and optional revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().accept_suggestion(document_id, suggestion_id, **revision_kwargs)

    return _suggestion_call('accept_suggestion', invoke)


@mcp.tool()
def reject_suggestion(
    document_id: str,
    suggestion_id: str,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Discard one suggestion thread without applying its edit."""

    def invoke() -> dict[str, Any]:
        """Forward the suggestion id and optional revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().reject_suggestion(document_id, suggestion_id, **revision_kwargs)

    return _suggestion_call('reject_suggestion', invoke)


@mcp.tool()
def delete_suggestion(
    document_id: str,
    suggestion_id: str,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Delete one suggestion thread authored by the calling identity."""

    def invoke() -> dict[str, Any]:
        """Forward the suggestion id and optional revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().delete_suggestion(document_id, suggestion_id, **revision_kwargs)

    return _suggestion_call('delete_suggestion', invoke)


@mcp.tool()
def reply_to_suggestion(
    document_id: str,
    suggestion_id: str,
    content: str,
    action: SuggestionCommentAction | None = None,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Reply to a suggestion thread, optionally resolving or reopening it."""

    def invoke() -> dict[str, Any]:
        """Forward the reply text, optional thread action, and revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().reply_to_suggestion(
            document_id,
            suggestion_id,
            content,
            action=action,
            **revision_kwargs,
        )

    return _suggestion_call('reply_to_suggestion', invoke)


@mcp.tool()
def update_suggestion_reply(
    document_id: str,
    suggestion_id: str,
    post_id: str,
    content: str,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Replace the text of one reply on a suggestion thread."""

    def invoke() -> dict[str, Any]:
        """Forward the reply identity, replacement text, and revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().update_suggestion_reply(
            document_id,
            suggestion_id,
            post_id,
            content,
            **revision_kwargs,
        )

    return _suggestion_call('update_suggestion_reply', invoke)


@mcp.tool()
def delete_suggestion_reply(
    document_id: str,
    suggestion_id: str,
    post_id: str,
    required_revision_id: RequiredRevisionId | None = None,
) -> str:
    """Delete one reply the caller authored on a suggestion thread."""

    def invoke() -> dict[str, Any]:
        """Forward the reply identity and optional revision check."""
        normalized_revision_id = _validate_revision_id(required_revision_id)
        revision_kwargs = {'required_revision_id': normalized_revision_id} if normalized_revision_id is not None else {}
        return get_client().delete_suggestion_reply(
            document_id,
            suggestion_id,
            post_id,
            **revision_kwargs,
        )

    return _suggestion_call('delete_suggestion_reply', invoke)


@mcp.tool()
def export(document_id: str, mime_type: ExportMimeType = 'application/pdf', async_mode: bool = False) -> str:
    """Export through Drive as base64 JSON, optionally returning a pollable job.

    Explicit async exports immediately use the shared job path. Automatic calls
    return up to ``SYNC_EXPORT_MAX_BYTES`` directly; larger encoded results are
    handed to the same registry to avoid a large initial MCP response.
    """

    def body() -> str:
        """Download and encode one Drive export."""
        normalized_mime_type = validate_export_mime_type(mime_type)
        client = get_drive_client()
        metadata = client.get_file_metadata(document_id)
        filename = export_filename(str(metadata.get('name') or ''), normalized_mime_type)
        content = client.export(document_id, normalized_mime_type)
        return cast(
            str,
            download_json(
                file_id=document_id,
                filename=filename,
                mime_type=normalized_mime_type,
                content=content,
                kind='export',
                document_id=document_id,
            ),
        )

    if async_mode:
        return _call(body, tool='export', soft_timeout_sec=0.0, force_async=True)
    return _call(
        body,
        tool='export',
        defer_result=lambda result: len(result.encode('utf-8')) > SYNC_EXPORT_MAX_BYTES,
    )


@mcp.tool()
def get_thumbnail(
    document_id: str,
    options: str | dict[str, Any] | None = None,
) -> str:
    """Return a protected Drive thumbnail as bounded JSON-safe image bytes."""

    def body() -> str:
        """Validate options and serialize thumbnail bytes without its signed URL."""
        try:
            parsed = ThumbnailOptions.model_validate(_coerce_object(options, 'options'))
        except ValidationError as exc:
            raise _invalid_tool_input(exc) from exc
        thumbnail = get_drive_client().get_thumbnail(
            document_id,
            max_size_bytes=parsed.max_size_bytes,
        )
        content = thumbnail.get('content')
        if not isinstance(content, (bytes, bytearray)):
            raise RuntimeError('malformed Google Drive thumbnail response')
        result = ThumbnailResult(
            document_id=document_id,
            media_type=str(thumbnail.get('media_type') or ''),
            size_bytes=len(content),
            data_base64=base64.b64encode(content).decode('ascii'),
            source={
                'name': str(thumbnail.get('source_name') or ''),
                'mime_type': str(thumbnail.get('source_mime_type') or ''),
            },
        )
        return result.model_dump_json()

    return _call(body, tool='get_thumbnail')


@mcp.tool()
def list_permissions(document_id: DocumentId) -> str:
    """Return a bounded typed summary of Drive permissions for one document."""

    def body() -> str:
        """Validate the id and serialize only documented permission fields."""
        normalized_id = validate_document_id(document_id)
        result = PermissionsSummary.model_validate(get_drive_client().list_permissions(normalized_id))
        return json.dumps({'success': True, **result.model_dump(exclude_none=True)})

    return _call(body, tool='list_permissions')


@mcp.tool()
def get_async_result(job_id: str) -> str:
    """Wait for a prior job and return its original result or polling envelope."""
    started = time.monotonic()

    def body() -> tuple[str, CallStatus]:
        """Map a registry snapshot to payload bytes and call-log status."""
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
        payload, status = _failure_json('api_failure', 'Async result polling failed'), 'fail'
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
    """Serve Google Docs tools through the shared stateless HTTP runner."""
    host = os.environ.get('MCP_HTTP_HOST', '0.0.0.0')  # nosec B104
    port = int(os.environ.get('MCP_HTTP_PORT', '9191'))
    run_http(mcp, host=host, port=port)


if __name__ == '__main__':
    run_server()
