# csvquery guide

## Inference

DuckDB exposes the snapshot as table **`csv`**. Column types are inferred when the
snapshot is built and stay fixed until the Drive file generation changes (new
`modifiedTime`, `md5Checksum`, or `version`). They are **not** all strings: dates
often become `DATE`. A `VARCHAR` column whose every non-empty cell is the same
decorated currency form (`$`, thousands commas, or accounting parentheses, at
least two cells) is stored as `DECIMAL`. A label, a single value, a leading
zero, or mixed decimal styles leaves the column as `VARCHAR`.

Call **`csvquery_schema`** with the same `file_id` and `sheet` as your query to
see names and DuckDB types for the current snapshot.

## Seeing types

Probe a column before aggregating or comparing:

```sql
SELECT typeof("Amount") AS amount_type FROM csv LIMIT 1
```

## Dates

A `DATE` column does not accept `SUBSTRING`. Group or filter by month with:

```sql
strftime("Transaction date", '%Y-%m')
```

Use that expression in `SELECT`, `GROUP BY`, or `WHERE` as needed.

## Currency

When `Amount` (or similar) stayed `VARCHAR`, normalize and cast before `SUM` or numeric
comparisons. Use the expression on the left of `<`, `>`, `=`, and inside
`SUM(...)`:

```sql
TRY_CAST(
  REPLACE(
    REPLACE(
      REPLACE(
        REPLACE(TRIM("Amount"), '$', ''),
        ',',
        ''
      ),
      '(',
      '-'
    ),
    ')',
    ''
  ) AS DOUBLE
)
```

`TRY_CAST` yields **NULL** when a cell still does not parse; filter or coalesce
if that matters.

## Failures

Binder and conversion failures return **`query_type_mismatch`** with DuckDB's
first reason line, the snapshot column types when the query ran, and a hint
for currency text or `SUBSTRING` on a `DATE`. Call **`csvquery_schema`** for
types and this guide for cast and date recipes. Parse failures and limit failures stay **`invalid_input`**
with **SQL or query limits are invalid**. After **`job_pending`**, poll
**`get_async_result`** with the returned `job_id`; do not reissue the same query
while the refresh is still running.
