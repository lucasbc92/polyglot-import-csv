"""Cassandra helpers shared by ``CassandraSink``: session, DDL/CQL builders and batched write."""

from __future__ import annotations

import logging
import os
import re
import time

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import pandas as pd

try:
    # cassandra.concurrent transitively imports cassandra.cluster, which fails to
    # load on Python 3.12+ without a reactor implementation (see the guarded lazy import
    # in _default_cassandra_session below). Guarding this module-level import too
    # keeps the module importable even when the driver/reactor is unavailable —
    # required so fake-session tests can still collect this module.
    from cassandra.concurrent import execute_concurrent_with_args
except Exception:  # pragma: no cover - driver/reactor may be unavailable
    execute_concurrent_with_args = None

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.casting import db_type_base, db_type_kind
from polyglotimportcsv.entity_utils import (
    flat_leaf_columns,
    is_column_branch,
    is_column_spec,
    resolve_csv_column,
    target_field_name,
)
from polyglotimportcsv.row_view import iter_rows

logger = logging.getLogger(__name__)

#: Client-side request timeout, in seconds. The driver's own default is 10s, which
#: a node busy flushing or compacting a bulk load routinely exceeds — and a single
#: overrun raises OperationTimedOut, aborting the whole import. Override per
#: deployment with ``connection.request_timeout``.
DEFAULT_REQUEST_TIMEOUT = 30.0

#: Retries for rows a concurrent write reported as failed, before giving up.
WRITE_RETRIES = 3

#: Multiplied by the attempt number, so a stalling node gets increasing room.
RETRY_BACKOFF_SECONDS = 2.0


def _request_timeout(conn: Dict[str, Any]) -> float:
    raw = conn.get("request_timeout", DEFAULT_REQUEST_TIMEOUT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ImportExecutionError(
            f"Cassandra connection.request_timeout must be a positive number of "
            f"seconds, got {raw!r}."
        ) from None
    if value <= 0:
        raise ImportExecutionError(
            f"Cassandra connection.request_timeout must be a positive number of "
            f"seconds, got {raw!r}."
        )
    return value


def _source_to_db_map(ecfg: Dict[str, Any], csv_columns: List[str]) -> Dict[str, str]:
    return {
        resolve_csv_column(fk, spec, csv_columns): target_field_name(fk, spec)
        for fk, _, spec in flat_leaf_columns(ecfg)
    }


_KIND_TO_CQL_TYPE: Dict[str, str] = {
    "integer": "bigint",
    "float": "double",
    "datetime": "timestamp",
    "boolean": "boolean",
}


def _cassandra_type_for(spec: Dict[str, Any], kind: str) -> str:
    """The CQL type of a column: from its declared ``db_type`` when it has one, read
    with the same vocabulary as the cast (``casting.db_type_kind``), so that
    ``NUMERIC(14,2)``, ``DOUBLE PRECISION`` or ``DATE`` get the type their values
    are cast to; from the inferred ``kind`` otherwise. A declared type the vocabulary
    does not know is ``text``. ``VARINT`` stays ``varint``: its values may not fit in
    a ``bigint``."""
    db_type = spec.get("db_type")
    if not db_type:
        return _KIND_TO_CQL_TYPE.get(kind, "text")
    base = db_type_base(db_type)
    if base in ("BOOLEAN", "BOOL"):
        return "boolean"
    if base == "VARINT":
        return "varint"
    return _KIND_TO_CQL_TYPE.get(db_type_kind(db_type) or "string", "text")


def _quoted(name: str) -> str:
    """A CQL identifier, quoted so that its case is kept: an unquoted one is lowered."""
    return '"' + name.replace('"', '""') + '"'


def _primary_key_clause(part_db: List[str], clust_db: List[str]) -> str:
    """The ``PRIMARY KEY`` clause, its columns quoted as in the column definitions."""
    if not part_db:
        raise ValueError("cassandra_partition must name at least one column")
    part_db = [_quoted(c) for c in part_db]
    clust_db = [_quoted(c) for c in clust_db]
    if len(part_db) == 1 and not clust_db:
        return f"PRIMARY KEY ({part_db[0]})"
    if len(part_db) == 1 and clust_db:
        return f"PRIMARY KEY ({part_db[0]}, {', '.join(clust_db)})"
    inner = ", ".join(part_db)
    if clust_db:
        return f"PRIMARY KEY (({inner}), {', '.join(clust_db)})"
    return "PRIMARY KEY ((" + inner + "))"


#: Replication used when the DBMS config has no ``cassandra.replication`` block.
DEFAULT_REPLICATION = {"class": "SimpleStrategy", "replication_factor": 1}


def _cassandra_keyspace_ddl(keyspace: str, replication: Optional[Dict[str, Any]] = None) -> str:
    """CREATE KEYSPACE DDL, with the configured replication map (class quoted, numbers bare)."""
    entries = ", ".join(
        f"'{k}': '{v}'" if k == "class" else f"'{k}': {v}"
        for k, v in (replication or DEFAULT_REPLICATION).items()
    )
    return f"CREATE KEYSPACE IF NOT EXISTS {_quoted(keyspace)} WITH replication = {{{entries}}};"


def replication_matches(found: Mapping[str, str], wanted: Mapping[str, Any]) -> bool:
    """Whether a keyspace's replication (as system_schema stores it) equals the configured one.

    The class compares by its last dotted part (``SimpleStrategy`` or the fully
    qualified name); every other value as an integer.
    """
    if set(found) != set(wanted):
        return False
    for key, value in wanted.items():
        have = found[key]
        if key == "class":
            if str(have).rsplit(".", 1)[-1] != str(value).rsplit(".", 1)[-1]:
                return False
        else:
            try:
                if str(int(have)) != str(int(value)):
                    return False
            except (TypeError, ValueError):
                return False
    return True


@dataclass(frozen=True)
class GroupRef:
    """A group of columns stored as one frozen UDT column.

    ``members`` holds the source column of each field, or the inner group;
    ``fields`` the field names and ``cql`` their CQL types, in the same order.
    """

    column: str
    udt: str
    members: Tuple[Union[str, "GroupRef"], ...]
    fields: Tuple[str, ...]
    cql: Tuple[str, ...]


def _udt_name(entity: str, path: Tuple[str, ...]) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", "_".join((entity,) + path))


def _group_ref(
    entity: str, path: Tuple[str, ...], node: Dict[str, Any],
    kinds: Dict[str, str], csv_columns: List[str],
) -> GroupRef:
    members: List[Union[str, GroupRef]] = []
    fields: List[str] = []
    cql: List[str] = []
    for fk, child in node.items():
        if is_column_spec(child):
            src = resolve_csv_column(fk, child, csv_columns)
            members.append(src)
            fields.append(target_field_name(fk, child))
            cql.append(_cassandra_type_for(child, kinds.get(src, "string")))
        elif is_column_branch(child):
            inner = _group_ref(entity, path + (fk,), child, kinds, csv_columns)
            members.append(inner)
            fields.append(fk)
            cql.append(f'frozen<"{inner.udt}">')
    return GroupRef(path[-1], _udt_name(entity, path), tuple(members), tuple(fields), tuple(cql))


def cassandra_udts(ordered_src: List[Any]) -> List[GroupRef]:
    """Every group of a column plan, inner groups before the groups that hold them."""
    out: List[GroupRef] = []

    def walk(group: GroupRef) -> None:
        for m in group.members:
            if isinstance(m, GroupRef):
                walk(m)
        if all(g.udt != group.udt for g in out):
            out.append(group)

    for s in ordered_src:
        if isinstance(s, GroupRef):
            walk(s)
    return out


def cassandra_leaf_types(ordered_src: List[Any], cql_by_src: Dict[Any, str]) -> Dict[str, str]:
    """Source column -> CQL type of every mapped leaf, inside groups or not."""
    out: Dict[str, str] = {}

    def walk(group: GroupRef) -> None:
        for m, t in zip(group.members, group.cql):
            if isinstance(m, GroupRef):
                walk(m)
            else:
                out.setdefault(m, t)

    for s in ordered_src:
        if isinstance(s, GroupRef):
            walk(s)
        else:
            out[s] = cql_by_src[s]
    return out


def _cassandra_type_ddl(group: GroupRef) -> str:
    """CREATE TYPE DDL for one group."""
    fields = ", ".join(f'"{f}" {t}' for f, t in zip(group.fields, group.cql))
    return f'CREATE TYPE IF NOT EXISTS "{group.udt}" ({fields});'


def _cassandra_column_plan(
    ecfg: Dict[str, Any], kinds: Dict[str, str], csv_columns: List[str], entity: str = ""
) -> Tuple[Dict[Any, str], List[Any], List[str], Dict[Any, str], str]:
    """Compute the column/PK plan for one entity's Cassandra table.

    Returns ``(pmap, ordered_src, ordered_db, cql_by_src, pk_clause)``:
    ``pmap`` maps source column -> db column name; ``ordered_src``/``ordered_db``
    are the partition+cluster+other columns in insert order (source and db
    names respectively); ``cql_by_src`` is the CQL type per source column;
    ``pk_clause`` is the ``PRIMARY KEY`` clause. A group of columns appears in
    ``ordered_src`` as a ``GroupRef`` (its UDT named ``<entity>_<path>``).
    """
    pmap: Dict[Any, str] = dict(_source_to_db_map(ecfg, csv_columns))
    part_src = ecfg.get("cassandra_partition") or []
    clust_src = ecfg.get("cassandra_cluster") or []
    part_db = [pmap[c] for c in part_src]
    clust_db = [pmap[c] for c in clust_src]
    spec_by_src = {
        resolve_csv_column(fk, spec, csv_columns): spec
        for fk, _, spec in flat_leaf_columns(ecfg)
    }
    all_src: List[Any] = []
    for fk, node in (ecfg.get("columns") or {}).items():
        if is_column_spec(node):
            all_src.append(resolve_csv_column(fk, node, csv_columns))
        elif is_column_branch(node):
            group = _group_ref(entity, (fk,), node, kinds, csv_columns)
            pmap[group] = group.column
            all_src.append(group)
    keys = list(part_src) + list(clust_src)
    other_src = [s for s in all_src if isinstance(s, GroupRef) or s not in keys]
    ordered_src = list(part_src) + list(clust_src) + other_src
    ordered_db: List[str] = [pmap[s] for s in ordered_src]
    pk_clause = _primary_key_clause(part_db, clust_db)
    cql_by_src: Dict[Any, str] = {
        src: (f'frozen<"{src.udt}">' if isinstance(src, GroupRef)
              else _cassandra_type_for(spec_by_src[src], kinds.get(src, "string")))
        for src in ordered_src
    }
    return pmap, ordered_src, ordered_db, cql_by_src, pk_clause


def _cassandra_table_ddl(
    table: str,
    ordered_src: List[str],
    pmap: Dict[str, str],
    cql_by_src: Dict[str, str],
    pk_clause: str,
) -> str:
    """CREATE TABLE DDL for one partition."""
    col_defs = [f"{_quoted(pmap[src])} {cql_by_src[src]}" for src in ordered_src]
    return f'CREATE TABLE IF NOT EXISTS "{table}" (' + ", ".join(col_defs) + f", {pk_clause});"


def _cassandra_insert_cql(table: str, ordered_db: List[str]) -> str:
    """INSERT statement (with ``?`` placeholders) for one partition."""
    cols_cql = ", ".join(f'"{c}"' for c in ordered_db)
    placeholders = ", ".join(["?"] * len(ordered_db))
    return f'INSERT INTO "{table}" ({cols_cql}) VALUES ({placeholders})'


def _default_cassandra_session(conn: Dict[str, Any]):
    # Force the driver to bypass compiling or searching for legacy C extensions on Windows
    os.environ["CASS_DRIVER_NO_EXTENSIONS"] = "1"
    try:
        # cassandra.cluster fails to import on Python 3.12+ unless a reactor implementation
        # is available (no gevent/eventlet, no compiled libev, and stdlib asyncore was
        # removed). The "pyasyncore" package restores a working asyncore module so the
        # import succeeds; we then switch to AsyncioConnection below instead of the
        # legacy asyncore-based reactor.
        from cassandra.cluster import Cluster
        from cassandra.io.asyncioreactor import AsyncioConnection
    except Exception as e:  # pragma: no cover - environment specific
        raise ImportExecutionError(
            f"Cassandra driver could not be loaded: {e}. "
            "Install the 'pyasyncore' package (pip install pyasyncore) on Python 3.12+; see DataStax docs."
        ) from e
    hosts = conn.get("hosts") or ["127.0.0.1"]
    port = int(conn.get("port", 9042))
    # Protocol v4: v5 adds segment framing with CRCs, and the pure-Python driver
    # (3.30.0) drops a segment header split across two socket reads, so the next
    # header fails its CRC and the connection dies (concurrent SELECTs returning
    # rows trigger it; upstream PYTHON-1337). v4 has no segments. Keep v4 until the
    # driver fixes PYTHON-1337; do not remove it before that.
    options: Dict[str, Any] = {}
    if "user" in conn and "password" in conn:
        from cassandra.auth import PlainTextAuthProvider
        options["auth_provider"] = PlainTextAuthProvider(
            username=conn["user"], password=conn["password"])
    cluster = Cluster(hosts, port=port, connect_timeout=5, protocol_version=4, **options)
    cluster.connection_class = AsyncioConnection  # <-- Forces the driver to use asyncio instead of deleted asyncore
    try:
        session = cluster.connect()
    except BaseException:
        cluster.shutdown()  # no driver threads left behind
        raise
    # Applies to every statement on this session; without it the driver's 10s
    # default governs bulk writes (see DEFAULT_REQUEST_TIMEOUT).
    session.default_timeout = _request_timeout(conn)
    return cluster, session


def _cell(val, cql: str) -> Any:
    if pd.isna(val):
        return None
    return str(val) if cql == "text" else val


def _group_value(row, group: GroupRef) -> Any:
    """The UDT value of ``group`` for one row: a tuple in field order, or None if all empty.

    An empty text cell arrives as "" (sources keep it as text), so it counts as empty
    here; inside a partly empty group it stays "", as in a flat text column.
    """
    values = tuple(
        _group_value(row, m) if isinstance(m, GroupRef) else _cell(row.get(m), t)
        for m, t in zip(group.members, group.cql)
    )
    return None if all(v is None or (isinstance(v, str) and v == "") for v in values) else values


def _row_values(row, ordered_src: List[Any], cql_by_src: Dict[Any, str]) -> List[Any]:
    return [
        _group_value(row, src) if isinstance(src, GroupRef) else _cell(row.get(src), cql_by_src[src])
        for src in ordered_src
    ]


def _execute_concurrent(
    session, statement, params_list, concurrency: int = 64, *, raise_on_first_error: bool = True
):
    """Run ``statement`` once per parameter set, concurrently; results keep the input order."""
    if execute_concurrent_with_args is None:
        raise ImportExecutionError(
            "Cassandra driver could not be loaded: cassandra.concurrent is unavailable. "
            "Install the 'pyasyncore' package (pip install pyasyncore) on Python 3.12+; see DataStax docs."
        )
    return execute_concurrent_with_args(
        session, statement, params_list,
        concurrency=concurrency, raise_on_first_error=raise_on_first_error,
    )


def _batch_values(
    batch: pd.DataFrame, ordered_src: List[Any], cql_by_src: Dict[Any, str]
) -> List[List[Any]]:
    """The INSERT parameters of every row of ``batch``, in ``ordered_src`` order.

    A plain column is built column by column, not row by row: an empty cell is
    ``None``, a cell of a ``text`` column its ``str``, any other cell its cast value,
    and a column the batch does not have is ``None`` in every row. A group (UDT) is
    built per row, as ``_group_value``. The result equals ``_row_values`` of each row.
    """
    n = len(batch)
    rows = None
    columns = []
    for src in ordered_src:
        if isinstance(src, GroupRef):
            if rows is None:
                rows = list(iter_rows(batch))
            columns.append([_group_value(row, src) for row in rows])
            continue
        if src not in batch.columns:
            columns.append([None] * n)
            continue
        values = batch[src].to_numpy()
        empty = pd.isna(values)
        if cql_by_src[src] == "text":
            columns.append([None if e else str(v) for v, e in zip(values, empty)])
        else:
            columns.append([None if e else v for v, e in zip(values, empty)])
    return [list(row) for row in zip(*columns)]


def _write_batched(
    session,
    prepared,
    params_list,
    advance,
    concurrency: int = 64,
    *,
    retries: int = WRITE_RETRIES,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Write rows concurrently, retrying the ones a transient failure hit.

    Collects per-row outcomes instead of aborting on the first error, so only the
    failed rows are resent — resending is safe because a Cassandra INSERT is an
    upsert on the primary key, so a row that actually landed is simply rewritten.
    A node stalling on a flush or compaction under a bulk load would otherwise end
    the whole import (and, in the benchmark matrix, discard the runs still queued).
    """
    pending = list(params_list)
    for attempt in range(retries + 1):
        outcomes = _execute_concurrent(
            session, prepared, pending, concurrency, raise_on_first_error=False
        )
        # A driver (or stub) that reports nothing is taken at its word: no failures.
        failures = [(p, outcome[1]) for p, outcome in zip(pending, outcomes or [])
                    if not outcome[0]]
        failed = [p for p, _ in failures]
        if not failed:
            break
        if attempt == retries:
            row, error = failures[0]
            raise ImportExecutionError(
                f"Cassandra write failed for {len(failed)} row(s) after "
                f"{attempt + 1} attempt(s): {row} -> {error}. "
                "Raise connection.request_timeout, or give the node more heap, "
                "if this repeats under load."
            )
        logger.warning(
            "cassandra: %d/%d row(s) failed, retrying (attempt %d/%d)",
            len(failed), len(pending), attempt + 1, retries,
        )
        sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
        pending = failed
    advance(len(params_list))
    return len(params_list)
