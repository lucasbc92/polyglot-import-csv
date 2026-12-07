"""CassandraSink: DbmsSink adapter for Apache Cassandra.

Builds the column plan and DDL/CQL with ``_cassandra_column_plan``,
``_cassandra_table_ddl``, ``_cassandra_insert_cql`` and ``_cassandra_keyspace_ddl``,
shapes rows with ``_row_values``, and writes them with ``_write_batched``
(``execute_concurrent_with_args``, concurrency 64).
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pandas as pd

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.importers.cassandra_importer import (
    _cassandra_column_plan,
    _cassandra_insert_cql,
    _cassandra_keyspace_ddl,
    _cassandra_table_ddl,
    _default_cassandra_session,
    _execute_concurrent,
    _row_values,
    _write_batched,
)
from polyglotimportcsv.reporting import warn
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.undo_journal import BeforeImage, Structure


class CassandraSink:
    """Streams cast batches into Cassandra tables, one table per partition."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, session_factory=_default_cassandra_session):
        conn = dbms_cfg.get("connection") or {}
        self.keyspace = conn.get("keyspace", "ecommerce")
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

    def _ensure_keyspace_set(self) -> None:
        if not self._keyspace_ready:
            self._session.set_keyspace(self.keyspace)
            self._keyspace_ready = True

    def create_schema(self) -> None:
        self._session.execute(_cassandra_keyspace_ddl(self.keyspace))
        self._ensure_keyspace_set()

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        if partition_name in self._tables:
            return
        self._ensure_keyspace_set()
        # No source-CSV header is available at bind time; declared columns
        # (binding.cfg keys) stand in for it. This resolves correctly for the
        # common case (no `csv_column` override), matching write_batch's
        # column plan below since batches carry the same field-key columns.
        csv_columns = list(binding.cfg.get("columns") or {})
        pmap, ordered_src, ordered_db, cql_by_src, pk_clause = _cassandra_column_plan(
            binding.cfg, binding.kinds, csv_columns
        )
        ddl = _cassandra_table_ddl(partition_name, ordered_src, pmap, cql_by_src, pk_clause)
        self._session.execute(ddl)
        cql = _cassandra_insert_cql(partition_name, ordered_db)
        prepared = self._session.prepare(cql)
        self._tables[partition_name] = (prepared, ordered_src, cql_by_src)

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
        if partition_name in existing:
            return []
        return [Structure("table", partition_name, implies_empty=True)]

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
        csv_columns = list(binding.cfg.get("columns") or {})
        _, ordered_src, ordered_db, cql_by_src, _ = _cassandra_column_plan(
            binding.cfg, binding.kinds, csv_columns
        )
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
                    present.append(rows[0]._asdict())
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
        elif structure.kind == "keyspace":
            self._session.execute(f"DROP KEYSPACE IF EXISTS {structure.name};")

    def close(self) -> None:
        self._cluster.shutdown()
