# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Coordinate Drive CSV sources, generation snapshots, and bounded SQL."""

import csv
import io
import json
import math
import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ContextManager, Literal, cast

from drive_media import (  # pylint: disable=import-error
    DriveMediaRequest,
    fetch_drive_media,
)
from sheets_tab_csv import (  # pylint: disable=import-error
    SheetCsv,
    SheetIdentity,
    fetch_sheet_csv,
    resolve_sheet_identity,
)

from .auth import get_auth_request, get_credentials, get_sheets_service
from .csvquery_cache import RemoteSnapshot, SnapshotHandle, cache_root, snapshot
from .csvquery_sql import (
    DEFAULT_RESULT_LIMIT,
    QueryResult,
    build_database,
    execute_query,
    read_column_types,
)
from .drive_client import DriveClient, download_max_bytes, get_drive_client

CSV_MIME_TYPE = 'text/csv'
TSV_MIME_TYPE = 'text/tab-separated-values'
SHEETS_MIME_TYPE = 'application/vnd.google-apps.spreadsheet'
TSV_EXTENSION = '.tsv'
# Drive stores uploaded TSV files under whatever type the uploader sent, which
# is routinely a generic text or binary type rather than the registered TSV one.
# The extension is trusted only for those carrier types, so an unrelated format
# (a PDF named ``report.tsv``) is still refused.
TSV_CARRIER_MIME_TYPES = frozenset({TSV_MIME_TYPE, 'text/plain', 'application/octet-stream'})
DEFAULT_TIMEOUT_SEC = 300.0

SnapshotFn = Callable[..., ContextManager[SnapshotHandle]]
BuildDatabaseFn = Callable[[Path, Path], None]
ExecuteQueryFn = Callable[..., QueryResult]
SheetFetcher = Callable[..., SheetCsv]
SheetResolver = Callable[..., SheetIdentity]
MediaFetcher = Callable[[DriveMediaRequest, int], bytes]


def csvquery_timeout_sec() -> float:
    """Return the positive finite query deadline from query or Drive settings."""
    query_raw = os.environ.get('GOOGLE_DRIVE_CSVQUERY_TIMEOUT_SEC', '').strip()
    drive_raw = os.environ.get('GOOGLE_DRIVE_TIMEOUT_SEC', '').strip()
    raw = query_raw or drive_raw
    label = 'GOOGLE_DRIVE_CSVQUERY_TIMEOUT_SEC' if query_raw else 'GOOGLE_DRIVE_TIMEOUT_SEC'
    if not raw:
        return DEFAULT_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{label} must be a positive number of seconds, got {raw!r}') from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f'{label} must be a positive number of seconds, got {raw!r}')
    return value


def _fetch_media(request: DriveMediaRequest, max_size_bytes: int) -> bytes:
    """Download one bounded Drive media source with Drive authentication."""
    return cast(
        bytes,
        fetch_drive_media(
            request,
            max_size_bytes=max_size_bytes,
            credentials_factory=get_credentials,
            auth_request_factory=get_auth_request,
            environment_prefix='GOOGLE_DRIVE',
        ),
    )


def _optional_string(metadata: dict[str, object], key: str) -> str | None:
    """Return an optional normalized metadata string."""
    value = metadata.get(key)
    return cast(str | None, value)


def _remote(
    metadata: dict[str, object],
    *,
    sheet_id: int | None = None,
    sheet_title: str | None = None,
) -> RemoteSnapshot:
    """Build the immutable cache identity from normalized Drive metadata."""
    return RemoteSnapshot(
        file_id=cast(str, metadata['file_id']),
        name=cast(str, metadata['name']),
        mime_type=cast(str, metadata['mime_type']),
        modified_time=cast(str, metadata['modified_time']),
        md5_checksum=_optional_string(metadata, 'md5_checksum'),
        version=_optional_string(metadata, 'version'),
        sheet_id=sheet_id,
        sheet_title=sheet_title,
    )


SourceKind = Literal['csv', 'tsv', 'sheet']


def _source_kind(mime_type: str, name: str) -> SourceKind | None:
    """Classify one Drive file as ``csv``, ``tsv``, ``sheet``, or unsupported.

    ``mime_type`` is compared case-insensitively because Drive echoes whatever
    casing the uploader sent. Unsupported sources return ``None`` so the caller
    can refuse them before any fetch.
    """
    normalized = mime_type.strip().lower()
    if normalized == SHEETS_MIME_TYPE:
        return 'sheet'
    if normalized == TSV_MIME_TYPE:
        return 'tsv'
    if normalized in TSV_CARRIER_MIME_TYPES and name.lower().endswith(TSV_EXTENSION):
        return 'tsv'
    if normalized == CSV_MIME_TYPE:
        return 'csv'
    return None


def _tsv_as_csv(data: bytes) -> bytes:
    """Convert UTF-8 TSV bytes into canonical CSV before DuckDB inference."""
    source = io.StringIO(data.decode('utf-8'), newline='')
    target = io.StringIO(newline='')
    writer = csv.writer(target, lineterminator='\r\n')
    writer.writerows(csv.reader(source, delimiter='\t'))
    return target.getvalue().encode('utf-8')


def _populated_width(row: list[str]) -> int:
    """Return the one-based position of a row's last non-empty cell."""
    for index in range(len(row), 0, -1):
        if row[index - 1] != '':
            return index
    return 0


def _promote_sheet_header(data: bytes) -> bytes:
    """Drop a native Sheet's narrow preamble before its first widest row.

    Google Sheets CSV bytes are emitted by :func:`fetch_sheet_csv`, so their
    dialect is known. A QuickBooks-style report starts with one-cell title rows
    and introduces its real columns later. The first row reaching the maximum
    populated record width is promoted to the header. Records after it are
    preserved without a row-level transform, including sparse account-section
    rows, though promotion re-encodes their CSV representation. Ordinary
    Sheets already start at maximum width and return byte-for-byte unchanged.
    """
    text = data.decode('utf-8')
    header_index = 0
    widest = 0
    for index, row in enumerate(csv.reader(io.StringIO(text, newline=''))):
        width = _populated_width(row)
        if width > widest:
            widest = width
            header_index = index
    if header_index == 0 or widest < 2:
        return data

    source = csv.reader(io.StringIO(text, newline=''))
    target = io.StringIO(newline='')
    writer = csv.writer(target, lineterminator='\r\n')
    for index, row in enumerate(source):
        if index >= header_index:
            writer.writerow(row)
    return target.getvalue().encode('utf-8')


def _persisted_sheet_identity(file_id: str, selector: str | int) -> tuple[int, str] | None:
    """Resolve a tab from published cache metadata without a Sheets API read."""
    if isinstance(selector, bool):
        return None
    wanted_id: int | None = selector if isinstance(selector, int) else None
    wanted_title: str | None = None
    if isinstance(selector, str):
        normalized = selector.strip()
        wanted_id = int(normalized) if normalized.isdecimal() else None
        wanted_title = None if wanted_id is not None else normalized

    root = cache_root()
    try:
        key_directories = tuple(root.iterdir())
    except OSError:
        return None
    for key_directory in key_directories:
        try:
            generation = os.readlink(key_directory / 'current')
            if not generation.startswith('gen-') or not generation.removeprefix('gen-').isdecimal():
                continue
            metadata = json.loads((key_directory / f'{generation}.meta.json').read_text(encoding='utf-8'))
        except OSError:
            continue
        except ValueError:
            continue
        if not isinstance(metadata, dict) or metadata.get('file_id') != file_id:
            continue
        sheet_id = metadata.get('sheet_id')
        title = metadata.get('sheet_title')
        if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or not isinstance(title, str) or not title:
            continue
        if wanted_id == sheet_id or wanted_title == title:
            return sheet_id, title
    return None


class CsvQueryClient:
    """Coordinate remote freshness, local snapshots, and bounded SQL."""

    def __init__(
        self,
        *,
        drive_client: DriveClient | Any | None = None,
        sheets: Any | None = None,
        media_fetcher: MediaFetcher | None = None,
        sheet_fetcher: SheetFetcher | None = None,
        sheet_resolver: SheetResolver | None = None,
        snapshot_fn: SnapshotFn = snapshot,
        build_database_fn: BuildDatabaseFn = build_database,
        execute_query_fn: ExecuteQueryFn = execute_query,
    ) -> None:
        """Accept replaceable Google, cache, and SQL boundaries for tests."""
        self._drive_client = drive_client
        self._sheets = sheets
        self._media_fetcher = media_fetcher or _fetch_media
        self._sheet_fetcher = sheet_fetcher or fetch_sheet_csv
        self._sheet_resolver = sheet_resolver or resolve_sheet_identity
        self._snapshot = snapshot_fn
        self._build_database = build_database_fn
        self._execute_query = execute_query_fn
        # Once a title has been resolved, unchanged calls can select the cache
        # without repeating Sheets reads in this long-lived client.
        self._sheet_identities: dict[tuple[str, str], tuple[int, str]] = {}

    @property
    def drive_client(self) -> DriveClient | Any:
        """Return the Drive metadata client, creating it lazily in production."""
        if self._drive_client is None:
            self._drive_client = get_drive_client()
        return self._drive_client

    @property
    def sheets(self) -> Any:
        """Return the Sheets discovery service, creating it lazily in production."""
        if self._sheets is None:
            self._sheets = get_sheets_service()
        return self._sheets

    def _remember_sheet(self, file_id: str, selector: str | int, sheet_id: int, title: str) -> None:
        """Map caller and canonical selectors to one resolved tab identity."""
        identity = (sheet_id, title)
        self._sheet_identities[(file_id, str(selector))] = identity
        self._sheet_identities[(file_id, str(sheet_id))] = identity
        self._sheet_identities[(file_id, title)] = identity

    def _sheet_identity(self, file_id: str, selector: str | int) -> tuple[int, str]:
        """Resolve one tab's cache identity without reading a single cell.

        Locally published metadata answers first — that is what keeps a cache
        hit free of Sheets traffic — and only a selector this instance has never
        seen falls back to a metadata-only Google lookup. Cell values are read
        exclusively during a refresh.
        """
        selector_key = str(selector)
        known = self._sheet_identities.get((file_id, selector_key))
        if known is None:
            known = _persisted_sheet_identity(file_id, selector)
        if known is None:
            resolved = self._sheet_resolver(self.sheets, file_id, selector)
            known = (resolved.sheet_id, resolved.title)
        self._remember_sheet(file_id, selector, known[0], known[1])
        return known

    @staticmethod
    def _refuse_oversize_declaration(metadata: dict[str, object], max_bytes: int) -> None:
        """Refuse a download Drive already reports as larger than the hard cap.

        Only called from a refresh: the streaming fetch enforces the same cap,
        so this is a shortcut that avoids starting a hopeless transfer, never a
        reason to reject a snapshot that is already on disk.
        """
        raw_size = metadata.get('size')
        if isinstance(raw_size, str) and raw_size.isdigit() and int(raw_size) > max_bytes:
            raise ValueError('download_too_large:Drive download exceeds the configured hard size limit')

    def _build_snapshot(self, database_path: Path, source: bytes) -> None:
        """Build a database from temporary source bytes and always remove them."""
        source_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix='csvquery-', suffix='.csv', delete=False) as source_file:
                source_file.write(source)
                source_path = Path(source_file.name)
            self._build_database(source_path, database_path)
        finally:
            if source_path is not None:
                source_path.unlink(missing_ok=True)

    @contextmanager
    def _open_snapshot(
        self,
        file_id: str,
        sheet: str | int | None,
    ) -> Iterator[tuple[SnapshotHandle, dict[str, object], int | None, str | None, float]]:
        """Yield the cached snapshot for one CSV, TSV, or spreadsheet tab.

        Sheet is required for a native spreadsheet and rejected for an upload.
        A cache hit does not download. Settings are validated before a rebuild.
        """
        metadata = self.drive_client.csvquery_metadata(file_id)
        kind = _source_kind(cast(str, metadata['mime_type']), cast(str, metadata['name']))
        # Settings are validated up front so an unusable environment fails
        # before a rebuild spends a download on a query that cannot run.
        max_bytes = download_max_bytes()
        timeout_sec = csvquery_timeout_sec()
        selected_sheet = sheet is not None and not (isinstance(sheet, str) and not sheet.strip())
        sheet_id: int | None = None
        sheet_title: str | None = None

        if kind in {'csv', 'tsv'}:
            if selected_sheet:
                raise ValueError('invalid_input:sheet is only valid for a native Google spreadsheet')
        elif kind == 'sheet':
            if not selected_sheet:
                raise ValueError('invalid_input:sheet is required for a native Google spreadsheet')
            sheet_id, sheet_title = self._sheet_identity(file_id, cast(str | int, sheet))
        else:
            raise ValueError('invalid_input:file_id must identify an uploaded CSV/TSV or native Google spreadsheet')

        remote = _remote(metadata, sheet_id=sheet_id, sheet_title=sheet_title)

        def refresh(database_path: Path) -> RemoteSnapshot | None:
            """Fetch the selected source only when the cache requires a rebuild.

            Returns the identity actually observed while fetching, so a tab
            renamed since the last snapshot is republished under the same key.
            """
            nonlocal sheet_title
            if kind == 'sheet':
                fetched = self._sheet_fetcher(self.sheets, file_id, cast(int, sheet_id), max_bytes=max_bytes)
                if fetched.sheet_id != sheet_id:
                    raise RuntimeError('resolved Google Sheets tab identity changed')
                source = _promote_sheet_header(fetched.data)
                sheet_title = fetched.title
                self._remember_sheet(file_id, cast(str | int, sheet), fetched.sheet_id, fetched.title)
            else:
                # Drive's declared size is only trustworthy enough to skip a
                # download that is already known to be too large; it never
                # decides whether an existing snapshot may be reused.
                self._refuse_oversize_declaration(metadata, max_bytes)
                source = self._media_fetcher(DriveMediaRequest.media(file_id), max_bytes)
                if kind == 'tsv':
                    source = _tsv_as_csv(source)
            self._build_snapshot(database_path, source)
            return _remote(metadata, sheet_id=sheet_id, sheet_title=sheet_title)

        with self._snapshot(remote, refresh=refresh) as handle:
            yield handle, metadata, sheet_id, sheet_title, timeout_sec

    def query(
        self,
        file_id: str,
        sql: str,
        sheet: str | int | None = None,
        limit: int = DEFAULT_RESULT_LIMIT,
    ) -> dict[str, object]:
        """Run one SQL statement against a reusable Drive-backed snapshot."""
        with self._open_snapshot(file_id, sheet) as (handle, metadata, sheet_id, sheet_title, timeout_sec):
            result = self._execute_query(
                handle.database_path,
                sql,
                limit=limit,
                timeout_sec=timeout_sec,
            )

        response: dict[str, object] = {
            'file_id': cast(str, metadata['file_id']),
            'name': cast(str, metadata['name']),
            'mime_type': cast(str, metadata['mime_type']),
            'snapshot_at': handle.snapshot_at,
            'remote_modified': cast(str, metadata['modified_time']),
            'cache': handle.cache,
            'columns': result.columns,
            'rows': result.rows,
            'shown_rows': result.shown_rows,
            'matched_rows': result.matched_rows,
            'limit': result.limit,
        }
        if sheet_id is not None:
            response['sheet'] = sheet_title or str(sheet_id)
            response['sheet_id'] = sheet_id
        return response

    def schema(self, file_id: str, sheet: str | int | None = None) -> dict[str, object]:
        """Return column names and DuckDB types for one reusable snapshot."""
        with self._open_snapshot(file_id, sheet) as (handle, metadata, sheet_id, sheet_title, timeout_sec):
            columns = read_column_types(handle.database_path, timeout_sec=timeout_sec)
            response: dict[str, object] = {
                'file_id': cast(str, metadata['file_id']),
                'name': cast(str, metadata['name']),
                'mime_type': cast(str, metadata['mime_type']),
                'snapshot_at': handle.snapshot_at,
                'remote_modified': cast(str, metadata['modified_time']),
                'cache': handle.cache,
                'columns': [{'name': column.name, 'type': column.type} for column in columns],
            }
        if sheet_id is not None:
            response['sheet'] = sheet_title or str(sheet_id)
            response['sheet_id'] = sheet_id
        return response


def get_csvquery_client() -> CsvQueryClient:
    """Build one query client with production Google and cache adapters."""
    return CsvQueryClient()
