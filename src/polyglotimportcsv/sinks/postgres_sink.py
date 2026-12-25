"""PostgresSink: DbmsSink adapter for PostgreSQL.

Shapes each batch with ``flatten_entity_dataframe`` and writes it with one
``execute_values`` INSERT built by ``importers.postgres_importer.build_insert_sql``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd
from psycopg2 import sql
from psycopg2.extras import Json, execute_values, register_uuid

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.entity_utils import (
    flat_leaf_columns,
    target_field_name,
)
from polyglotimportcsv.importers.postgres_importer import _connect, build_insert_sql
from polyglotimportcsv.row_shaping import cell_scalar, flatten_entity_dataframe
from polyglotimportcsv.schema_generator import (
    build_postgres_create_tables,
    build_postgres_drop_foreign_keys,
    build_postgres_foreign_keys,
    postgres_column_type,
    postgres_drop_foreign_key,
    postgres_foreign_keys,
)
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.target_schema import (
    ColumnShape,
    TableDifferences,
    TableShape,
    postgres_differences,
)
from polyglotimportcsv.undo_journal import BeforeImage, Structure


def _key_columns(binding_cfg: Dict[str, Any]) -> list:
    return [
        target_field_name(fk, spec)
        for fk, _, spec in flat_leaf_columns(binding_cfg)
        if spec.get("is_key")
    ]


class PostgresSink:
    """Streams cast batches into PostgreSQL tables, one table per partition."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, connection_factory=None):
        self.schema = dbms_cfg.get("schema") or "public"
        self.relationships = dbms_cfg.get("relationships") or {}
        factory = connection_factory or _connect
        self._cx = factory(dbms_cfg.get("connection") or {})
        self._cx.autocommit = True
        self._cur = self._cx.cursor()
        # partition_name -> binding.cfg, kept for building FKs once every
        # partition table has been created (see close()).
        self._created: Dict[str, dict] = {}
        # Set once missing_partition has reported the absent schema.
        self._schema_reported = False
        # Read uuid columns as uuid.UUID on this connection (the typecaster is per
        # connection; psycopg2 registers the adapter that sends them back globally).
        register_uuid(conn_or_curs=self._cx)
        # table -> {column: format_type}; filled once per table (see _column_types).
        self._types_cache: Dict[str, Dict[str, str]] = {}
        # db_type -> PostgreSQL's name for it (see _canonical_type).
        self._canonical: Dict[str, str] = {}

    def create_schema(self) -> None:
        """Drop the foreign keys this load will re-add at ``close()``.

        Table DDL is created lazily per partition (``ensure_partition``) and
        foreign keys are added at ``close()``, once every referenced table exists
        and is populated -- the streaming writer emits partitions in buffer order,
        so a child table's batch routinely lands before its parent's. That is safe
        only while the tables carry no constraints. Constraints added by a previous
        run do survive into this one (``CREATE TABLE IF NOT EXISTS`` keeps the
        table, and cleaning by ``TRUNCATE`` keeps its constraints), so they have to
        be dropped up front or the re-run aborts on a foreign key violation.
        """
        for stmt in build_postgres_drop_foreign_keys(self.schema, self.relationships):
            self._cur.execute(stmt)

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        stmts = build_postgres_create_tables(self.schema, {partition_name: binding.cfg}, {})
        for stmt in stmts:
            self._cur.execute(stmt)
        pks = _key_columns(binding.cfg)
        if pks and not self._has_primary_key(partition_name):
            # CREATE TABLE IF NOT EXISTS kept a table an earlier version created without
            # a key; the batches' ON CONFLICT would fail with a raw driver error.
            raise ImportExecutionError(
                f'PostgreSQL table "{self.schema}"."{partition_name}" has no primary key, '
                "probably created by an earlier version of the tool; add one on "
                f"({', '.join(pks)}) or drop the table, then import again."
            )
        self._created[partition_name] = binding.cfg

    def schema_differences(
        self, partition_name: str, binding: EntityBinding
    ) -> Optional[TableDifferences]:
        """How the existing table differs from what the import writes; reads the catalog only."""
        table = f'"{self.schema}"."{partition_name}"'
        self._cur.execute(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
            "(a.atthasdef OR a.attidentity <> '' OR a.attgenerated <> '') FROM pg_attribute a "
            "WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped",
            (table,),
        )
        columns = {name: ColumnShape(typ, bool(not_null), bool(has_default))
                   for name, typ, not_null, has_default in self._cur.fetchall()}
        if not columns:
            return None
        self._cur.execute(
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
            "AND a.attnum = ANY(i.indkey) WHERE i.indrelid = to_regclass(%s) AND i.indisprimary",
            (table,),
        )
        shape = TableShape(columns, primary_key=[row[0] for row in self._cur.fetchall()])
        written = {
            target_field_name(fk, spec).replace('"', ""): self._canonical_type(
                postgres_column_type(spec))
            for fk, _, spec in flat_leaf_columns(binding.cfg)
        }
        key = [k.replace('"', "") for k in _key_columns(binding.cfg)]
        details = postgres_differences(written, key, shape)
        return TableDifferences("postgres", table, details) if details else None

    def _canonical_type(self, db_type: str) -> str:
        """``db_type`` as PostgreSQL names it (``TIME`` -> ``time without time zone``,
        ``INT[]`` -> ``integer[]``), or as written when PostgreSQL has no such type name
        (``SERIAL``). One lookup per distinct type."""
        if db_type not in self._canonical:
            self._cur.execute("SELECT format_type(to_regtype(%s), NULL)", (db_type,))
            row = self._cur.fetchone()
            self._canonical[db_type] = row[0] if row and row[0] else db_type
        return self._canonical[db_type]

    def _has_primary_key(self, table: str) -> bool:
        self._cur.execute(
            "SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass(%s) AND contype = 'p'",
            (f'"{self.schema}"."{table}"',),
        )
        return self._cur.fetchone() is not None

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        mat = flatten_entity_dataframe(batch, binding.cfg)
        if mat.empty:
            return 0
        # An empty foreign key means no relationship: send NULL, which the foreign key
        # added at close() accepts, rather than '', which it would refuse.
        for rspec in self.relationships.values():
            if rspec["from"] == partition_name:
                fk = rspec["foreign_key"]
                # Column-wise, the cells ``is_empty_reference`` calls empty.
                empty = mat[fk].isna() | mat[fk].eq("")
                mat[fk] = mat[fk].astype(object).where(~empty, None)
        cols = list(mat.columns)
        pks = _key_columns(binding.cfg)
        stmt = build_insert_sql(self.schema, partition_name, cols, pks)
        tuples = list(mat.itertuples(index=False, name=None))  # already plain tuples
        # Pass the Composed statement straight through: execute_values already
        # knows how to stringify a psycopg2.sql.Composable via `cur` itself
        # (it calls stmt.as_string(cur) internally), which keeps this call
        # DB-free-testable (a fake cursor never needs to satisfy psycopg2's
        # C-level "must be a real connection/cursor" check for Identifier
        # quoting) and still yields the SQL a real cursor would produce.
        # page_size is the whole batch: one INSERT, one round trip per batch.
        execute_values(self._cur, stmt, tuples, page_size=len(tuples))
        return len(tuples)

    # -- rollback contract (see dbms_sink) ------------------------------------

    def _exists(self, query: str, param: str) -> bool:
        self._cur.execute(query, (param,))
        row = self._cur.fetchone()
        return row is not None and row[0] is not None

    def _table_exists(self, table: str) -> bool:
        return self._exists("SELECT to_regclass(%s)", f'"{self.schema}"."{table}"')

    def _column_types(self, table: str, columns: List[str]) -> Dict[str, str]:
        """``format_type`` of each existing column, e.g. ``uuid``, ``character(5)``.

        One catalog query per table; a table not in the catalog yet is not cached,
        so one created later in the same run is looked up again.
        """
        types = self._types_cache.get(table)
        if types is None:
            self._cur.execute(
                "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                "WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped",
                (f'"{self.schema}"."{table}"',),
            )
            types = {name: typ for name, typ in self._cur.fetchall()}
            if types:
                self._types_cache[table] = types
        return {c: types[c] for c in columns if c in types}

    def _keys_template(self, table: str, pks: List[str]) -> str:
        """``(%s::type, ...)``: untyped VALUES literals would be text and fail against
        a uuid, timestamptz or char(n) key."""
        types = self._column_types(table, pks)
        return "(" + ", ".join("%s::" + types[k] if k in types else "%s" for k in pks) + ")"

    def _fk_exists(self, name: str, table: str) -> bool:
        self._cur.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = %s "
            "AND conrelid = to_regclass(%s)",
            (name, f'"{self.schema}"."{table}"'),
        )
        return self._cur.fetchone() is not None

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        missing: List[Structure] = []
        if not self._schema_reported and not self._exists(
            "SELECT to_regnamespace(%s)", self.schema
        ):
            self._schema_reported = True
            missing.append(Structure("schema", self.schema, implies_empty=True))
        if not self._table_exists(partition_name):
            missing.append(Structure("table", partition_name, implies_empty=True))
        return missing

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        pks = _key_columns(binding.cfg)
        mat = flatten_entity_dataframe(batch, binding.cfg)
        keys = [tuple(cell_scalar(v) for v in row) for row in mat[pks].itertuples(index=False, name=None)]
        present: List[Dict[str, Any]] = []
        if keys and pks:
            query = sql.SQL('SELECT * FROM {}.{} WHERE ({}) IN (VALUES %s)').format(
                sql.Identifier(self.schema),
                sql.Identifier(partition_name),
                sql.SQL(", ").join(map(sql.Identifier, pks)),
            )
            rows = execute_values(
                self._cur, query, keys, template=self._keys_template(partition_name, pks),
                page_size=len(keys), fetch=True,
            )
            names = [d[0] for d in self._cur.description]
            present = [dict(zip(names, row)) for row in rows]
        # Python equality can miss a stored key (char(n) pads with spaces). Such a key
        # then lands in both lists, which is safe: undo_image deletes ``absent`` first
        # and rewrites ``present`` after, so the old row is restored.
        found = {tuple(rec[k] for k in pks) for rec in present}
        absent = [k for k in keys if k not in found]
        return BeforeImage("rows", partition_name, tuple(pks), absent, present)

    def undo_image(self, image: BeforeImage) -> int:
        # Delete first, rewrite after: a key listed in both ends up restored.
        if image.absent:
            stmt = sql.SQL("DELETE FROM {}.{} WHERE ({}) IN (VALUES %s)").format(
                sql.Identifier(self.schema),
                sql.Identifier(image.target),
                sql.SQL(", ").join(map(sql.Identifier, image.key_fields)),
            )
            execute_values(
                self._cur, stmt, image.absent,
                template=self._keys_template(image.target, list(image.key_fields)),
                page_size=len(image.absent),
            )
        if image.present:
            cols = list(image.present[0])
            stmt = build_insert_sql(self.schema, image.target, cols, list(image.key_fields))
            types = self._column_types(image.target, cols)
            json_cols = {c for c in cols if types.get(c) in ("json", "jsonb")}
            tuples = [
                tuple(Json(rec[c]) if c in json_cols and rec[c] is not None else rec[c] for c in cols)
                for rec in image.present
            ]
            execute_values(self._cur, stmt, tuples, page_size=len(tuples))
        return image.rows

    def _foreign_keys(self, relationships: Dict[str, Any]) -> List[Structure]:
        return [
            Structure("foreign_key", name, parent=table, ddl=ddl)
            for name, table, ddl in postgres_foreign_keys(self.schema, relationships)
        ]

    def _fk_definition(self, name: str, table: str) -> Optional[str]:
        """``pg_get_constraintdef`` of the foreign key, ``None`` when it does not exist."""
        self._cur.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s "
            "AND conrelid = to_regclass(%s)",
            (name, f'"{self.schema}"."{table}"'),
        )
        row = self._cur.fetchone()
        return row[0] if row is not None else None

    def dropped_by_schema(self) -> List[Structure]:
        """The declared foreign keys that exist now, which ``create_schema`` drops.

        Each is recreated from its definition in the catalog, so options the config does
        not spell (``ON DELETE CASCADE``, ``DEFERRABLE``) come back unchanged.
        """
        dropped: List[Structure] = []
        for s in self._foreign_keys(self.relationships):
            definition = self._fk_definition(s.name, s.parent)
            if definition is not None:
                ddl = (f'ALTER TABLE "{self.schema}"."{s.parent}" ADD CONSTRAINT "{s.name}" '
                       f"{definition};")
                dropped.append(Structure("foreign_key", s.name, parent=s.parent, ddl=ddl))
        return dropped

    def missing_on_close(self) -> List[Structure]:
        """The declared foreign keys absent now that ``close`` will add."""
        if not (self.relationships and self._created):
            return []
        return [s for s in self._foreign_keys(self.relationships) if not self._fk_exists(s.name, s.parent)]

    def drop_structure(self, structure: Structure) -> None:
        if structure.kind == "schema":
            self._cur.execute(f'DROP SCHEMA IF EXISTS "{structure.name}";')
        elif structure.kind == "table":
            self._cur.execute(f'DROP TABLE IF EXISTS "{self.schema}"."{structure.name}";')
        elif structure.kind == "foreign_key":
            self._cur.execute(postgres_drop_foreign_key(self.schema, structure.name, structure.parent))

    def restore_structure(self, structure: Structure) -> None:
        self._cur.execute(structure.ddl)

    def close(self) -> None:
        if self.relationships and self._created:
            fk_stmts = build_postgres_foreign_keys(self.schema, self._created, self.relationships)
            for stmt in fk_stmts:
                self._cur.execute(stmt)
        self._cx.close()

    def abort(self) -> None:
        """Close the connection without adding the foreign keys: the tables they would
        link are not all written."""
        self._cx.close()
