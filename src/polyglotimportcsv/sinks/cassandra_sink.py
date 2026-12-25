"""CassandraSink: DbmsSink adapter for Apache Cassandra.

Builds the column plan and DDL/CQL with ``_cassandra_column_plan``,
``_cassandra_type_ddl`` (one frozen UDT per group of columns), ``_cassandra_table_ddl``,
``_cassandra_insert_cql`` and ``_cassandra_keyspace_ddl``,
shapes rows with ``_row_values``, and writes them with ``_write_batched``
(``execute_concurrent_with_args``, concurrency 64).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.importers.cassandra_importer import (
    _cassandra_column_plan,
    _cassandra_insert_cql,
    _cassandra_keyspace_ddl,
    _cassandra_table_ddl,
    _cassandra_type_ddl,
    _default_cassandra_session,
    _execute_concurrent,
    _row_values,
    _write_batched,
    cassandra_udts,
    replication_matches,
)
from polyglotimportcsv.reporting import warn
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.target_schema import (
    ColumnShape,
    TableDifferences,
    TableShape,
    cassandra_differences,
)
from polyglotimportcsv.undo_journal import BeforeImage, Structure


def _plain(value: Any) -> Any:
    """A UDT value read back as a plain tuple (recursively): the driver's classes do not pickle."""
    if isinstance(value, tuple):
        return tuple(_plain(v) for v in value)
    return value


def _unquoted(cql_type: str) -> str:
    return cql_type.replace('"', "")


def _udt_mismatch(group, existing: Dict[str, Tuple[List[str], List[str]]]) -> Optional[Tuple[str, str]]:
    """``(have, want)`` field lists when ``group``'s UDT exists with other fields, else None."""
    expected = (list(group.fields), [_unquoted(t) for t in group.cql])
    found = existing.get(group.udt)
    if found is None or (found[0], [_unquoted(t) for t in found[1]]) == expected:
        return None
    have = ", ".join(f"{f} {_unquoted(t)}" for f, t in zip(*found))
    want = ", ".join(f"{f} {t}" for f, t in zip(*expected))
    return have, want


class CassandraSink:
    """Streams cast batches into Cassandra tables, one table per partition."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, session_factory=_default_cassandra_session):
        conn = dbms_cfg.get("connection") or {}
        self.keyspace = conn.get("keyspace", "ecommerce")
        self.replication = dbms_cfg.get("replication")
        try:
            self._cluster, self._session = session_factory(conn)
        except ImportExecutionError:
            raise
        except Exception as e:
            raise ImportExecutionError(f"Cassandra connection failed: {e}") from e
        self._keyspace_ready = False
        # partition_name -> (prepared_stmt, ordered_src, cql_by_src)
        self._tables: Dict[str, Tuple[Any, List[str], Dict[str, str]]] = {}
        # (table, columns, kind) -> prepared statement for snapshot/undo
        self._prepared: Dict[Tuple[str, Tuple[str, ...], str], Any] = {}
        # UDTs this sink already created and checked
        self._udts: Set[str] = set()

    def _ensure_keyspace_set(self) -> None:
        if not self._keyspace_ready:
            self._session.set_keyspace(self.keyspace)
            self._keyspace_ready = True

    def create_schema(self) -> None:
        if self.replication:
            self._warn_on_other_replication()
        self._session.execute(_cassandra_keyspace_ddl(self.keyspace, self.replication))
        self._ensure_keyspace_set()

    def _warn_on_other_replication(self) -> None:
        """The configured replication applies only at creation: say so if the keyspace differs."""
        rows = list(self._session.execute(
            "SELECT replication FROM system_schema.keyspaces WHERE keyspace_name = %s",
            (self.keyspace,),
        ) or [])
        if not rows:
            return
        found = dict(rows[0].replication)
        if not replication_matches(found, self.replication):
            warn(
                f"Cassandra keyspace '{self.keyspace}' already exists with replication {found}; "
                f"the configured {self.replication} applies only when the tool creates it, "
                f"nothing was changed."
            )

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        if partition_name in self._tables:
            return
        self._ensure_keyspace_set()
        # No source-CSV header is available at bind time; declared columns
        # (binding.cfg keys) stand in for it. This resolves correctly for the
        # common case (no `csv_column` override), matching write_batch's
        # column plan below since batches carry the same field-key columns.
        pmap, ordered_src, ordered_db, cql_by_src, pk_clause = self._plan(partition_name, binding)
        self._ensure_types([g for g in cassandra_udts(ordered_src) if g.udt not in self._udts])
        ddl = _cassandra_table_ddl(partition_name, ordered_src, pmap, cql_by_src, pk_clause)
        self._session.execute(ddl)
        cql = _cassandra_insert_cql(partition_name, ordered_db)
        prepared = self._session.prepare(cql)
        self._tables[partition_name] = (prepared, ordered_src, cql_by_src)

    def _plan(self, partition_name: str, binding: EntityBinding):
        csv_columns = list(binding.cfg.get("columns") or {})
        return _cassandra_column_plan(
            binding.cfg, binding.kinds, csv_columns, entity=binding.entity or partition_name
        )

    def _types(self) -> Dict[str, Tuple[List[str], List[str]]]:
        rows = self._session.execute(
            "SELECT type_name, field_names, field_types FROM system_schema.types "
            "WHERE keyspace_name = %s",
            (self.keyspace,),
        )
        return {r.type_name: (list(r.field_names), list(r.field_types)) for r in rows or []}

    def _ensure_types(self, groups) -> None:
        """Create the groups' UDTs (inner first) and stop if one existed with other fields."""
        if not groups:
            return
        for group in groups:
            self._session.execute(_cassandra_type_ddl(group))
        existing = self._types()
        for group in groups:
            mismatch = _udt_mismatch(group, existing)
            if mismatch is not None:
                have, want = mismatch
                raise ImportExecutionError(
                    f"Cassandra type '{group.udt}' already exists in keyspace '{self.keyspace}' "
                    f"with fields ({have}), not ({want}); drop it or rename the entity."
                )
            self._udts.add(group.udt)

    def schema_differences(
        self, partition_name: str, binding: EntityBinding
    ) -> Optional[TableDifferences]:
        """How the existing table and its UDTs differ from what the import writes.

        Reads ``system_schema`` only: no DDL, and the session's keyspace is not set.
        """
        pmap, ordered_src, _, cql_by_src, _ = self._plan(partition_name, binding)
        details: List[str] = []
        rows = list(self._session.execute(
            "SELECT column_name, kind, position, type FROM system_schema.columns "
            "WHERE keyspace_name = %s AND table_name = %s",
            (self.keyspace, partition_name),
        ) or [])
        if rows:
            def keys(kind: str) -> List[str]:
                return [r.column_name for r in sorted(
                    (r for r in rows if r.kind == kind), key=lambda r: r.position)]

            shape = TableShape(
                columns={r.column_name: ColumnShape(r.type) for r in rows},
                partition_key=keys("partition_key"),
                clustering=keys("clustering"),
            )
            written = {pmap[src]: cql_by_src[src] for src in ordered_src}
            partition = [pmap[c] for c in binding.cfg.get("cassandra_partition") or []]
            clustering = [pmap[c] for c in binding.cfg.get("cassandra_cluster") or []]
            details += cassandra_differences(written, partition, clustering, shape)
        existing_types = self._types()
        for group in cassandra_udts(ordered_src):
            mismatch = _udt_mismatch(group, existing_types)
            if mismatch is not None:
                details.append(
                    f"type {group.udt} has fields ({mismatch[0]}), the import uses ({mismatch[1]})")
        if not details:
            return None
        return TableDifferences("cassandra", f"{self.keyspace}.{partition_name}", details)

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        prepared, ordered_src, cql_by_src = self._tables[partition_name]
        params_list = [_row_values(row, ordered_src, cql_by_src) for row in iter_rows(batch)]
        if not params_list:
            return 0
        # ordered_src starts with the partition then the cluster columns, i.e. the primary key.
        n_pk = len(binding.cfg.get("cassandra_partition") or []) + len(
            binding.cfg.get("cassandra_cluster") or []
        )
        # Concurrent writes to one key have no order: keep the last row of each key.
        last = {tuple(p[:n_pk]): p for p in params_list}
        params_list = [p for i, p in enumerate(params_list) if last[tuple(p[:n_pk])] is p]
        return _write_batched(self._session, prepared, params_list, lambda n: None, concurrency=64)

    # -- rollback contract -------------------------------------------------

    def _names(self, cql: str, column: str, params=None) -> List[str]:
        rows = self._session.execute(cql, params) if params else self._session.execute(cql)
        return [getattr(r, column) if hasattr(r, column) else r[0] for r in rows or []]

    def _keyspace_exists(self) -> bool:
        return self.keyspace in self._names(
            "SELECT keyspace_name FROM system_schema.keyspaces", "keyspace_name"
        )

    def missing_schema(self) -> List[Structure]:
        if self._keyspace_exists():
            return []
        return [Structure("keyspace", self.keyspace, implies_empty=True)]

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        existing = self._names(
            "SELECT table_name FROM system_schema.tables WHERE keyspace_name = %s",
            "table_name",
            (self.keyspace,),
        )
        types = self._types()
        missing = [
            Structure("type", g.udt)
            for g in cassandra_udts(self._plan(partition_name, binding)[1])
            if g.udt not in types
        ]
        if partition_name not in existing:
            missing.append(Structure("table", partition_name, implies_empty=True))
        return missing

    def _prepare(self, kind: str, table: str, columns: Tuple[str, ...]) -> Any:
        key = (table, columns, kind)
        if key not in self._prepared:
            if kind == "select":
                where = " AND ".join(f'"{c}" = ?' for c in columns)
                cql = f'SELECT * FROM "{table}" WHERE {where}'
            elif kind == "delete":
                where = " AND ".join(f'"{c}" = ?' for c in columns)
                cql = f'DELETE FROM "{table}" WHERE {where}'
            else:
                cql = _cassandra_insert_cql(table, list(columns))
            self._prepared[key] = self._session.prepare(cql)
        return self._prepared[key]

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        _, ordered_src, ordered_db, cql_by_src, _ = self._plan(partition_name, binding)
        n_pk = len(binding.cfg.get("cassandra_partition") or []) + len(
            binding.cfg.get("cassandra_cluster") or []
        )
        key_fields = tuple(ordered_db[:n_pk])
        # Same shaping as write_batch: one key per row, the last occurrence wins, order kept.
        keys = [tuple(_row_values(row, ordered_src, cql_by_src)[:n_pk]) for row in iter_rows(batch)]
        last = {k: i for i, k in enumerate(keys)}
        keys = [k for i, k in enumerate(keys) if last[k] == i]
        absent: List[Tuple[Any, ...]] = []
        present: List[Dict[str, Any]] = []
        if keys:
            self._ensure_keyspace_set()
            select = self._prepare("select", partition_name, key_fields)
            results = _execute_concurrent(
                self._session, select, keys, 64, raise_on_first_error=True
            )
            for key, (_, result) in zip(keys, results):
                rows = list(result or [])
                if rows:
                    present.append({c: _plain(v) for c, v in rows[0]._asdict().items()})
                else:
                    absent.append(key)
        return BeforeImage("rows", partition_name, key_fields, absent, present)

    def undo_image(self, image: BeforeImage) -> int:
        if not self._keyspace_exists():
            # Nothing can be restored in a keyspace that is gone; say so, since the
            # rollback then reports Cassandra as rolled back with nothing restored.
            warn(
                f"Cassandra keyspace '{self.keyspace}' is gone: the {image.rows} record(s) "
                f"of table '{image.target}' in this before-image cannot be restored."
            )
            return 0
        self._ensure_keyspace_set()
        if image.absent:
            delete = self._prepare("delete", image.target, tuple(image.key_fields))
            _execute_concurrent(
                self._session, delete, [tuple(k) for k in image.absent], 64,
                raise_on_first_error=True,
            )
        # Inserts only after every delete finished: a key listed in both ends restored.
        by_columns: Dict[Tuple[str, ...], List[List[Any]]] = {}
        for record in image.present:
            columns = tuple(record)
            by_columns.setdefault(columns, []).append([record[c] for c in columns])
        for columns, params in by_columns.items():
            insert = self._prepare("insert", image.target, columns)
            _execute_concurrent(self._session, insert, params, 64, raise_on_first_error=True)
        return image.rows

    def drop_structure(self, structure: Structure) -> None:
        if structure.kind == "table":
            try:
                self._session.execute(
                    f'DROP TABLE IF EXISTS "{self.keyspace}"."{structure.name}";'
                )
            except Exception:
                # A retried rollback may find the keyspace already gone; that is the goal state.
                if self._keyspace_exists():
                    raise
        elif structure.kind == "type":
            try:
                self._session.execute(
                    f'DROP TYPE IF EXISTS "{self.keyspace}"."{structure.name}";'
                )
            except Exception:
                # As with a table: a keyspace already gone is the goal state.
                if self._keyspace_exists():
                    raise
        elif structure.kind == "keyspace":
            self._session.execute(f"DROP KEYSPACE IF EXISTS {structure.name};")

    def close(self) -> None:
        self._cluster.shutdown()
