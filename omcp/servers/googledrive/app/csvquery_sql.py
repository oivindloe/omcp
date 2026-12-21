# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Bounded read-only SQL over one local DuckDB snapshot of a Drive CSV source.

Agent SQL never reaches DuckDB unchecked. Every statement is parsed with
sqlglot's DuckDB dialect, restricted to a single query over the snapshot table
``csv`` (plus its own CTEs), and then run on a connection opened read-only with
DuckDB external access disabled, so a parser gap cannot turn into a filesystem
or network read.

Building a snapshot is the one step that legitimately reads a local file, so it
uses a separate writable connection and is only ever pointed at a path the
caller is about to publish atomically.

Row math has two independent bounds: the caller's own SQL ``LIMIT``/``OFFSET``
is preserved inside the query, while the MCP tool cap is applied outside it.
``matched_rows`` is counted from the same query with only the outer paging
removed, so a capped response still reports how much data matched.
"""

import base64
import datetime as dt
import math
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

DEFAULT_RESULT_LIMIT = 100
MAX_RESULT_LIMIT = 1000

#: The only physical table agent SQL may reference.
TABLE_NAME = 'csv'
DIALECT = 'duckdb'

#: Largest blob a single cell may carry before the whole result is refused.
MAX_BINARY_BYTES = 4096

#: Identifies the source-normalization and parsing pipeline that built a
#: snapshot. Cached generations record it and are refused when it no longer
#: matches, because either stage can alter the stored table. Bump this whenever
#: sheet normalization, DuckDB read options, or currency coercion change.
SNAPSHOT_RECIPE = 'null-padded-promoted-sheet-v3'

#: Unsigned US number: grouped thousands (including grouped zero), a plain integer, or zero.
_CURRENCY_NUMBER = r'(?:0(?:,\d{3})*|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?'
#: DuckDB DECIMAL precision ceiling. A wider value stays VARCHAR.
_DECIMAL_PRECISION = 38
#: One trimmed cell. Decoration is `$`, thousands commas, or accounting parens.
_CURRENCY_CELL = (
    rf'(?:-?\$?\s*{_CURRENCY_NUMBER}'
    rf'|\$\s*-?\s*{_CURRENCY_NUMBER}'
    rf'|\(\s*\$?\s*{_CURRENCY_NUMBER}\s*\)'
    rf'|\$\s*\(\s*{_CURRENCY_NUMBER}\s*\))'
)
#: One decorated value is not enough evidence to rewrite the column.
_MIN_CURRENCY_VALUES = 2
_CURRENCY_DECORATION = r'[\$,(]'

#: Read connections must not touch anything outside the snapshot file itself.
QUERY_CONFIG: dict[str, str | bool | int | float | list[str]] = {
    'enable_external_access': False,
    'autoinstall_known_extensions': False,
    'autoload_known_extensions': False,
    'memory_limit': '256MB',
}

# Statement kinds that must never appear anywhere in the tree, including inside
# a data-modifying CTE. ``Command`` catches everything sqlglot parses as an
# opaque passthrough (``CALL``, ``LOAD``, vendor syntax), which is exactly the
# class of statement we cannot reason about.
_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.DDL,
    exp.DML,
    exp.Command,
    exp.Pragma,
    exp.Set,
    exp.Attach,
    exp.Detach,
    exp.Install,
    exp.Use,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Cache,
    exp.Uncache,
    exp.Export,
    exp.Grant,
    exp.Analyze,
    exp.Describe,
    exp.Refresh,
)

# Reader/loader functions are rejected by name as well as by config, because a
# future DuckDB extension could add a reader we have not enumerated.
_EXTERNAL_FUNCTION_NAMES = frozenset(
    {
        'glob',
        'load',
        'install',
        'attach',
        'detach',
        'sniff_csv',
        'getenv',
        'shell',
        'system',
        'duckdb_settings',
        'duckdb_extensions',
    },
)
_EXTERNAL_FUNCTION_PREFIXES = ('read_', 'scan_')
_EXTERNAL_FUNCTION_SUFFIXES = ('_scan', '_auto')


class CsvQueryError(Exception):
    """Base failure for snapshot building and snapshot querying."""


class CsvQueryBuildError(CsvQueryError):
    """A bounded CSV source could not be converted into a DuckDB snapshot."""


class CsvQueryValidationError(CsvQueryError, ValueError):
    """The caller's SQL, limit, or timeout is not acceptable."""


class CsvQueryTypeError(CsvQueryError):
    """A DuckDB binder or conversion failure, with the full engine text.

    The operator log uses this string. Agents receive only
    :func:`agent_type_message`, plus snapshot columns and a hint when those
    are known. ``columns`` is filled by the query runner after the failure.
    """

    def __init__(self, message: str) -> None:
        """Store the engine text and an empty column list for the envelope."""
        super().__init__(message)
        self.columns: list[ColumnType] = []


TYPE_REASON_MAX_CHARS = 400


def agent_type_message(exc: CsvQueryTypeError) -> str:
    """Return the first DuckDB line, collapsed and capped at 400 characters.

    Assumes ``exc`` is ``query could not be run:`` plus the engine message.
    Lines after the first hold the candidate-function list and the ``LINE 1:``
    SQL excerpt, and are omitted.
    """
    text = str(exc)
    prefix = 'query could not be run: '
    body = text[len(prefix) :] if text.startswith(prefix) else text
    first = body.splitlines()[0] if body.splitlines() else 'query could not be run'
    collapsed = ' '.join(first.split())
    return collapsed[:TYPE_REASON_MAX_CHARS]


def type_mismatch_hint(message: str) -> str | None:
    """Return a short repair for a known binder pattern, or None.

    ``message`` is the engine text, not the caller's SQL. Currency text that
    stayed VARCHAR still needs an explicit cast. A DATE does not accept
    SUBSTRING. Other binder failures, such as an unknown column, get no hint.
    """
    lowered = message.lower()
    if 'substring(date' in lowered:
        return "Use strftime(column, '%Y-%m') for a DATE column. SUBSTRING does not accept DATE."
    if 'sum(varchar)' in lowered or ('varchar' in lowered and 'integer' in lowered):
        return (
            'This text column was not stored as DECIMAL. Strip $, commas, and '
            'accounting parentheses, then TRY_CAST to DOUBLE before SUM or a numeric comparison.'
        )
    return None


class CsvQueryTimeoutError(CsvQueryError):
    """The query was interrupted because it exceeded its wall-clock budget."""


class CsvQueryResultTooLargeError(CsvQueryError):
    """A returned value is too large to encode into the MCP envelope."""


@dataclass(frozen=True)
class QueryResult:
    """Bounded tabular result plus the uncapped number of matching rows."""

    columns: list[str]
    rows: list[list[object]]
    shown_rows: int
    matched_rows: int
    limit: int


def build_database(csv_path: Path, database_path: Path) -> None:
    """Create table ``csv`` in a new DuckDB file from one bounded CSV source.

    Rows shorter than the widest one are padded with NULLs, so a ragged report
    export loads with every column; delimiter, header, and type detection are
    otherwise left to DuckDB. A VARCHAR column whose non-empty cells are all
    the same decorated currency form is then stored as DECIMAL. Snapshots
    built this way are tagged :data:`SNAPSHOT_RECIPE` so older ones are not reused.

    Assumes the caller publishes ``database_path`` atomically afterwards: the
    path must not exist yet, so a generation another query still has open can
    never be rewritten in place. A failed build leaves no partial file behind.
    """
    if not csv_path.is_file():
        raise CsvQueryBuildError(f'csv source is missing: {csv_path.name}')
    if database_path.exists():
        raise CsvQueryBuildError(f'snapshot path already exists: {database_path.name}')

    try:
        connection = duckdb.connect(str(database_path))
    except duckdb.Error as failure:
        _discard_snapshot(database_path)
        raise CsvQueryBuildError(f'csv snapshot could not be built: {failure}') from failure

    failed = True
    try:
        try:
            connection.execute(
                # Report exports (a QuickBooks tab, say) are not rectangular:
                # title and section rows hold a single cell while data rows
                # span every column. Dialect detection cannot explain those
                # widths on its own and either fails outright or settles on a
                # no-delimiter dialect that collapses the tab into one column,
                # so short rows are padded instead. DuckDB's parallel scanner
                # rejects padding whenever a cell contains a newline, which
                # report memos routinely do, hence the single-threaded read.
                f'CREATE TABLE {TABLE_NAME} AS '  # nosec B608 - table name is a constant
                'SELECT * FROM read_csv_auto(?, null_padding=true, parallel=false)',
                [str(csv_path)],
            )
            # Formatted Sheets exports keep `$` and accounting parentheses as
            # text. Rewrite a column only when every non-empty cell agrees.
            _coerce_uniform_currency_columns(connection)
        except duckdb.Error as failure:
            raise CsvQueryBuildError(f'csv snapshot could not be built: {failure}') from failure
        failed = False
    finally:
        try:
            connection.close()
        finally:
            if failed:
                _discard_snapshot(database_path)


@contextmanager
def open_query_connection(database_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    """Open one snapshot read-only with external access disabled and 256 MB RAM.

    Exposed so callers (and tests) can assert the sandbox independently of the
    SQL validation layer; both must hold on their own. The memory limit is
    defense in depth against expensive valid queries, not a substitute for the
    parser allowlist or wall-clock deadline.
    """
    if not database_path.is_file():
        raise CsvQueryError(f'snapshot is missing: {database_path.name}')
    try:
        connection = duckdb.connect(str(database_path), read_only=True, config=QUERY_CONFIG)
    except duckdb.Error as failure:
        raise CsvQueryError(f'snapshot could not be opened: {failure}') from failure
    try:
        yield connection
    finally:
        connection.close()


def execute_query(
    database_path: Path,
    sql: str,
    *,
    limit: int = DEFAULT_RESULT_LIMIT,
    timeout_sec: float,
) -> QueryResult:
    """Run one validated query read-only and cap rows without capping totals.

    The timeout covers both the matching-row count and the bounded row fetch,
    since the caller only cares about total wall clock for the tool call.
    """
    checked_limit = _validated_limit(limit)
    checked_timeout = _validated_timeout(timeout_sec)
    statement = _parse_single_query(sql)
    _reject_unsafe_nodes(statement)

    original_sql = statement.sql(dialect=DIALECT)
    uncapped_sql = _without_outer_paging(statement).sql(dialect=DIALECT)

    with (
        open_query_connection(database_path) as connection,
        _deadline(
            connection,
            checked_timeout,
        ) as expired,
    ):
        try:
            matched_rows = _fetch_matched_rows(connection, uncapped_sql, expired)
            columns, rows = _fetch_bounded_rows(connection, original_sql, checked_limit, expired)
        except CsvQueryTypeError as failure:
            _attach_column_types(connection, failure, expired)
            raise

    return QueryResult(
        columns=columns,
        rows=rows,
        shown_rows=len(rows),
        matched_rows=matched_rows,
        limit=checked_limit,
    )


@dataclass(frozen=True)
class ColumnType:
    """One snapshot column in table order."""

    name: str
    type: str


def _attach_column_types(
    connection: duckdb.DuckDBPyConnection,
    failure: CsvQueryTypeError,
    expired: threading.Event,
) -> None:
    """Copy snapshot column types onto a binder failure for the agent envelope.

    A failed statement leaves the connection usable for this internal PRAGMA.
    If that read itself fails, the original type failure is still raised.
    """
    try:
        cursor = _run(connection, "PRAGMA table_info('csv')", [], expired)
        rows = cursor.fetchall()
    except CsvQueryError:
        return
    failure.columns = [ColumnType(name=str(row[1]), type=str(row[2])) for row in rows]


def read_column_types(database_path: Path, *, timeout_sec: float) -> list[ColumnType]:
    """Return snapshot column names and DuckDB types in table order.

    This is an internal ``PRAGMA``, not agent SQL, so the statement allowlist
    does not apply. Assumes ``database_path`` is a snapshot this module built.
    """
    checked_timeout = _validated_timeout(timeout_sec)
    with open_query_connection(database_path) as connection, _deadline(connection, checked_timeout) as expired:
        cursor = _run(connection, "PRAGMA table_info('csv')", [], expired)
        rows = cursor.fetchall()
    # table_info columns are cid, name, type, notnull, dflt_value, pk.
    return [ColumnType(name=str(row[1]), type=str(row[2])) for row in rows]


def _quote_ident(name: str) -> str:
    """Return one DuckDB quoted identifier. Column names come from the CSV header."""
    return '"' + name.replace('"', '""') + '"'


def _normalized_currency_sql(ident: str) -> str:
    """Return SQL that strips currency decoration down to a decimal literal.

    Assumes ``ident`` is already a quoted identifier. The caller only uses this
    after every non-empty cell matched :data:`_CURRENCY_CELL`. Spaces that the
    grammar allows around ``$`` and parentheses are removed so the sign stays
    next to the digits.
    """
    stripped = f"REPLACE(REPLACE(REPLACE(REPLACE(TRIM({ident}), '$', ''), ',', ''), '(', '-'), ')', '')"
    return f"regexp_replace({stripped}, '\\s+', '', 'g')"


def _coerce_uniform_currency_columns(connection: duckdb.DuckDBPyConnection) -> None:
    """Store uniform decorated currency text as DECIMAL.

    DuckDB leaves `$10.00` and `(1,234.50)` as VARCHAR. A column is rewritten
    only when at least two cells are non-empty, every non-empty cell matches
    one US currency grammar, and at least one cell is decorated. A label, a
    lone value, a leading zero, or mixed `1,234.56` / `1.234,56` stays text.
    Plain undecorated numbers stay as DuckDB inferred them, so an identifier
    that happens to be numeric text is not summed by accident.
    """
    names = connection.execute(
        "SELECT name FROM pragma_table_info(?) WHERE type = 'VARCHAR'",
        [TABLE_NAME],
    ).fetchall()
    for (name,) in names:
        column = str(name)
        if _column_is_uniform_currency(connection, column):
            _alter_currency_column(connection, column)


def _column_is_uniform_currency(connection: duckdb.DuckDBPyConnection, name: str) -> bool:
    """Return whether every non-empty cell in ``name`` is the same currency form."""
    ident = _quote_ident(name)
    row = connection.execute(
        f'SELECT '  # nosec B608 - identifier is quoted; table name is a constant
        f'count(*) FILTER (WHERE value IS NOT NULL AND trim(value) <> \'\'), '
        f'count(*) FILTER (WHERE value IS NOT NULL AND trim(value) <> \'\' '
        f'AND NOT regexp_full_match(trim(value), ?)), '
        f'count(*) FILTER (WHERE value IS NOT NULL AND trim(value) <> \'\' '
        f'AND regexp_matches(value, ?)) '
        f'FROM (SELECT {ident} AS value FROM {TABLE_NAME})',
        [_CURRENCY_CELL, _CURRENCY_DECORATION],
    ).fetchone()
    if row is None:
        return False
    nonempty, bad, decorated = (int(row[0]), int(row[1]), int(row[2]))
    return nonempty >= _MIN_CURRENCY_VALUES and bad == 0 and decorated >= 1


def _alter_currency_column(connection: duckdb.DuckDBPyConnection, name: str) -> None:
    """Replace one qualified VARCHAR column with DECIMAL at the observed scale.

    A value that still will not fit, or a cast DuckDB rejects, leaves the
    column as text. One bad column must not discard the rest of the snapshot.
    """
    ident = _quote_ident(name)
    norm = _normalized_currency_sql(ident)
    stats = connection.execute(
        f'SELECT '  # nosec B608 - identifier is quoted; table name is a constant
        f"COALESCE(MAX(length(split_part({norm}, '.', 2))), 0), "
        f"COALESCE(MAX(length(replace(split_part({norm}, '.', 1), '-', ''))), 0) "
        f"FROM {TABLE_NAME} WHERE {ident} IS NOT NULL AND trim({ident}) <> ''",
    ).fetchone()
    scale = int(stats[0]) if stats is not None else 0
    integer_digits = int(stats[1]) if stats is not None else 0
    # A long fractional part or a coefficient past DECIMAL(38) stays text.
    if scale > 18 or integer_digits + scale > _DECIMAL_PRECISION:
        return
    try:
        connection.execute(
            f'ALTER TABLE {TABLE_NAME} ALTER COLUMN {ident} '  # nosec B608
            f'SET DATA TYPE DECIMAL({_DECIMAL_PRECISION}, {scale}) '
            f'USING CAST({norm} AS DECIMAL({_DECIMAL_PRECISION}, {scale}))',
        )
    except duckdb.Error:
        return


def _discard_snapshot(database_path: Path) -> None:
    """Remove a half-written snapshot and its write-ahead log, ignoring absence."""
    database_path.unlink(missing_ok=True)
    database_path.with_suffix(database_path.suffix + '.wal').unlink(missing_ok=True)


def _validated_limit(limit: int) -> int:
    """Return a plain int row cap within bounds, refusing bools and other types."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise CsvQueryValidationError('limit must be an integer')
    if not 1 <= limit <= MAX_RESULT_LIMIT:
        raise CsvQueryValidationError(f'limit must be between 1 and {MAX_RESULT_LIMIT}')
    return limit


def _validated_timeout(timeout_sec: float) -> float:
    """Return a positive finite wall-clock budget in seconds."""
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise CsvQueryValidationError('timeout_sec must be a number')
    timeout = float(timeout_sec)
    if not math.isfinite(timeout) or timeout <= 0:
        raise CsvQueryValidationError('timeout_sec must be greater than zero')
    return timeout


def _parse_single_query(sql: str) -> exp.Query:
    """Parse exactly one statement rooted in SELECT or UNION.

    A WITH clause is attached to its SELECT/UNION root in sqlglot. Transparent
    parentheses produce ``Subquery`` wrappers, which are accepted only when
    they recursively unwrap to one of those permitted roots.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise CsvQueryValidationError('sql must be one non-empty query statement')
    try:
        parsed = sqlglot.parse(sql, read=DIALECT)
    except SqlglotError as failure:
        raise CsvQueryValidationError(f'sql could not be parsed: {failure}') from failure

    statements = [statement for statement in parsed if statement is not None]
    if len(statements) != 1:
        raise CsvQueryValidationError('exactly one SQL statement is allowed per call')

    statement = statements[0]
    if not isinstance(statement, exp.Query):
        raise CsvQueryValidationError('only SELECT, WITH, and UNION queries are allowed')
    _require_permitted_query(statement)
    return statement


def _reject_unsafe_nodes(statement: exp.Query) -> None:
    """Refuse unsafe query families, relations, mutations, and external readers."""
    cte_names = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)}
    for node in statement.walk():
        if isinstance(node, exp.With) and node.args.get('recursive'):
            raise CsvQueryValidationError('recursive CTEs are not allowed')
        if isinstance(node, _FORBIDDEN_NODES):
            raise CsvQueryValidationError('only read-only queries are allowed')
        if isinstance(node, exp.Query):
            _require_permitted_query(node)
        if isinstance(node, (exp.From, exp.Join)):
            _reject_relation(node.this, cte_names)
        elif isinstance(node, exp.Func):
            _reject_external_function(node)


def _require_permitted_query(query: exp.Query) -> None:
    """Require a SELECT/UNION, allowing only transparent Subquery wrappers."""
    unwrapped = query
    while isinstance(unwrapped, exp.Subquery):
        if not isinstance(unwrapped.this, exp.Query):
            raise CsvQueryValidationError('only SELECT, WITH, and UNION queries are allowed')
        unwrapped = unwrapped.this
    if not isinstance(unwrapped, (exp.Select, exp.Union)):
        raise CsvQueryValidationError('only SELECT, WITH, and UNION queries are allowed')


def _reject_relation(relation: exp.Expression, cte_names: set[str]) -> None:
    """Allow a physical csv/CTE table or a nested permitted query as a relation."""
    if isinstance(relation, exp.Table):
        _reject_foreign_table(relation, cte_names)
        return
    if isinstance(relation, exp.Query):
        _require_permitted_query(relation)
        return
    raise CsvQueryValidationError(
        f'FROM and JOIN sources must be table {TABLE_NAME}, a CTE, or a nested query',
    )


def _reject_foreign_table(table: exp.Table, cte_names: set[str]) -> None:
    """Allow only the snapshot table and the query's own CTE names as sources."""
    if not isinstance(table.this, exp.Identifier):
        # A non-identifier source is a table function such as read_csv(...).
        raise CsvQueryValidationError(f'table functions are not allowed; query table {TABLE_NAME}')

    name = table.name.lower()
    catalog = table.catalog.lower()
    database = table.db.lower()
    if name in cte_names and not catalog and not database:
        return
    if catalog or database not in ('', 'main') or name != TABLE_NAME:
        raise CsvQueryValidationError(f'only table {TABLE_NAME} may be queried')


def _reject_external_function(function: exp.Func) -> None:
    """Refuse functions that read files, URLs, extensions, or process state."""
    name = _function_name(function)
    if (
        name in _EXTERNAL_FUNCTION_NAMES
        or name.startswith(_EXTERNAL_FUNCTION_PREFIXES)
        or name.endswith(_EXTERNAL_FUNCTION_SUFFIXES)
    ):
        raise CsvQueryValidationError(f'function {name} is not allowed')


def _function_name(function: exp.Func) -> str:
    """Return the lowercase call name for both known and anonymous functions."""
    if isinstance(function.this, str):
        # Anonymous calls (syntax sqlglot does not model) carry their own name.
        return function.this.lower()
    name: Any = function.sql_name()  # type: ignore[no-untyped-call]
    return str(name).lower()


def _logical_outer_query(query: exp.Query) -> exp.Query:
    """Return the query behind transparent top-level parentheses.

    Assumes ``query`` is already a permitted SELECT/UNION, possibly wrapped in
    one or more ``Subquery`` nodes. Nested derived tables and CTEs are not
    unwrapped here.
    """
    current = query
    while isinstance(current, exp.Subquery) and isinstance(current.this, exp.Query):
        current = current.this
    return current


def _without_outer_paging(statement: exp.Query) -> exp.Query:
    """Copy the query with only the logical outer LIMIT/OFFSET removed.

    Transparent top-level parentheses are unwrapped before stripping so a
    parenthesized SELECT still loses its outer paging. Inner paging inside
    derived tables and CTEs is part of the match and is left alone.
    """
    uncapped = statement.copy()
    logical = _logical_outer_query(uncapped)
    logical.set('limit', None)
    logical.set('offset', None)
    return uncapped


@contextmanager
def _deadline(connection: duckdb.DuckDBPyConnection, timeout_sec: float) -> Iterator[threading.Event]:
    """Interrupt the connection once the budget expires, always releasing the timer.

    Yields an event that is set when the timer fired, which lets callers tell an
    interrupt apart from an unrelated DuckDB failure.
    """
    expired = threading.Event()

    def _interrupt() -> None:
        """Mark the deadline as reached and cancel whatever DuckDB is running."""
        expired.set()
        connection.interrupt()

    timer = threading.Timer(timeout_sec, _interrupt)
    timer.name = 'csvquery-deadline'
    timer.daemon = True
    timer.start()
    try:
        yield expired
    finally:
        timer.cancel()
        timer.join()


def _fetch_matched_rows(
    connection: duckdb.DuckDBPyConnection,
    uncapped_sql: str,
    expired: threading.Event,
) -> int:
    """Count every row the query matches once its outer paging is removed."""
    rows = _run(
        connection,
        f'SELECT count(*) AS matched_rows FROM ({uncapped_sql}) AS matched',  # nosec B608 - validated AST
        [],
        expired,
    ).fetchall()
    return int(rows[0][0]) if rows else 0


def _fetch_bounded_rows(
    connection: duckdb.DuckDBPyConnection,
    original_sql: str,
    limit: int,
    expired: threading.Event,
) -> tuple[list[str], list[list[object]]]:
    """Return JSON-safe rows for the caller's query under the outer tool cap."""
    cursor = _run(
        connection,
        f'SELECT * FROM ({original_sql}) AS bounded LIMIT ?',  # nosec B608 - validated AST
        [limit],
        expired,
    )
    columns = [str(column[0]) for column in cursor.description or []]
    rows = [[_json_safe(value) for value in row] for row in cursor.fetchall()]
    return columns, rows


def _run(
    connection: duckdb.DuckDBPyConnection,
    sql: str,
    parameters: Sequence[object],
    expired: threading.Event,
) -> duckdb.DuckDBPyConnection:
    """Execute one internal statement, mapping DuckDB failures to module failures.

    Agent SQL must already be a validated AST; only the row cap is bound as a
    parameter. This module may also pass its own fixed statements, such as
    ``PRAGMA table_info``.
    """
    if expired.is_set():
        # The deadline passed between statements, so DuckDB was never asked to
        # run this one and cannot raise the interrupt itself.
        raise CsvQueryTimeoutError('query exceeded its time budget')
    try:
        return connection.execute(sql, list(parameters))
    except duckdb.Error as failure:
        if expired.is_set():
            raise CsvQueryTimeoutError('query exceeded its time budget') from failure
        if isinstance(failure, (duckdb.BinderException, duckdb.ConversionException)):
            raise CsvQueryTypeError(f'query could not be run: {failure}') from failure
        if isinstance(
            failure,
            (
                duckdb.CatalogException,
                duckdb.ParserException,
                duckdb.InvalidInputException,
                duckdb.NotImplementedException,
                duckdb.PermissionException,
            ),
        ):
            raise CsvQueryValidationError(f'query could not be run: {failure}') from failure
        raise CsvQueryError(f'query failed: {failure}') from failure


def _json_safe(value: Any) -> object:
    """Convert one DuckDB value into something the JSON envelope can encode.

    Temporal, decimal, and UUID values become strings; binary becomes bounded
    base64 so raw bytes never reach the envelope.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _encoded_binary(bytes(value))
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)


def _encoded_binary(raw: bytes) -> str:
    """Return bounded base64 for a blob, refusing values too large to inline."""
    if len(raw) > MAX_BINARY_BYTES:
        raise CsvQueryResultTooLargeError(
            f'binary value of {len(raw)} bytes exceeds the {MAX_BINARY_BYTES} byte cell limit',
        )
    return base64.b64encode(raw).decode('ascii')
