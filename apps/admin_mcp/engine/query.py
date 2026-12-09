"""
run_query: ONE read-only SQL statement.

- SELECT or WITH only; ";"-chained statements are refused.
- Inside ``transaction.atomic`` with ``SET TRANSACTION READ ONLY``, the
  statement timeout, and the guards (read_only: any write is blocked, and a
  hidden table is never read). Always rolled back.
- A server-side cursor fetches at most ``limit + 1`` rows, so a query over a
  big table never pulls the whole result into memory.
- Values come back JSON-safe (engine/jsonsafe.py).

Parameters use ``%(name)s`` (a dict) or ``%s`` (a list). With parameters, a
literal percent sign is written ``%%``.
"""

from django.db import connection, transaction

from apps.admin_mcp import conf
from apps.admin_mcp.engine.guards import (
    Guard,
    first_word,
    guarded,
    load_rules,
    set_statement_timeout,
    skeleton,
    statements,
)
from apps.admin_mcp.engine.jsonsafe import to_jsonable

DEFAULT_LIMIT = 200
MAX_LIMIT = 2000


class QueryError(ValueError):
    """A query refused before it ran, or one Postgres rejected."""


def clamp_limit(limit, default=DEFAULT_LIMIT, maximum=MAX_LIMIT) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = default
    return max(1, min(limit, maximum))


def normalize_sql(sql: str) -> str:
    """The one statement `sql` holds, trailing semicolons dropped. Raises
    QueryError for anything but a single SELECT / WITH."""
    text = (sql or "").strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    if not text:
        raise QueryError("The query is empty.")
    if ";" in skeleton(text):
        raise QueryError("One statement at a time: remove the \";\" between statements.")
    parts = statements(text)
    if len(parts) != 1 or first_word(parts[0]) not in ("select", "with"):
        raise QueryError("Only SELECT (or WITH … SELECT) queries can run here.")
    return text


def _params(params):
    if params in (None, {}, []):
        return None
    if isinstance(params, (dict, list, tuple)):
        return params
    raise QueryError("params must be an object (for %(name)s) or a list (for %s).")


def run_query(sql, params=None, limit=DEFAULT_LIMIT, *, rules=None) -> dict:
    text = normalize_sql(sql)
    limit = clamp_limit(limit)
    bound = _params(params)
    guard = Guard(rules if rules is not None else load_rules(), read_only=True)

    with transaction.atomic():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            set_statement_timeout(conf.statement_timeout())
            with guarded(guard):
                cursor = connection.chunked_cursor()
                try:
                    cursor.execute(text, bound)
                    columns = [column.name for column in (cursor.description or [])]
                    rows = cursor.fetchmany(limit + 1)
                finally:
                    try:
                        cursor.close()
                    except Exception:
                        # A statement Postgres rejected leaves the transaction
                        # aborted and CLOSE fails too; the first error is the
                        # one to report.
                        pass
        finally:
            transaction.set_rollback(True)

    truncated = len(rows) > limit
    rows = rows[:limit]
    return {
        "columns": columns,
        "rows": [[to_jsonable(value) for value in row] for row in rows],
        "row_count": len(rows),
        "truncated": truncated,
    }


def stream_query(sql, params=None, *, max_rows, on_columns, on_row, rules=None, batch=1000) -> int:
    """
    The same statement rules and transaction as run_query, for an export:
    the rows are handed to ``on_row`` as they are fetched (a server-side
    cursor, ``batch`` at a time) instead of collected, up to ``max_rows``.
    ``on_columns(names)`` runs first. Values are JSON-safe. Returns the
    number of rows passed on.
    """
    text = normalize_sql(sql)
    bound = _params(params)
    guard = Guard(rules if rules is not None else load_rules(), read_only=True)
    count = 0

    with transaction.atomic():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            set_statement_timeout(conf.statement_timeout())
            with guarded(guard):
                cursor = connection.chunked_cursor()
                try:
                    cursor.execute(text, bound)
                    on_columns([column.name for column in (cursor.description or [])])
                    while count < max_rows:
                        rows = cursor.fetchmany(min(batch, max_rows - count))
                        if not rows:
                            break
                        for row in rows:
                            on_row([to_jsonable(value) for value in row])
                        count += len(rows)
                finally:
                    try:
                        cursor.close()
                    except Exception:
                        pass
        finally:
            transaction.set_rollback(True)
    return count
