"""PostgreSQL helpers shared by ``PostgresSink``: connection and INSERT statement."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import psycopg2
from psycopg2 import sql


def build_insert_sql(schema: str, table: str, cols: List[str], pks: List[str]) -> "sql.Composed":
    """Build the ``INSERT ... VALUES %s`` statement.

    With ``pks`` a repeated key replaces the row (``ON CONFLICT (pks) DO UPDATE SET``
    every other column); if every column is a key there is nothing to update and the
    conflict does nothing. A batch must not repeat a key: the caller keeps the last row.
    """
    fq = sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table))
    col_sql = sql.SQL(", ").join(map(sql.Identifier, cols))
    base = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(fq, col_sql)
    if not pks:
        return base
    conflict = sql.SQL(" ON CONFLICT ({})").format(sql.SQL(", ").join(map(sql.Identifier, pks)))
    rest = [c for c in cols if c not in pks]
    if not rest:
        return base + conflict + sql.SQL(" DO NOTHING")
    updates = sql.SQL(", ").join(
        sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(c), sql.Identifier(c)) for c in rest
    )
    return base + conflict + sql.SQL(" DO UPDATE SET ") + updates


def _connect(conn: Dict[str, Any], timeout: Optional[float] = None):
    """``timeout`` (seconds) bounds the connection; libpq takes whole seconds, at least 2."""
    options: Dict[str, Any] = {}
    if timeout is not None:
        options["connect_timeout"] = max(2, math.ceil(timeout))
    return psycopg2.connect(
        host=conn.get("host", "127.0.0.1"),
        port=int(conn.get("port", 5432)),
        dbname=conn.get("database", "postgres"),
        user=conn.get("user", "postgres"),
        password=conn.get("password", ""),
        **options,
    )
