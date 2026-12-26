"""Postgres/Mongo/Cassandra/Redis/Neo4j sinks tested against fake DB clients
(no live DB)."""

import json
import logging
from pathlib import Path

import pandas as pd
import pytest

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.sinks import postgres_sink as pg_mod
from polyglotimportcsv.sinks import mongo_sink as mongo_mod
from polyglotimportcsv.sinks.postgres_sink import PostgresSink
from polyglotimportcsv.sinks.mongo_sink import MongoSink
from polyglotimportcsv.sinks.cassandra_sink import CassandraSink
from polyglotimportcsv.sinks.redis_sink import RedisSink
from polyglotimportcsv.sinks.neo4j_sink import Neo4jSink, relationship_columns, neo4j_constraint_name
from polyglotimportcsv.sinks.mongo_sink import mongo_key_fields
from pymongo import ReplaceOne, UpdateOne
from pymongo.errors import DuplicateKeyError, OperationFailure
from polyglotimportcsv.csv_reader import ColumnStats
from polyglotimportcsv.source_profile import SourceProfile
from polyglotimportcsv.sources import SOURCE_COLUMN
from polyglotimportcsv.stream_binding import bind_entity
from polyglotimportcsv.undo_journal import BeforeImage, Structure

CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "ecommerce" / "import_config.json"
_CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

INVENTORY_CFG = _CONFIG["postgres"]["entities"]["inventory"]
PRODUCTS_CFG = _CONFIG["postgres"]["entities"]["products"]
CATEGORIES_CFG = _CONFIG["postgres"]["entities"]["categories"]
PRODUCT_CATALOG_CFG = _CONFIG["mongodb"]["entities"]["product_catalog"]
USER_SESSION_CFG = _CONFIG["redis"]["entities"]["user_session"]
NEO4J_CFG = _CONFIG["neo4j"]
NEO4J_USER_CFG = NEO4J_CFG["entities"]["User"]
# The real config's only cassandra entity unions 4 sources (list); this sink
# test uses a single-source copy of the same entity/column shape, so it binds
# from one sample (_bind_sample).
CASSANDRA_CFG = dict(_CONFIG["cassandra"]["entities"]["user_activity_log"])
CASSANDRA_CFG["source"] = "stock"


def _bind_sample(ename, ecfg, sample: pd.DataFrame, source_name: str):
    """Bind ``ename`` to ``source_name`` as if ``sample`` were that whole source."""
    header = [c for c in sample.columns if c != SOURCE_COLUMN]
    stats = {c: ColumnStats() for c in header}
    for c in header:
        stats[c].update(sample[c], exact=True)
    profile = SourceProfile(name=source_name, declared=source_name, path=None,
                            header=header, rows=len(sample), stats=stats)
    return bind_entity(ename, ecfg, {source_name: profile})


def _stock_sample() -> pd.DataFrame:
    """A small realistic sample of the 'stock' source, with a duplicate
    product_id (row 0 and row 1) so pk-dedupe is exercised in flatten."""
    return pd.DataFrame(
        {
            "product_id": ["1", "1", "2"],
            "product_name": ["Widget", "Widget", "Gadget"],
            "product_variant": ["red", "red", "blue"],
            "product_brand": ["Acme", "Acme", "Acme"],
            "product_description": ["d1", "d1", "d2"],
            "product_image": ["img1", "img1", "img2"],
            "category_id": ["10", "10", "20"],
            "category_name": ["Cat A", "Cat A", "Cat B"],
            "quantity_available": ["5", "5", "3"],
            "price": ["9.99", "9.99", "19.99"],
            "last_restock_date": ["2023-01-01", "2023-01-01", "2023-01-02"],
            SOURCE_COLUMN: ["stock", "stock", "stock"],
        }
    )


# ---------------------------------------------------------------------------
# PostgresSink: fake psycopg2 client
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self):
        self.executed = []  # plain-string statements (DDL)
        self.execute_values_calls = []  # (sql_obj, tuples, page_size)
        # What the catalog and the table hold, for the reversal tests.
        self.schemas = {"public"}
        self.tables = {"inventory", "products", "categories"}
        self.constraints = {"products_categories_product_category_fk"}
        self.templates = []  # the execute_values template of each call
        self.select_columns = []
        self.select_rows = []
        self.description = None
        self.column_types = {"product_id": "bigint"}
        self._answer = None
        self._rows = []
        self.catalog_queries = 0  # pg_attribute lookups
        self.tables_without_pk = set()
        # table -> TableShape, for schema_differences (attnotnull / indisprimary queries)
        self.table_shapes = {}
        # db_type -> format_type(to_regtype(db_type), NULL); absent: NULL (e.g. SERIAL)
        self.regtypes = {"BIGINT": "bigint", "TEXT": "text", "NUMERIC(14,2)": "numeric",
                         "TIME": "time without time zone", "DEC(10,2)": "numeric",
                         "TIMESTAMPTZ": "timestamp with time zone"}
        self.regtype_queries = 0
        # pg_get_constraintdef of each existing constraint
        self.constraint_defs = {
            "products_categories_product_category_fk":
                "FOREIGN KEY (category_id) REFERENCES categories(category_id) "
                "ON DELETE CASCADE DEFERRABLE",
        }

    def execute(self, stmt, params=None):
        if "to_regtype" in stmt:
            self.regtype_queries += 1
            self._answer = (self.regtypes.get(params[0]),)
            return
        if "indisprimary" in stmt:
            shape = self.table_shapes.get(params[0].split(".")[-1].strip('"'))
            self._rows = [(c,) for c in shape.primary_key] if shape else []
            return
        if "attnotnull" in stmt:
            shape = self.table_shapes.get(params[0].split(".")[-1].strip('"'))
            self._rows = [(n, c.type, c.not_null, c.has_default)
                          for n, c in shape.columns.items()] if shape else []
            return
        if "contype = 'p'" in stmt:
            table = params[0].split(".")[-1].strip('"')
            self._answer = None if table in self.tables_without_pk else (1,)
        elif "pg_get_constraintdef" in stmt:
            self._answer = (self.constraint_defs[params[0]],) if params[0] in self.constraints else None
        elif "pg_attribute" in stmt:
            self.catalog_queries += 1
            table = params[0].split(".")[-1].strip('"')
            self._rows = list(self.column_types.items()) if table in self.tables else []
        elif "to_regnamespace" in stmt:
            self._answer = (params[0] if params[0] in self.schemas else None,)
        elif "to_regclass" in stmt and "pg_constraint" not in stmt:
            name = params[0].split(".")[-1].strip('"')
            self._answer = (name if name in self.tables else None,)
        elif "pg_constraint" in stmt:
            self._answer = (1,) if params[0] in self.constraints else None
        else:
            self.executed.append(stmt)

    def fetchone(self):
        return self._answer

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self):
        self.autocommit = False
        self.closed = False
        self.cur = _FakeCursor()

    def cursor(self):
        return self.cur

    def close(self):
        self.closed = True


def _fake_execute_values(cur, sql, argslist, template=None, page_size=100, fetch=False):
    cur.execute_values_calls.append((sql, list(argslist), page_size))
    cur.templates.append(template)
    if fetch:
        cur.description = [(c,) for c in cur.select_columns]
        return list(cur.select_rows)


@pytest.fixture(autouse=True)
def _patch_execute_values(monkeypatch):
    """execute_values needs a *real* psycopg2 cursor to stringify Identifiers
    (C-level check); PostgresSink passes the Composed straight through so a
    fake execute_values can record the call without touching real psycopg2
    internals. See postgres_sink.write_batch for the rationale."""
    monkeypatch.setattr(pg_mod, "execute_values", _fake_execute_values)


@pytest.fixture(autouse=True)
def _patch_register_uuid(monkeypatch):
    """register_uuid type-checks the connection (C level); record the call instead."""
    calls = []
    monkeypatch.setattr(pg_mod, "register_uuid", lambda *a, **k: calls.append((a, k)))
    return calls


def test_ensure_partition_issues_create_table_ddl():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    sink.ensure_partition("inventory", binding)

    assert any("CREATE TABLE IF NOT EXISTS" in s for s in conn.cur.executed)
    (ddl,) = [s for s in conn.cur.executed if '"inventory"' in s]
    # ON CONFLICT (the first-wins dedupe across batches) and the foreign keys added at
    # close() both need the key the table is created with.
    keys = [f'"{fk}"' for fk, spec in INVENTORY_CFG["columns"].items() if spec.get("is_key")]
    assert keys and f"PRIMARY KEY ({', '.join(keys)})" in ddl
    assert sink._created["inventory"] is binding.cfg


def test_ensure_partition_refuses_an_existing_table_without_a_primary_key():
    # A table an earlier version created without a key: ON CONFLICT would fail raw.
    conn = _FakeConn()
    conn.cur.tables_without_pk = {"inventory"}
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    with pytest.raises(ImportExecutionError,
                       match=r'"public"\."inventory" has no primary key.*product_id'):
        sink.ensure_partition("inventory", binding)


def test_ensure_partition_of_an_entity_without_a_key_needs_no_primary_key():
    pkless_cfg = {"source": "stock", "columns": {"product_id": {}}}
    conn = _FakeConn()
    conn.cur.tables_without_pk = {"inventory"}
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)

    sink.ensure_partition("inventory", _bind_sample("inventory", pkless_cfg, _stock_sample(), "stock"))


def test_the_connection_is_in_autocommit():
    """The sink never commits: without autocommit close() would roll every row back,
    and abort() would lose what a failed load had written."""
    conn = _FakeConn()
    PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    assert conn.autocommit is True


def test_write_batch_inserts_deduped_rows_with_on_conflict():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    written = sink.write_batch("inventory", binding, _stock_sample())

    # product_id "1" is duplicated in the sample; flatten_entity_dataframe
    # dedupes on the pk (keep last), so only 2 rows should be inserted.
    assert written == 2
    assert len(conn.cur.execute_values_calls) == 1
    sql_obj, tuples, page_size = conn.cur.execute_values_calls[0]
    assert len(tuples) == 2
    assert "ON CONFLICT" in repr(sql_obj)
    assert page_size == len(tuples)


def test_write_batch_updates_existing_rows_on_conflict():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    sink.write_batch("inventory", binding, _stock_sample())

    sql_obj, _, _ = conn.cur.execute_values_calls[0]
    assert "DO UPDATE SET" in repr(sql_obj) and "EXCLUDED" in repr(sql_obj)
    assert "DO NOTHING" not in repr(sql_obj)


def test_write_batch_with_only_key_columns_does_nothing_on_conflict():
    cfg = {"source": "stock", "columns": {"product_id": {"is_key": True}}}
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("keys_only", cfg, _stock_sample(), "stock")

    sink.write_batch("keys_only", binding, _stock_sample())

    sql_obj, _, _ = conn.cur.execute_values_calls[0]
    assert "DO NOTHING" in repr(sql_obj)
    assert "DO UPDATE" not in repr(sql_obj)


def test_write_batch_is_one_round_trip_however_large_the_batch():
    """page_size is the whole batch, so execute_values sends a single statement."""
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")
    batch = pd.concat([_stock_sample().iloc[[2]]] * 1500, ignore_index=True)
    batch["product_id"] = [str(i) for i in range(1500)]

    written = sink.write_batch("inventory", binding, batch)

    assert written == 1500
    (_, tuples, page_size), = conn.cur.execute_values_calls
    assert len(tuples) == 1500
    assert page_size == len(batch)


def test_write_batch_sends_null_for_an_empty_text_foreign_key():
    # An empty foreign key means no relationship: NULL, which the foreign key accepts,
    # not '', which it would refuse. Other empty text columns keep ''.
    orders_cfg = {"source": "orders",
                  "columns": {"order_id": {"is_key": True}, "customer_id": {}, "note": {}}}
    rels = {"order_customer": {"from": "orders", "to": "customers",
                               "foreign_key": "customer_id", "references_key": "id"}}
    sample = pd.DataFrame({"order_id": ["o1", "o2"], "customer_id": ["c1", ""],
                           "note": ["", "x"], SOURCE_COLUMN: ["orders", "orders"]})
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public", "relationships": rels},
                        connection_factory=lambda c: conn)
    binding = _bind_sample("orders", orders_cfg, sample, "orders")

    sink.write_batch("orders", binding, sample)
    sink.write_batch("notes", binding, sample)  # a table no relationship starts from

    (_, orders, _), (_, notes, _) = conn.cur.execute_values_calls
    assert orders == [("o1", "c1", ""), ("o2", None, "x")]
    assert notes == [("o1", "c1", ""), ("o2", "", "x")]


def test_write_batch_without_pk_has_no_on_conflict_clause():
    # 'categories' has no explicit pk column config here besides category_id
    # which IS a pk; use a synthetic pk-less cfg to exercise the plain-insert path.
    pkless_cfg = dict(INVENTORY_CFG)
    pkless_cfg["columns"] = dict(INVENTORY_CFG["columns"])
    pkless_cfg["columns"]["product_id"] = {"db_type": "BIGINT"}  # no is_key

    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", pkless_cfg, _stock_sample(), "stock")

    written = sink.write_batch("inventory", binding, _stock_sample())

    assert written == 3  # no pk => no dedupe
    sql_obj, tuples, _ = conn.cur.execute_values_calls[0]
    assert "ON CONFLICT" not in repr(sql_obj)


def test_write_batch_empty_writes_nothing():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    written = sink.write_batch("inventory", binding, _stock_sample().iloc[0:0])

    assert written == 0
    assert conn.cur.execute_values_calls == []


def test_close_issues_fk_ddl_when_relationships_present_and_closes_connection():
    relationships = {"product_category": _CONFIG["postgres"]["relationships"]["product_category"]}
    conn = _FakeConn()
    sink = PostgresSink(
        {"schema": "public", "relationships": relationships},
        connection_factory=lambda c: conn,
    )
    sample = _stock_sample()
    products_binding = _bind_sample("products", PRODUCTS_CFG, sample, "stock")
    categories_binding = _bind_sample("categories", CATEGORIES_CFG, sample, "stock")
    sink.ensure_partition("products", products_binding)
    sink.ensure_partition("categories", categories_binding)
    conn.cur.executed.clear()  # isolate the FK-only assertions

    sink.close()

    assert any("ALTER TABLE" in s for s in conn.cur.executed)
    assert any("FOREIGN KEY" in s for s in conn.cur.executed)
    assert conn.closed is True


def test_abort_closes_the_connection_without_adding_the_foreign_keys():
    """A load that stopped half way has not written every table a foreign key links."""
    relationships = {"product_category": _CONFIG["postgres"]["relationships"]["product_category"]}
    conn = _FakeConn()
    sink = PostgresSink(
        {"schema": "public", "relationships": relationships},
        connection_factory=lambda c: conn,
    )
    sample = _stock_sample()
    sink.ensure_partition("products", _bind_sample("products", PRODUCTS_CFG, sample, "stock"))
    conn.cur.executed.clear()

    sink.abort()

    assert conn.cur.executed == []
    assert conn.closed is True


def test_close_skips_fk_ddl_when_no_relationships_declared():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")
    sink.ensure_partition("inventory", binding)
    conn.cur.executed.clear()

    sink.close()

    assert conn.cur.executed == []
    assert conn.closed is True


def test_create_schema_is_a_noop_without_relationships():
    conn = _FakeConn()
    sink = PostgresSink({"schema": "public"}, connection_factory=lambda c: conn)
    sink.create_schema()
    assert conn.cur.executed == []


def test_create_schema_drops_stale_fks_so_the_load_is_constraint_free():
    # close() adds the FKs, and TRUNCATE-based cleaning keeps them, so a re-run
    # would load into constrained tables. Streaming writes children before
    # parents, so any surviving FK aborts the import.
    relationships = {"product_category": _CONFIG["postgres"]["relationships"]["product_category"]}
    conn = _FakeConn()
    sink = PostgresSink(
        {"schema": "public", "relationships": relationships},
        connection_factory=lambda c: conn,
    )

    sink.create_schema()

    dropped = [s for s in conn.cur.executed if "DROP CONSTRAINT" in s]
    assert len(dropped) == 1
    stmt = dropped[0]
    assert '"products_categories_product_category_fk"' in stmt
    assert "ALTER TABLE IF EXISTS" in stmt  # the table may not exist on a first run
    assert "DROP CONSTRAINT IF EXISTS" in stmt
    assert not any("ADD CONSTRAINT" in s for s in conn.cur.executed)


def test_create_schema_then_close_round_trips_every_declared_fk():
    relationships = _CONFIG["postgres"]["relationships"]
    conn = _FakeConn()
    sink = PostgresSink(
        {"schema": "public", "relationships": relationships},
        connection_factory=lambda c: conn,
    )

    sink.create_schema()
    dropped_up_front = {s for s in conn.cur.executed if "DROP CONSTRAINT" in s}
    conn.cur.executed.clear()
    sink.ensure_partition(
        "products", _bind_sample("products", PRODUCTS_CFG, _stock_sample(), "stock")
    )
    sink.close()

    added = [s for s in conn.cur.executed if "ADD CONSTRAINT" in s]
    # Every FK re-added at close() was dropped before the load began.
    assert len(dropped_up_front) == len(added) == len(relationships)


def _pg_sink(conn, relationships=None):
    cfg = {"schema": "public"}
    if relationships is not None:
        cfg["relationships"] = relationships
    return PostgresSink(cfg, connection_factory=lambda c: conn)


def _cast_stock_sample() -> pd.DataFrame:
    sample = _stock_sample()
    sample["product_id"] = sample["product_id"].astype("int64")
    return sample


def test_postgres_missing_partition_reports_schema_and_table_when_absent():
    conn = _FakeConn()
    conn.cur.schemas, conn.cur.tables = set(), set()
    sink = _pg_sink(conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    assert sink.missing_partition("inventory", binding) == [
        Structure("schema", "public", implies_empty=True),
        Structure("table", "inventory", implies_empty=True),
    ]
    # the schema is reported only the first time
    assert sink.missing_partition("products", binding) == [
        Structure("table", "products", implies_empty=True)
    ]


def test_postgres_missing_partition_is_empty_for_an_existing_table():
    conn = _FakeConn()
    sink = _pg_sink(conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    assert sink.missing_partition("inventory", binding) == []


def test_postgres_snapshot_reads_the_batch_keys_and_marks_the_absent_ones():
    conn = _FakeConn()
    conn.cur.select_columns = ["product_id", "quantity_available"]
    conn.cur.select_rows = [(2, 7)]
    sink = _pg_sink(conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    img = sink.snapshot("inventory", binding, _cast_stock_sample())

    assert img.kind == "rows" and img.target == "inventory" and img.key_fields == ("product_id",)
    assert img.absent == [(1,)]
    assert img.present == [{"product_id": 2, "quantity_available": 7}]
    sql_obj, keys, _ = conn.cur.execute_values_calls[0]
    assert "SELECT" in repr(sql_obj) and keys == [(1,), (2,)]


def test_postgres_snapshot_of_an_empty_batch_reads_nothing():
    conn = _FakeConn()
    sink = _pg_sink(conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    img = sink.snapshot("inventory", binding, _cast_stock_sample().iloc[0:0])

    assert img.rows == 0 and conn.cur.execute_values_calls == []


def test_postgres_undo_deletes_absent_keys_and_upserts_old_rows():
    conn = _FakeConn()
    sink = _pg_sink(conn)  # a fresh sink: no ensure_partition before
    img = BeforeImage("rows", "inventory", ("product_id",), [(1,)],
                      [{"product_id": 2, "quantity_available": 7}])

    assert sink.undo_image(img) == 2

    stmts = [repr(c[0]) for c in conn.cur.execute_values_calls]
    assert any("DELETE FROM" in s for s in stmts) and any("DO UPDATE SET" in s for s in stmts)
    assert conn.cur.execute_values_calls[0][1] == [(1,)]
    assert conn.cur.execute_values_calls[1][1] == [(2, 7)]


def test_postgres_undo_of_only_absent_keys_does_not_upsert():
    conn = _FakeConn()
    sink = _pg_sink(conn)

    sink.undo_image(BeforeImage("rows", "inventory", ("product_id",), [(1,)], []))

    assert len(conn.cur.execute_values_calls) == 1


def test_postgres_snapshot_and_undo_cast_keys_to_the_column_types():
    cfg = {"source": "stock", "columns": {
        "product_id": {"is_key": True, "db_type": "UUID"},
        "category_id": {"is_key": True, "db_type": "CHAR(5)"},
        "product_name": {}}}
    conn = _FakeConn()
    conn.cur.tables.add("t")
    conn.cur.column_types = {"product_id": "uuid", "category_id": "character(5)"}
    conn.cur.select_columns = ["product_id", "category_id", "product_name"]
    sink = _pg_sink(conn)
    binding = _bind_sample("t", cfg, _stock_sample(), "stock")

    img = sink.snapshot("t", binding, _stock_sample())

    assert img.key_fields == ("product_id", "category_id")
    assert conn.cur.templates[0] == "(%s::uuid, %s::character(5))"
    assert conn.cur.execute_values_calls[0][1] == [("1", "10"), ("2", "20")]  # composite
    sink.undo_image(img)
    assert conn.cur.templates[1] == "(%s::uuid, %s::character(5))"


def test_postgres_registers_uuid_on_its_own_connection(_patch_register_uuid):
    conn = _FakeConn()
    _pg_sink(conn)
    assert _patch_register_uuid == [((), {"conn_or_curs": conn})]


def test_postgres_column_types_are_fetched_once_per_table():
    conn = _FakeConn()
    conn.cur.select_columns = ["product_id", "quantity_available"]
    sink = _pg_sink(conn)
    binding = _bind_sample("inventory", INVENTORY_CFG, _stock_sample(), "stock")

    sink.snapshot("inventory", binding, _cast_stock_sample())
    sink.snapshot("inventory", binding, _cast_stock_sample())
    sink.undo_image(BeforeImage("rows", "inventory", ("product_id",), [(1,)],
                                [{"product_id": 2, "quantity_available": 7}]))

    assert conn.cur.catalog_queries == 1
    assert conn.cur.templates[:3] == ["(%s::bigint)"] * 3


def test_postgres_column_types_of_a_missing_table_are_not_cached():
    conn = _FakeConn()
    conn.cur.tables = set()
    sink = _pg_sink(conn)

    assert sink._column_types("inventory", ["product_id"]) == {}
    conn.cur.tables = {"inventory"}  # created later in the same run
    assert sink._column_types("inventory", ["product_id"]) == {"product_id": "bigint"}
    assert conn.cur.catalog_queries == 2


def test_postgres_undo_restores_a_key_listed_as_absent_and_present():
    # char(n) padding can make Python call a stored key absent; the old row is
    # still in ``present``, so the DELETE must run before the rewrite.
    conn = _FakeConn()
    sink = _pg_sink(conn)
    img = BeforeImage("rows", "inventory", ("product_id",), [(2,)],
                      [{"product_id": 2, "quantity_available": 7}])

    sink.undo_image(img)

    kinds = ["DELETE" if "DELETE FROM" in repr(c[0]) else "UPSERT" for c in conn.cur.execute_values_calls]
    assert kinds == ["DELETE", "UPSERT"]


def test_postgres_undo_sends_json_columns_back_as_json():
    from psycopg2.extras import Json
    conn = _FakeConn()
    conn.cur.column_types = {"payload": "jsonb", "product_id": "bigint"}
    sink = _pg_sink(conn)

    sink.undo_image(BeforeImage("rows", "inventory", ("product_id",), [],
                                [{"product_id": 2, "payload": {"a": [1]}}]))

    (_, (row,), _) = conn.cur.execute_values_calls[0]
    assert row[0] == 2 and isinstance(row[1], Json)


_ALL_RELS = _CONFIG["postgres"]["relationships"]


def test_postgres_dropped_by_schema_lists_only_existing_foreign_keys():
    conn = _FakeConn()
    sink = _pg_sink(conn, _ALL_RELS)

    (s,) = sink.dropped_by_schema()

    assert (s.kind, s.name, s.parent) == (
        "foreign_key", "products_categories_product_category_fk", "products")
    # recreated from the catalog's definition, so its options come back unchanged
    assert s.ddl == (
        'ALTER TABLE "public"."products" ADD CONSTRAINT "products_categories_product_category_fk" '
        "FOREIGN KEY (category_id) REFERENCES categories(category_id) ON DELETE CASCADE DEFERRABLE;"
    )


def test_postgres_missing_on_close_lists_the_foreign_keys_close_will_add():
    conn = _FakeConn()
    sink = _pg_sink(conn, _ALL_RELS)
    assert sink.missing_on_close() == []  # nothing created, close() adds nothing
    sink._created["products"] = PRODUCTS_CFG

    missing = sink.missing_on_close()

    assert len(missing) == len(_ALL_RELS) - 1
    assert "products_categories_product_category_fk" not in [m.name for m in missing]
    assert all(m.kind == "foreign_key" and "ADD CONSTRAINT" in m.ddl for m in missing)


def test_postgres_drop_and_restore_structures():
    conn = _FakeConn()
    sink = _pg_sink(conn)
    fk = Structure("foreign_key", "products_categories_product_category_fk",
                   parent="products", ddl="ALTER TABLE x ADD CONSTRAINT y;")

    sink.drop_structure(Structure("table", "inventory", True))
    sink.drop_structure(fk)
    sink.restore_structure(fk)
    sink.drop_structure(Structure("schema", "public", True))

    assert conn.cur.executed == [
        'DROP TABLE IF EXISTS "public"."inventory";',
        'ALTER TABLE IF EXISTS "public"."products" DROP CONSTRAINT IF EXISTS '
        '"products_categories_product_category_fk";',
        fk.ddl,
        'DROP SCHEMA IF EXISTS "public";',
    ]


# ---------------------------------------------------------------------------
# MongoSink: fake pymongo client
# ---------------------------------------------------------------------------


class _FakeCollection:
    def __init__(self):
        self.bulk_write_calls = []
        self.create_index_calls = []
        self.create_index_error = None
        self.find_calls = []
        self.find_result = []
        self.delete_many_calls = []
        self.indexes = {"_id_": {}}
        self.dropped_indexes = []
        self.drop_index_error = None

    def bulk_write(self, ops, ordered=True):
        self.bulk_write_calls.append((ops, ordered))

    def find(self, flt):
        self.find_calls.append(flt)
        return list(self.find_result)

    def delete_many(self, flt):
        self.delete_many_calls.append(flt)

    def index_information(self):
        return self.indexes

    def drop_index(self, name):
        if self.drop_index_error:
            raise self.drop_index_error
        self.dropped_indexes.append(name)

    def create_index(self, keys, **kw):
        if self.create_index_error:
            raise self.create_index_error
        self.create_index_calls.append((keys, kw))


class _FakeDB:
    def __init__(self):
        self.collections = {}
        self.existing = []
        self.dropped = []

    def __getitem__(self, name):
        return self.collections.setdefault(name, _FakeCollection())

    def list_collection_names(self):
        return list(self.existing)

    def drop_collection(self, name):
        self.dropped.append(name)


class _FakeClient:
    def __init__(self):
        self.closed = False
        self.dbs = {}

    def __getitem__(self, name):
        return self.dbs.setdefault(name, _FakeDB())

    def close(self):
        self.closed = True


def test_mongo_write_batch_replaces_by_key_in_one_ordered_bulk_write():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock"
    )

    written = sink.write_batch("product_catalog", binding, _stock_sample())

    assert written == 3  # the repeated key is sent too: the ordered replaces make the last win
    coll = client.dbs["shop"].collections["product_catalog"]
    (ops, ordered), = coll.bulk_write_calls
    assert ordered is True and len(ops) == 3
    assert all(isinstance(op, ReplaceOne) and op._upsert for op in ops)
    assert ops[0]._filter == {"product_id": "1"}
    assert ops[0]._doc["category"] == {"category_id": "10", "category_name": "Cat A"}
    assert ops[0]._doc["stock"]["quantity_available"] == "5"


def test_mongo_key_fields_are_the_target_names_of_the_key_leaves():
    assert mongo_key_fields(PRODUCT_CATALOG_CFG) == ["product_id"]
    cfg = {"columns": {"a": {"is_key": True, "schema_column": "aa"}, "b": {}, "c": {"is_key": True}}}
    assert mongo_key_fields(cfg) == ["aa", "c"]


def test_mongo_write_batch_empty_inserts_nothing():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock"
    )

    written = sink.write_batch("product_catalog", binding, _stock_sample().iloc[0:0])

    assert written == 0
    assert "product_catalog" not in client.dbs["shop"].collections


def test_mongo_ensure_partition_creates_the_unique_key_index():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock"
    )
    sink.create_schema()
    sink.ensure_partition("product_catalog", binding)
    coll = client.dbs["shop"].collections["product_catalog"]
    assert coll.create_index_calls == [([("product_id", 1)], {"unique": True, "name": "pic_key"})]


def test_mongo_duplicate_keys_left_by_an_earlier_version_are_explained():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock"
    )
    client.dbs["shop"]["product_catalog"].create_index_error = DuplicateKeyError("E11000")
    with pytest.raises(ImportExecutionError, match="already holds documents with a repeated key"):
        sink.ensure_partition("product_catalog", binding)


@pytest.mark.parametrize("code", [85, 86])
def test_mongo_a_pic_key_index_with_other_keys_is_explained(code):
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock"
    )
    client.dbs["shop"]["product_catalog"].create_index_error = OperationFailure(
        "Index with name: pic_key already exists with different options", code=code)
    with pytest.raises(ImportExecutionError,
                       match=r"(?s)'product_catalog'.*pic_key.*product_id.*dropIndex"):
        sink.ensure_partition("product_catalog", binding)


ORDER_ITEMS_CFG = {"source": "itens", "columns": {
    "order_number": {"is_key": True}, "user_id": {},
    "itens": [{"product_id": {}, "qty": {}}]}}


def _order_rows(rows):
    return pd.DataFrame(rows, columns=["order_number", "user_id", "product_id", "qty"]).assign(
        **{SOURCE_COLUMN: "itens"})


def _order_sink():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    sample = _order_rows([["1", "u1", "p1", "2"], ["2", "u2", "p3", "1"]])
    binding = _bind_sample("pedidos", ORDER_ITEMS_CFG, sample, "itens")
    return client, sink, binding


def _ops(client, collection="pedidos"):
    return [op for ops, _ in client.dbs["shop"].collections[collection].bulk_write_calls for op in ops]


def test_mongo_array_replace_then_push_in_row_order():
    client, sink, binding = _order_sink()
    batch = _order_rows([["1", "u1", "p1", "2"], ["2", "u2", "p3", "1"], ["1", "u1b", "p2", "1"]])
    assert sink.write_batch("pedidos", binding, batch) == 3
    ops = _ops(client)
    assert [type(op) for op in ops] == [ReplaceOne, ReplaceOne, UpdateOne]
    assert ops[0]._filter == {"order_number": "1"} and ops[0]._upsert
    assert ops[0]._doc == {"order_number": "1", "user_id": "u1", "itens": [{"product_id": "p1", "qty": "2"}]}
    assert ops[2]._doc == {"$set": {"order_number": "1", "user_id": "u1b"},
                           "$push": {"itens": {"product_id": "p2", "qty": "1"}}}


def test_mongo_array_seen_keys_span_batches():
    client, sink, binding = _order_sink()
    sink.write_batch("pedidos", binding, _order_rows([["1", "u1", "p1", "2"]]))
    sink.write_batch("pedidos", binding, _order_rows([["1", "u1", "p2", "1"]]))
    assert [type(op) for op in _ops(client)] == [ReplaceOne, UpdateOne]


def test_mongo_array_new_import_replaces_again():
    client, sink, binding = _order_sink()
    sink.write_batch("pedidos", binding, _order_rows([["1", "u1", "p1", "2"]]))
    again = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    again.write_batch("pedidos", binding, _order_rows([["1", "u1", "p1", "2"]]))
    assert [type(op) for op in _ops(client)] == [ReplaceOne, ReplaceOne]


def test_mongo_array_empty_item_pushes_nothing():
    client, sink, binding = _order_sink()
    sink.write_batch("pedidos", binding, _order_rows([["3", "u3", "", ""], ["3", "u3", "", ""]]))
    first, second = _ops(client)
    assert first._doc["itens"] == []
    assert isinstance(second, UpdateOne) and second._doc == {"$set": {"order_number": "3", "user_id": "u3"}}


def test_mongo_array_seen_keys_are_per_collection():
    client, sink, binding = _order_sink()
    sink.write_batch("pedidos_sc", binding, _order_rows([["1", "u1", "p1", "2"]]))
    sink.write_batch("pedidos_rs", binding, _order_rows([["1", "u1", "p1", "2"]]))
    assert isinstance(_ops(client, "pedidos_sc")[0], ReplaceOne)
    assert isinstance(_ops(client, "pedidos_rs")[0], ReplaceOne)


def test_mongo_snapshot_of_a_document_with_an_array():
    client, sink, binding = _order_sink()
    stored = {"_id": 7, "order_number": "1", "user_id": "u1", "itens": [{"product_id": "p0", "qty": "1"}]}
    client["shop"]["pedidos"].find_result = [stored]
    image = sink.snapshot("pedidos", binding, _order_rows([["1", "u1", "p1", "2"], ["1", "u1", "p2", "1"]]))
    assert image.present == [stored] and image.absent == []


def test_mongo_close_closes_client():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    sink.close()
    assert client.closed is True


# ---------------------------------------------------------------------------
# RedisSink: fake redis client (pipeline style, mirrors test_importer_write_batching)
# ---------------------------------------------------------------------------


class _FakeRedisPipeline:
    def __init__(self, parent):
        self.parent = parent
        self.queued = []

    def set(self, k, v):
        self.queued.append((k, v))
        self.parent.ops.append(("set", k, v))
        return self

    def delete(self, k):
        self.parent.ops.append(("delete", k))
        return self

    def hset(self, k, mapping=None):
        self.parent.ops.append(("hset", k, dict(mapping)))
        return self

    def execute(self):
        self.parent.pipeline_execs += 1
        self.parent.sets.extend(self.queued)
        self.queued = []
        return []


class _FakeUndoPipeline:
    def __init__(self, parent):
        self.parent = parent
        self.commands = []
        self.executed = False

    def dump(self, k):
        self.commands.append(("dump", k))
        return self

    def pttl(self, k):
        self.commands.append(("pttl", k))
        return self

    def delete(self, k):
        self.commands.append(("delete", k))
        return self

    def restore(self, k, ttl, v, replace=False):
        self.commands.append(("restore", k, ttl, v, replace))
        return self

    def execute(self):
        self.executed = True
        return self.parent.pipeline_result


class _FakeRedisClient:
    def __init__(self):
        self.pipeline_result = []
        self.pipelines = []
        self.set_calls = 0
        self.pipeline_execs = 0
        self.sets = []
        self.ops = []
        self.closed = False

    def ping(self):
        return True

    def set(self, k, v):
        self.set_calls += 1

    def pipeline(self, transaction=False):
        if getattr(self, "undo_mode", False):
            p = _FakeUndoPipeline(self)
            self.pipelines.append(p)
            return p
        return _FakeRedisPipeline(self)

    def close(self):
        self.closed = True


def _user_session_sample():
    return pd.DataFrame(
        {
            "user_id": ["u1", "u2", "u3"],
            "user_name": ["Alice", "Bob", "Carol"],
            "user_email": ["a@x.com", "b@x.com", "c@x.com"],
            "timestamp": ["2023-01-01", "2023-01-02", "2023-01-03"],
            SOURCE_COLUMN: ["select_product", "select_product", "select_product"],
        }
    )


def test_redis_write_batch_pipelines_all_rows_in_one_call():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "user_session", USER_SESSION_CFG, _user_session_sample(), "select_product"
    )

    written = sink.write_batch("user_session", binding, _user_session_sample())

    assert written == 3
    assert client.set_calls == 0
    assert client.pipeline_execs == 1
    assert len(client.sets) == 3
    assert {k for k, _ in client.sets} == {"u1", "u2", "u3"}


USER_SESSION_HASH_CFG = {**USER_SESSION_CFG, "value_type": "hash"}


def test_redis_hash_write_deletes_before_hset():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    sample = _user_session_sample()
    binding = _bind_sample("user_session", USER_SESSION_HASH_CFG, sample, "select_product")

    assert sink.write_batch("user_session", binding, sample) == 3
    assert client.pipeline_execs == 1
    assert client.ops[:2] == [
        ("delete", "u1"),
        ("hset", "u1", {"user_name": "Alice", "user_email": "a@x.com", "last_seen": "2023-01-01"}),
    ]
    assert [op[0] for op in client.ops] == ["delete", "hset"] * 3


def test_redis_hash_row_with_all_fields_null_only_deletes():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    sample = _user_session_sample().iloc[:1].copy()
    for c in ("user_name", "user_email", "timestamp"):
        sample[c] = None
    binding = _bind_sample("user_session", USER_SESSION_HASH_CFG, _user_session_sample(),
                           "select_product")

    assert sink.write_batch("user_session", binding, sample) == 1
    assert client.ops == [("delete", "u1")]


def test_redis_json_write_still_sets():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    sample = _user_session_sample()
    binding = _bind_sample("user_session", USER_SESSION_CFG, sample, "select_product")
    sink.write_batch("user_session", binding, sample)
    assert [op[0] for op in client.ops] == ["set"] * 3


def test_redis_hash_snapshot_dumps_the_written_keys():
    client, sink, _ = _redis_undo_fixture()
    binding = _bind_sample("user_session", USER_SESSION_HASH_CFG, _user_session_sample(),
                           "select_product")
    client.undo_mode = True
    client.pipeline_result = [None, -2] * 3
    image = sink.snapshot("user_session", binding, _user_session_sample())
    assert image.absent == [("u1",), ("u2",), ("u3",)]


def test_redis_write_batch_empty_does_nothing():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "user_session", USER_SESSION_CFG, _user_session_sample(), "select_product"
    )

    written = sink.write_batch("user_session", binding, _user_session_sample().iloc[0:0])

    assert written == 0
    assert client.pipeline_execs == 0


def test_redis_create_schema_and_ensure_partition_are_noops():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "user_session", USER_SESSION_CFG, _user_session_sample(), "select_product"
    )

    sink.create_schema()
    sink.ensure_partition("user_session", binding)

    assert client.pipeline_execs == 0
    assert client.set_calls == 0


def test_redis_ping_failure_raises_import_execution_error():
    class _BadRedisClient:
        def ping(self):
            raise ConnectionError("boom")

    with pytest.raises(ImportExecutionError):
        RedisSink({"connection": {}}, client_factory=lambda c: _BadRedisClient())


def _redis_undo_fixture():
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    binding = _bind_sample(
        "user_session", USER_SESSION_CFG, _user_session_sample(), "select_product"
    )
    return client, sink, binding


def test_redis_has_no_structures():
    _, sink, binding = _redis_undo_fixture()
    assert sink.missing_partition("user_session", binding) == []
    sink.drop_structure(None)  # no-op, must not raise


def test_redis_snapshot_dumps_values_and_ttls_in_one_pipeline():
    client, sink, binding = _redis_undo_fixture()
    client.undo_mode = True
    # DUMP/PTTL per key: u1 missing, u2 present with a TTL, u3 present without TTL
    client.pipeline_result = [None, -2, b"\x00dump2", 5000, b"\x00dump3", -1]
    img = sink.snapshot("user_session", binding, _user_session_sample())
    assert len(client.pipelines) == 1
    assert client.pipelines[0].commands == [
        ("dump", "u1"), ("pttl", "u1"), ("dump", "u2"), ("pttl", "u2"),
        ("dump", "u3"), ("pttl", "u3"),
    ]
    assert img.key_fields == ("key",)
    assert img.absent == [("u1",)]
    assert img.present == [
        {"key": "u2", "value": b"\x00dump2", "pttl": 5000},
        {"key": "u3", "value": b"\x00dump3", "pttl": -1},
    ]


def test_redis_snapshot_dedupes_keys_and_skips_pipeline_when_empty():
    client, sink, binding = _redis_undo_fixture()
    client.undo_mode = True
    client.pipeline_result = [None, -2]
    batch = _user_session_sample().iloc[[0, 0]]
    img = sink.snapshot("user_session", binding, batch)
    assert client.pipelines[0].commands == [("dump", "u1"), ("pttl", "u1")]
    assert img.absent == [("u1",)]
    empty = sink.snapshot("user_session", binding, batch.iloc[0:0])
    assert len(client.pipelines) == 1 and empty.rows == 0


def test_redis_undo_deletes_then_restores_with_ttl_in_one_pipeline():
    client, sink, binding = _redis_undo_fixture()
    client.undo_mode = True
    img = BeforeImage(
        "rows", "user_session", ("key",), [("u1",)],
        [
            {"key": "u2", "value": b"d2", "pttl": 5000},
            {"key": "u3", "value": b"d3", "pttl": -1},
        ],
    )
    assert sink.undo_image(img) == 3
    assert len(client.pipelines) == 1
    assert client.pipelines[-1].commands == [
        ("delete", "u1"),
        ("restore", "u2", 5000, b"d2", True),
        ("restore", "u3", 0, b"d3", True),
    ]
    assert client.pipelines[-1].executed


def test_redis_undo_empty_image_does_nothing():
    client, sink, binding = _redis_undo_fixture()
    client.undo_mode = True
    img = BeforeImage("rows", "user_session", ("key",), [], [])
    assert sink.undo_image(img) == 0
    assert client.pipelines == []


@pytest.mark.parametrize("finish", ["close", "abort"])
def test_redis_close_and_abort_close_the_client(finish):
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    getattr(sink, finish)()
    assert client.closed is True


def test_redis_write_batch_is_one_pipeline_however_large_the_batch():
    """The importer's helper re-chunks at 1000 by default; a sink batch is one."""
    client = _FakeRedisClient()
    sink = RedisSink({"connection": {}}, client_factory=lambda c: client)
    ids = [f"u{i}" for i in range(1500)]
    batch = pd.DataFrame({
        "user_id": ids, "user_name": ids, "user_email": ids, "timestamp": ids,
        SOURCE_COLUMN: ["select_product"] * len(ids),
    })
    binding = _bind_sample("user_session", USER_SESSION_CFG, batch, "select_product")

    assert sink.write_batch("user_session", binding, batch) == 1500
    assert client.pipeline_execs == 1


# ---------------------------------------------------------------------------
# CassandraSink: fake (cluster, session); execute_concurrent_with_args patched
# on the importer module (where _write_batched looks it up).
# ---------------------------------------------------------------------------


class _FakeCassSession:
    def __init__(self):
        self.executes = []
        self.prepared = []
        self.keyspace = None

    def execute(self, stmt, params=None):
        self.executes.append(stmt)
        return []

    def prepare(self, cql):
        self.prepared.append(cql)
        return ("prep", cql)

    def set_keyspace(self, ks):
        self.keyspace = ks


class _FakeCassCluster:
    def __init__(self):
        self.shutdown_called = False

    def shutdown(self):
        self.shutdown_called = True


def _activity_sample():
    return pd.DataFrame(
        {
            "user_id": ["u1", "u2"],
            "timestamp": ["2023-01-01 10:00:00", "2023-01-02 11:00:00"],
            "product_id": ["1", "2"],
            "order_number": ["o1", "o2"],
            "selected_product_id": ["s1", "s2"],
            "shopping_cart_id": ["c1", "c2"],
            SOURCE_COLUMN: ["stock", "stock"],
        }
    )


def test_cassandra_ensure_partition_issues_table_ddl_and_caches_prepared():
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )
    binding = _bind_sample(
        "user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock"
    )

    sink.ensure_partition("user_activity_log", binding)

    assert any("CREATE TABLE IF NOT EXISTS" in s for s in session.executes)
    assert any('"user_activity_log"' in s for s in session.executes)
    assert session.keyspace == "ecom"
    assert len(session.prepared) == 1
    assert "INSERT INTO" in session.prepared[0]

    sink.ensure_partition("user_activity_log", binding)  # second call is a no-op
    assert len(session.prepared) == 1


def test_cassandra_create_schema_issues_keyspace_ddl():
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )

    sink.create_schema()

    assert any('CREATE KEYSPACE IF NOT EXISTS "ecom"' in s for s in session.executes)
    assert session.keyspace == "ecom"


def test_cassandra_write_batch_uses_concurrency_64(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    calls = {"concurrency": None, "rows": 0, "n": 0}

    def fake_concurrent(session, prepared, params, concurrency=64, **kw):
        calls["concurrency"] = concurrency
        calls["rows"] = len(list(params))
        calls["n"] += 1
        return []

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )
    binding = _bind_sample(
        "user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock"
    )
    sink.ensure_partition("user_activity_log", binding)

    written = sink.write_batch("user_activity_log", binding, _activity_sample())

    assert written == 2
    assert calls["n"] == 1
    assert calls["concurrency"] == 64
    assert calls["rows"] == 2


def test_cassandra_write_batch_keeps_the_last_row_of_a_repeated_key(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    sent = []

    def fake_concurrent(session, prepared, params, concurrency=64, **kw):
        sent.extend(list(params))
        return []

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )
    binding = _bind_sample(
        "user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock"
    )
    sink.ensure_partition("user_activity_log", binding)
    batch = _activity_sample().iloc[[0, 0]].reset_index(drop=True)
    batch["product_id"] = ["first", "second"]

    written = sink.write_batch("user_activity_log", binding, batch)

    assert written == 1
    assert len(sent) == 1
    ordered_src = sink._tables["user_activity_log"][1]
    assert sent[0][ordered_src.index("product_id")] == "second"


def test_cassandra_write_batch_empty_does_nothing(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    called = {"n": 0}

    def fake_concurrent(*a, **k):
        called["n"] += 1
        return []

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )
    binding = _bind_sample(
        "user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock"
    )
    sink.ensure_partition("user_activity_log", binding)

    written = sink.write_batch("user_activity_log", binding, _activity_sample().iloc[0:0])

    assert written == 0
    assert called["n"] == 0


def test_cassandra_write_batch_raises_when_driver_unavailable(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    monkeypatch.setattr(ci, "execute_concurrent_with_args", None)
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )
    binding = _bind_sample(
        "user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock"
    )
    sink.ensure_partition("user_activity_log", binding)

    with pytest.raises(ImportExecutionError):
        sink.write_batch("user_activity_log", binding, _activity_sample())


def test_cassandra_close_shuts_down_cluster():
    session = _FakeCassSession()
    cluster = _FakeCassCluster()
    sink = CassandraSink(
        {"connection": {"keyspace": "ecom"}}, session_factory=lambda c: (cluster, session)
    )

    sink.close()

    assert cluster.shutdown_called is True


class _RowsCassSession(_FakeCassSession):
    """Answers system_schema queries from ``schema_rows`` (keyed by a substring)."""

    def __init__(self, schema_rows=None, fail_drop_table=False):
        super().__init__()
        self.schema_rows = schema_rows or {}
        self.fail_drop_table = fail_drop_table

    def execute(self, stmt, params=None):
        self.executes.append(stmt)
        if self.fail_drop_table and stmt.startswith("DROP TABLE"):
            raise RuntimeError("Keyspace ecommerce doesn't exist")
        for key, rows in self.schema_rows.items():
            if key in stmt:
                return rows
        return []


def _cass_session_with_keyspace():
    from collections import namedtuple
    Row = namedtuple("Row", "keyspace_name")
    return _RowsCassSession({"system_schema.keyspaces": [Row("ecommerce")]})


def _cass_sink(session=None):
    session = session or _FakeCassSession()
    return CassandraSink(
        {"connection": {"keyspace": "ecommerce"}},
        session_factory=lambda c: (_FakeCassCluster(), session),
    ), session


def _cass_bound_sink(session=None):
    sink, session = _cass_sink(session)
    binding = _bind_sample("user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock")
    sink.ensure_partition("user_activity_log", binding)
    return sink, session, binding


def test_cassandra_missing_schema_reports_a_new_keyspace():
    from collections import namedtuple
    Row = namedtuple("Row", "keyspace_name")
    sink, _ = _cass_sink(_RowsCassSession({"system_schema.keyspaces": [Row("system")]}))
    assert sink.missing_schema() == [Structure("keyspace", "ecommerce", implies_empty=True)]
    sink, _ = _cass_sink(_RowsCassSession({"system_schema.keyspaces": [Row("ecommerce")]}))
    assert sink.missing_schema() == []


def test_cassandra_missing_partition_reports_a_new_table():
    from collections import namedtuple
    Row = namedtuple("Row", "table_name")
    sink, _ = _cass_sink()
    binding = _bind_sample("user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock")
    assert sink.missing_partition("user_activity_log", binding) == [
        Structure("table", "user_activity_log", implies_empty=True)]
    sink, _ = _cass_sink(_RowsCassSession({"system_schema.tables": [Row("user_activity_log")]}))
    assert sink.missing_partition("user_activity_log", binding) == []


def test_cassandra_snapshot_selects_by_full_primary_key(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci
    from collections import namedtuple

    sink, session, binding = _cass_bound_sink()
    ordered_src = sink._tables["user_activity_log"][1]
    n_pk = len(CASSANDRA_CFG["cassandra_partition"]) + len(CASSANDRA_CFG["cassandra_cluster"])
    seen = {}

    def fake_concurrent(sess, prepared, params, concurrency=64, **kw):
        params = list(params)
        seen.update(prepared=prepared, params=params, concurrency=concurrency, kw=kw)
        Row = namedtuple("Row", "user_id event_time extra")
        return [(True, []), (True, [Row(params[1][0], params[1][1], None)])]

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    img = sink.snapshot("user_activity_log", binding, _activity_sample())

    assert seen["prepared"][1] == (
        'SELECT * FROM "user_activity_log" WHERE "user_id" = ? AND "event_time" = ?')
    assert seen["concurrency"] == 64 and seen["kw"]["raise_on_first_error"] is True
    assert len(seen["params"][0]) == n_pk
    assert img.kind == "rows" and img.target == "user_activity_log"
    assert img.key_fields == ("user_id", "event_time")
    assert len(img.absent) == 1 and len(img.present) == 1
    assert img.present[0]["user_id"] == "u2"
    assert img.present[0]["extra"] is None
    # prepared once per table/columns, not per batch
    n = len(session.prepared)
    sink.snapshot("user_activity_log", binding, _activity_sample())
    assert len(session.prepared) == n


def test_cassandra_snapshot_dedupes_keys(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    sink, _, binding = _cass_bound_sink()
    sent = []

    def fake_concurrent(sess, prepared, params, concurrency=64, **kw):
        sent.extend(list(params))
        return [(True, [])] * len(sent)

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    batch = _activity_sample().iloc[[0, 0]].reset_index(drop=True)
    img = sink.snapshot("user_activity_log", binding, batch)
    assert len(sent) == 1 and len(img.absent) == 1


def test_cassandra_undo_deletes_new_rows_and_reinserts_old_ones_with_nulls(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    sink, session = _cass_sink(_cass_session_with_keyspace())
    calls = []

    def fake_concurrent(sess, prepared, params, concurrency=64, **kw):
        calls.append((prepared[1], list(params), concurrency, kw))
        return []

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    img = BeforeImage("rows", "user_activity_log", ("user_id", "event_time"),
                      absent=[("u1", "t1")],
                      present=[{"user_id": "u2", "event_time": "t2", "product_id": None}])

    assert sink.undo_image(img) == 2
    assert any(c.startswith('DELETE FROM "user_activity_log" WHERE') for c in session.prepared)
    cql, params, conc, kw = calls[0]
    assert cql.startswith("DELETE") and params == [("u1", "t1")] and conc == 64
    assert kw["raise_on_first_error"] is True
    cql, params, _, _ = calls[1]
    assert cql.startswith('INSERT INTO "user_activity_log"') and '"product_id"' in cql
    assert params[0][2] is None


def test_cassandra_undo_finishes_deletes_before_inserts(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    sink, _ = _cass_sink(_cass_session_with_keyspace())
    order = []
    monkeypatch.setattr(ci, "execute_concurrent_with_args",
                        lambda s, p, params, **kw: order.append(p[1].split()[0]) or [])
    img = BeforeImage("rows", "t", ("k",), absent=[("a",)], present=[{"k": "a", "v": 1}])
    sink.undo_image(img)
    assert order == ["DELETE", "INSERT"]


def test_cassandra_undo_is_a_noop_when_the_keyspace_is_gone(monkeypatch, caplog):
    import polyglotimportcsv.importers.cassandra_importer as ci

    session = _RowsCassSession()  # system_schema.keyspaces lists nothing
    session.set_keyspace = lambda ks: (_ for _ in ()).throw(RuntimeError("no keyspace"))
    sink, _ = _cass_sink(session)
    monkeypatch.setattr(ci, "execute_concurrent_with_args",
                        lambda *a, **k: pytest.fail("nothing should be sent"))
    img = BeforeImage("rows", "t", ("k",), absent=[("a",)], present=[{"k": "b", "v": 1}])
    with caplog.at_level(logging.WARNING):
        assert sink.undo_image(img) == 0
    assert "ecommerce" in caplog.text and "t" in caplog.text and "gone" in caplog.text


def test_cassandra_undo_twice_sends_the_same_statements(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    sink, _ = _cass_sink(_cass_session_with_keyspace())
    sent = []
    monkeypatch.setattr(ci, "execute_concurrent_with_args",
                        lambda s, p, params, **kw: sent.append((p[1], list(params))) or [])
    img = BeforeImage("rows", "t", ("k",), absent=[("a",)], present=[{"k": "b", "v": 1}])
    assert sink.undo_image(img) == 2
    first = list(sent)
    sent.clear()
    assert sink.undo_image(img) == 2
    assert sent == first


def test_cassandra_drop_structures():
    sink, session = _cass_sink()
    sink.drop_structure(Structure("table", "user_activity_log", True))
    sink.drop_structure(Structure("keyspace", "ecommerce", True))
    assert session.executes[-2:] == [
        'DROP TABLE IF EXISTS "ecommerce"."user_activity_log";',
        'DROP KEYSPACE IF EXISTS "ecommerce";']


def test_cassandra_drop_table_of_a_vanished_keyspace_is_a_noop():
    sink, session = _cass_sink(_RowsCassSession(fail_drop_table=True))
    sink.drop_structure(Structure("table", "user_activity_log", True))  # must not raise


def test_cassandra_drop_table_error_with_existing_keyspace_propagates():
    from collections import namedtuple
    Row = namedtuple("Row", "keyspace_name")
    sink, _ = _cass_sink(_RowsCassSession(
        {"system_schema.keyspaces": [Row("ecommerce")]}, fail_drop_table=True))
    with pytest.raises(RuntimeError):
        sink.drop_structure(Structure("table", "user_activity_log", True))


# ---------------------------------------------------------------------------
# Neo4jSink: fake driver/session/tx. Nodes only; relationships are out of scope.
# ---------------------------------------------------------------------------


class _FakeNeoTx:
    def __init__(self, recorder):
        self.recorder = recorder

    def run(self, q, **params):
        self.recorder["tx_run"].append((q, params))
        return []


class _FakeNeoSession:
    def __init__(self, recorder):
        self.recorder = recorder

    def run(self, q, **params):
        self.recorder["run"].append((q, params))
        return []

    def execute_write(self, fn, *a, **k):
        return fn(_FakeNeoTx(self.recorder), *a, **k)


class _FakeNeoDriver:
    def __init__(self, recorder):
        self.recorder = recorder
        self.closed = False

    def verify_connectivity(self):
        pass

    def session(self, database=None):
        return _FakeNeoSession(self.recorder)

    def close(self):
        self.closed = True


def _user_sample(ids):
    return pd.DataFrame(
        {
            "user_id": list(ids),
            "user_name": [f"name-{i}" for i in ids],
            "user_email": [f"{i}@x.com" for i in ids],
            SOURCE_COLUMN: ["purchase"] * len(ids),
        }
    )


NEO4J_PRODUCT_CFG = NEO4J_CFG["entities"]["Product"]
PURCHASED_RSPEC = NEO4J_CFG["relationships"]["PURCHASED"]


def _purchase_rel_chunk():
    # The 'from' (User) source is 'purchase', which carries user_id, product_id
    # (the two endpoint FKs) plus the edge props order_number/quantity/price/rating.
    return pd.DataFrame(
        {
            "user_id": ["u1", "u2"],
            "product_id": ["p1", "p2"],
            "order_number": ["o1", "o2"],
            "quantity": ["1", "2"],
            "price": ["10", "20"],
            "rating": ["5", "4"],
            SOURCE_COLUMN: ["purchase", "purchase"],
        }
    )


def test_neo4j_ensure_partition_creates_uniqueness_constraint():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u1", "u2"]), "purchase"
    )

    sink.ensure_partition("User", binding)

    assert any("CONSTRAINT" in q and "UNIQUE" in q for q, _ in rec["run"])


def test_neo4j_ensure_partition_names_its_constraint():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u1"]), "purchase"
    )

    sink.ensure_partition("User", binding)

    assert neo4j_constraint_name("User", ["user_id"]) == "pic_User_user_id_unique"
    assert rec["run"][0][0] == ("CREATE CONSTRAINT pic_User_user_id_unique IF NOT EXISTS "
                                "FOR (n:User) REQUIRE n.user_id IS UNIQUE")


def test_neo4j_write_batch_unwind_merges_nodes():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u1", "u2", "u3"]), "purchase"
    )

    written = sink.write_batch("User", binding, _user_sample(["u1", "u2", "u3"]))

    assert written == 3
    node_batches = [p for q, p in rec["tx_run"] if "UNWIND" in q and "MERGE (n" in q]
    assert len(node_batches) == 1
    assert sum(len(p["batch"]) for p in node_batches) == 3
    keys = {row["k"]["user_id"] for p in node_batches for row in p["batch"]}
    assert keys == {"u1", "u2", "u3"}


def test_neo4j_write_batch_is_one_unwind_however_large_the_batch():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    ids = [f"u{i}" for i in range(1500)]
    binding = _bind_sample("User", NEO4J_USER_CFG, _user_sample(ids), "purchase")

    written = sink.write_batch("User", binding, _user_sample(ids))

    assert written == 1500
    node_batches = [p for q, p in rec["tx_run"] if "UNWIND" in q and "MERGE (n" in q]
    assert len(node_batches) == 1
    assert len(node_batches[0]["batch"]) == 1500


def test_neo4j_write_batch_empty_does_nothing():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u1"]), "purchase"
    )

    written = sink.write_batch("User", binding, _user_sample(["u1"]).iloc[0:0])

    assert written == 0
    assert rec["tx_run"] == []


def test_neo4j_nodes_replace_all_properties_and_the_last_row_wins():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u0", "u1"]), "purchase"
    )
    batch = _user_sample(["u0", "u1", "u0"])
    batch["user_name"] = ["a", "b", "c"]

    written = sink.write_batch("User", binding, batch)

    assert written == 3
    q, params = rec["tx_run"][0]
    payload = params["batch"]
    assert "SET n = row.props" in q and "+=" not in q
    assert [r["k"] for r in payload] == [{"user_id": u} for u in ("u0", "u1", "u0")]  # the last wins
    assert payload[-1]["props"]["user_id"] == payload[-1]["k"]["user_id"]  # the key stays in the props
    assert payload[-1]["props"]["user_name"] == "c"


def test_neo4j_rows_without_a_key_are_left_out():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)
    binding = _bind_sample(
        "User", NEO4J_USER_CFG, _user_sample(["u0", "u1"]), "purchase"
    )
    batch = _user_sample(["u0", "u1", "u2"])
    batch["user_id"] = ["u0", None, "u2"]

    assert sink.write_batch("User", binding, batch) == 2


class _ScriptTx:
    def __init__(self, sess):
        self.sess = sess

    def run(self, q, **params):
        self.sess.queries.append(q)
        self.sess.params.append(params)
        return self.sess.reply(q, params)


class _ScriptNeoSession:
    """Fake session: records each query; ``reply(q, params)`` scripts what the DB returns."""

    def __init__(self, reply=lambda q, p: []):
        self.queries, self.params, self.reply, self.reads = [], [], reply, 0

    def execute_read(self, fn, *a, **k):
        self.reads += 1
        return fn(_ScriptTx(self), *a, **k)

    def execute_write(self, fn, *a, **k):
        return fn(_ScriptTx(self), *a, **k)


def _neo_sink(session):
    class _Drv:
        def session(self, database=None):
            return session

        def close(self):
            pass

    return Neo4jSink({"connection": {}}, driver_factory=lambda c: _Drv())


def _neo_user_binding():
    return _bind_sample("User", NEO4J_USER_CFG, _user_sample(["u1", "u2"]), "purchase")


def test_neo4j_missing_partition_reports_the_constraint_only_when_absent():
    binding = _neo_user_binding()
    sink = _neo_sink(_ScriptNeoSession())
    assert sink.missing_partition("User", binding) == [Structure("constraint", "pic_User_user_id_unique")]
    sink = _neo_sink(_ScriptNeoSession(lambda q, p: [{"name": "pic_User_user_id_unique"}]))
    assert sink.missing_partition("User", binding) == []


def test_neo4j_snapshot_nodes_returns_old_properties_and_asks_the_db_for_absence():
    old = {"user_id": "u1", "user_name": "old"}

    def reply(q, p):
        assert p["keys"] == [{"user_id": "u1"}, {"user_id": "u2"}]
        return [{"i": 0, "props": old}, {"i": 1, "props": None}]

    session = _ScriptNeoSession(reply)
    img = _neo_sink(session).snapshot("User", _neo_user_binding(), _user_sample(["u1", "u2", "u1"]))
    q = session.queries[0]
    assert "OPTIONAL MATCH (n:User {user_id: k.user_id})" in q and "properties(n) AS props" in q
    assert img.kind == "rows" and img.target == "User" and img.key_fields == ("user_id",)
    assert img.present == [old] and img.absent == [("u2",)] and session.reads == 1


def test_neo4j_snapshot_nodes_maps_by_index_not_by_python_equality():
    # The driver hands back a key of another Python type than the batch; nothing compares them.
    session = _ScriptNeoSession(lambda q, p: [{"i": 0, "props": {"user_id": b"u1"}}])
    img = _neo_sink(session).snapshot("User", _neo_user_binding(), _user_sample(["u1"]))
    assert img.absent == [] and img.present == [{"user_id": b"u1"}]


def test_neo4j_snapshot_nodes_skips_missing_keys_and_empty_batch():
    batch = _user_sample(["u0", "u1", "u2"])
    batch["user_id"] = ["u0", None, "u2"]
    session = _ScriptNeoSession(lambda q, p: [])
    img = _neo_sink(session).snapshot("User", _neo_user_binding(), batch)
    assert img.absent == [("u0",), ("u2",)]
    session = _ScriptNeoSession()
    img = _neo_sink(session).snapshot("User", _neo_user_binding(), batch.iloc[0:0])
    assert img.rows == 0 and session.queries == []


def test_neo4j_undo_nodes_detach_deletes_new_and_resets_old_deleting_first():
    session = _ScriptNeoSession()
    sink = _neo_sink(session)
    img = BeforeImage("rows", "User", ("user_id",), [("u2",)], [{"user_id": "u1", "user_name": "old"}])
    assert sink.undo_image(img) == 2
    assert "DETACH DELETE n" in session.queries[0]
    assert "MERGE (n:User {user_id: row.k.user_id}) SET n = row.props" in session.queries[1]
    assert session.params[0]["keys"] == [{"user_id": "u2"}]
    assert session.params[1]["batch"] == [
        {"k": {"user_id": "u1"}, "props": {"user_id": "u1", "user_name": "old"}}]


def test_neo4j_undo_nodes_empty_image_does_nothing():
    session = _ScriptNeoSession()
    assert _neo_sink(session).undo_image(BeforeImage("rows", "User", ("user_id",), [], [])) == 0
    assert session.queries == []


# -- composite node keys ---------------------------------------------------------------

ENDERECO_CFG = {"source": "pessoas", "columns": {"rua": {"is_key": True}, "n": {"is_key": True},
                            "cidade": {"is_key": True}}}


def _endereco_sample(rows):
    return pd.DataFrame({"rua": [r[0] for r in rows], "n": [r[1] for r in rows],
                         "cidade": [r[2] for r in rows], SOURCE_COLUMN: ["pessoas"] * len(rows)})


def _endereco_binding():
    return _bind_sample("Endereco", ENDERECO_CFG, _endereco_sample([("X", 10, "F")]), "pessoas")


def test_neo4j_composite_constraint():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    Neo4jSink({"connection": {}}, driver_factory=lambda c: driver).ensure_partition(
        "Endereco", _endereco_binding())
    assert rec["run"][-1][0] == ("CREATE CONSTRAINT pic_Endereco_rua_n_cidade_unique IF NOT EXISTS "
                                   "FOR (n:Endereco) REQUIRE (n.rua, n.n, n.cidade) IS UNIQUE")


def test_neo4j_merge_nodes_on_every_key_part():
    session = _ScriptNeoSession()
    batch = _endereco_sample([("X", 10, "F"), ("X", 10, "F"), ("Y", None, "F")])
    assert _neo_sink(session).write_batch("Endereco", _endereco_binding(), batch) == 2
    assert ("MERGE (n:Endereco {rua: row.k.rua, n: row.k.n, cidade: row.k.cidade}) "
            "SET n = row.props") in session.queries[-1]
    assert [r["k"] for r in session.params[-1]["batch"]] == [{"rua": "X", "n": 10, "cidade": "F"}] * 2


def test_neo4j_falsy_key_part_makes_a_node():
    session = _ScriptNeoSession()
    batch = _endereco_sample([("X", 0, "F")])
    assert _neo_sink(session).write_batch("Endereco", _endereco_binding(), batch) == 1
    assert session.params[-1]["batch"][0]["k"] == {"rua": "X", "n": 0, "cidade": "F"}


def test_neo4j_missing_partition_compares_all_properties():
    session = _ScriptNeoSession()
    missing = _neo_sink(session).missing_partition("Endereco", _endereco_binding())
    assert session.params[-1]["keys"] == ["rua", "n", "cidade"]
    assert missing == [Structure("constraint", "pic_Endereco_rua_n_cidade_unique")]


def test_neo4j_snapshot_and_undo_composite_nodes():
    old = {"rua": "X", "n": 10, "cidade": "F", "extra": 1}
    session = _ScriptNeoSession(lambda q, p: [{"i": 0, "props": old}, {"i": 1, "props": None}])
    batch = _endereco_sample([("X", 10, "F"), ("Y", 2, "F")])
    img = _neo_sink(session).snapshot("Endereco", _endereco_binding(), batch)
    assert "OPTIONAL MATCH (n:Endereco {rua: k.rua, n: k.n, cidade: k.cidade})" in session.queries[0]
    assert img.key_fields == ("rua", "n", "cidade")
    assert img.absent == [("Y", 2, "F")] and img.present == [old]
    fresh = _ScriptNeoSession()
    assert _neo_sink(fresh).undo_image(img) == 2
    assert "DETACH DELETE n" in fresh.queries[0]
    assert fresh.params[0]["keys"] == [{"rua": "Y", "n": 2, "cidade": "F"}]
    assert ("MERGE (n:Endereco {rua: row.k.rua, n: row.k.n, cidade: row.k.cidade}) "
            "SET n = row.props") in fresh.queries[1]
    assert fresh.params[1]["batch"] == [{"k": {"rua": "X", "n": 10, "cidade": "F"}, "props": old}]


def _neo_purchase_bindings():
    ub = _bind_sample("User", NEO4J_USER_CFG, _purchase_rel_chunk(), "purchase")
    stock = pd.DataFrame({"product_id": ["p1"], "product_name": ["n"], "product_brand": ["b"]})
    pb = _bind_sample("Product", NEO4J_CFG["entities"]["Product"], stock, "stock")
    return ub, pb


def test_neo4j_snapshot_edges_by_endpoints_type_and_merge_keys():
    ub, pb = _neo_purchase_bindings()
    chunk = _purchase_rel_chunk()
    chunk = pd.concat([chunk, chunk.iloc[[0]]], ignore_index=True)  # a repeated edge counts once
    old = {"order_number": "o1", "quantity": 9}

    def reply(q, p):
        assert [r["a"]["user_id"] for r in p["rows"]] == ["u1", "u2"]
        return [{"i": 0, "props": old}, {"i": 1, "props": None}]

    session = _ScriptNeoSession(reply)
    img = _neo_sink(session).snapshot_relationships("PURCHASED", PURCHASED_RSPEC, ub, pb, chunk)
    q = session.queries[0]
    assert ("OPTIONAL MATCH (a:User {user_id: row.a.user_id})-[r:PURCHASED "
            "{order_number: row.mk.order_number}]->(b:Product {product_id: row.b.product_id})") in q
    assert "properties(r)" in q
    assert img.kind == "edges" and img.target == "PURCHASED"
    assert img.key_fields == ("a", "b", "order_number")
    assert img.absent == [(("u2",), ("p2",), "o2")]
    assert img.present == [{"a": {"user_id": "u1"}, "b": {"product_id": "p1"},
                            "mk": {"order_number": "o1"}, "props": old}]
    assert img.extra["from_label"] == "User" and img.extra["merge_keys"] == ["order_number"]
    assert img.extra["to_keys"] == ["product_id"] and img.extra["from_keys"] == ["user_id"]


def test_neo4j_undo_edges_deletes_new_and_resets_old_deleting_first():
    ub, pb = _neo_purchase_bindings()
    session = _ScriptNeoSession(lambda q, p: [{"i": 0, "props": {"order_number": "o1"}},
                                              {"i": 1, "props": None}])
    sink = _neo_sink(session)
    img = sink.snapshot_relationships("PURCHASED", PURCHASED_RSPEC, ub, pb, _purchase_rel_chunk())
    fresh = _ScriptNeoSession()
    assert _neo_sink(fresh).undo_image(img) == 2
    assert fresh.queries[0].rstrip().endswith("DELETE r")
    assert "SET r = row.props" in fresh.queries[1] and "MERGE (a)-[r:PURCHASED" in fresh.queries[1]
    assert fresh.params[0]["rows"] == [
        {"a": {"user_id": "u2"}, "b": {"product_id": "p2"}, "mk": {"order_number": "o2"}}]
    assert fresh.params[1]["rows"][0]["props"] == {"order_number": "o1"}


def test_neo4j_undo_edges_without_merge_keys():
    extra = {"from_label": "User", "from_key": "user_id", "to_label": "Product",
             "to_key": "product_id", "merge_keys": []}
    img = BeforeImage("edges", "BOUGHT", ("a_id", "b_id"), [("u2", "p2")],
                      [{"a_id": "u1", "b_id": "p1", "mk": {}, "props": {"q": 1}}], extra)
    session = _ScriptNeoSession()
    assert _neo_sink(session).undo_image(img) == 2
    assert "-[r:BOUGHT]->" in session.queries[0] and session.queries[0].rstrip().endswith("DELETE r")
    assert "MERGE (a)-[r:BOUGHT]->(b) SET r = row.props" in session.queries[1]
    assert session.params[0]["rows"] == [{"a": {"user_id": "u2"}, "b": {"product_id": "p2"}, "mk": {}}]
    assert session.params[1]["rows"] == [
        {"a": {"user_id": "u1"}, "b": {"product_id": "p1"}, "mk": {}, "props": {"q": 1}}]


def test_neo4j_drop_constraint_is_if_exists():
    session = _ScriptNeoSession()
    _neo_sink(session).drop_structure(Structure("constraint", "pic_User_user_id_unique"))
    assert session.queries[-1] == "DROP CONSTRAINT pic_User_user_id_unique IF EXISTS"


def test_neo4j_no_nodes_only_warning_when_relationships_declared(caplog):
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)

    with caplog.at_level(logging.WARNING, logger="polyglotimportcsv.sinks.neo4j_sink"):
        Neo4jSink(NEO4J_CFG, driver_factory=lambda c: driver)

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert not any("nodes only" in m for m in warnings)


def test_neo4j_no_warning_when_no_relationships_declared(caplog):
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)

    with caplog.at_level(logging.WARNING, logger="polyglotimportcsv.sinks.neo4j_sink"):
        Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    assert caplog.records == []


def test_neo4j_create_schema_is_a_noop():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    sink.create_schema()

    assert rec["run"] == []
    assert rec["tx_run"] == []


def test_neo4j_close_closes_driver():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    sink.close()

    assert driver.closed is True


def test_neo4j_write_relationships_unwind_merges_edges():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    from_binding = _bind_sample("User", NEO4J_USER_CFG, _user_sample(["u1", "u2"]), "purchase")
    to_binding = _bind_sample(
        "Product", NEO4J_PRODUCT_CFG,
        pd.DataFrame({"product_id": ["p1", "p2"], "product_name": ["a", "b"],
                      "product_brand": ["x", "y"], SOURCE_COLUMN: ["stock", "stock"]}),
        "stock",
    )

    count = sink.write_relationships("PURCHASED", PURCHASED_RSPEC, from_binding, to_binding, _purchase_rel_chunk())

    assert count == 2
    rel_batches = [p for q, p in rec["tx_run"] if "UNWIND" in q and "MERGE (a)" in q]
    assert len(rel_batches) == 1
    payload = rel_batches[0]["batch"]
    assert {r["a"]["user_id"] for r in payload} == {"u1", "u2"}
    assert {r["b"]["product_id"] for r in payload} == {"p1", "p2"}
    # order_number is the edge's is_key -> travels in the mk block, not rprops
    assert all("order_number" in r["mk"] for r in payload)


def test_relationship_columns_reads_both_endpoints_from_the_from_chunk():
    from_binding = _bind_sample("User", NEO4J_USER_CFG, _user_sample(["u1"]), "purchase")
    to_binding = _bind_sample(
        "Product", {"source": "stock", "columns": {"pid": {"is_key": True,
                                                           "csv_column": "product_id",
                                                           "schema_column": "code"}}},
        pd.DataFrame({"product_id": ["p1"], SOURCE_COLUMN: ["stock"]}), "stock",
    )
    cols = relationship_columns(PURCHASED_RSPEC, from_binding, to_binding,
                                list(_purchase_rel_chunk().columns))
    assert (cols.from_srcs, cols.to_srcs, cols.from_keys, cols.to_keys) == (
        ["user_id"], ["product_id"], ["user_id"], ["code"])
    assert (cols.merge_keys, cols.merge_src) == (["order_number"], ["order_number"])


def test_neo4j_write_relationships_skips_null_endpoints():
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    from_binding = _bind_sample("User", NEO4J_USER_CFG, _user_sample(["u1"]), "purchase")
    to_binding = _bind_sample(
        "Product", NEO4J_PRODUCT_CFG,
        pd.DataFrame({"product_id": ["p1"], "product_name": ["a"],
                      "product_brand": ["x"], SOURCE_COLUMN: ["stock"]}),
        "stock",
    )
    # A genuinely null endpoint key (None, as an all-NaN cast column would yield)
    # is dropped by _rel_rows_for_batch.
    chunk = pd.DataFrame(
        {"user_id": ["u1", None], "product_id": ["p1", "p2"], "order_number": ["o1", "o2"],
         "quantity": ["1", "2"], "price": ["10", "20"], "rating": ["5", "4"],
         SOURCE_COLUMN: ["purchase", "purchase"]}
    )

    count = sink.write_relationships("PURCHASED", PURCHASED_RSPEC, from_binding, to_binding, chunk)

    # The row with a null user_id (a_id None) is dropped; only 1 edge shaped.
    assert count == 1


def test_neo4j_write_relationships_skips_empty_text_endpoints():
    # An empty endpoint means no relationship: such a row is neither sent nor counted,
    # for either end.
    rec = {"run": [], "tx_run": []}
    driver = _FakeNeoDriver(rec)
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: driver)

    from_binding = _bind_sample("User", NEO4J_USER_CFG, _user_sample(["u1"]), "purchase")
    to_binding = _bind_sample(
        "Product", NEO4J_PRODUCT_CFG,
        pd.DataFrame({"product_id": ["p1"], "product_name": ["a"],
                      "product_brand": ["x"], SOURCE_COLUMN: ["stock"]}),
        "stock",
    )
    chunk = pd.DataFrame(
        {"user_id": ["u1", "", "u3", None], "product_id": ["p1", "p2", "", "p4"],
         "order_number": ["o1", "o2", "o3", "o4"], "quantity": ["1", "2", "3", "4"],
         "price": ["10", "20", "30", "40"], "rating": ["5", "4", "3", "2"],
         SOURCE_COLUMN: ["purchase"] * 4}
    )

    count = sink.write_relationships("PURCHASED", PURCHASED_RSPEC, from_binding, to_binding, chunk)

    assert count == 1
    (payload,) = [p["batch"] for q, p in rec["tx_run"] if "UNWIND" in q and "MERGE (a)" in q]
    assert [(r["a"]["user_id"], r["b"]["product_id"]) for r in payload] == [("u1", "p1")]


from bson import ObjectId

_OID = ObjectId()


def _mongo_fixture():
    client = _FakeClient()
    sink = MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client)
    binding = _bind_sample("product_catalog", PRODUCT_CATALOG_CFG, _stock_sample(), "stock")
    return client, sink, binding


def test_mongo_missing_partition_for_a_new_collection():
    client, sink, binding = _mongo_fixture()
    assert sink.missing_partition("product_catalog", binding) == [
        Structure("collection", "product_catalog", implies_empty=True),
        Structure("index", "pic_key", parent="product_catalog")]


def test_mongo_missing_partition_for_an_existing_collection_without_the_index():
    client, sink, binding = _mongo_fixture()
    client.dbs["shop"].existing = ["product_catalog"]
    assert sink.missing_partition("product_catalog", binding) == [
        Structure("index", "pic_key", parent="product_catalog")]
    client.dbs["shop"]["product_catalog"].indexes["pic_key"] = {}
    assert sink.missing_partition("product_catalog", binding) == []


def test_mongo_snapshot_keeps_old_documents_with_their_id():
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["product_catalog"]
    coll.find_result = [{"_id": _OID, "product_id": "2", "x": 1}]
    img = sink.snapshot("product_catalog", binding, _stock_sample())
    assert img.absent == [("1",)] and img.present[0]["_id"] == _OID
    assert coll.find_calls[0] == {"product_id": {"$in": ["1", "2"]}}
    assert img.key_fields == ("product_id",) and img.target == "product_catalog"


def test_mongo_snapshot_with_a_composite_key_uses_or():
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["t"]
    cfg = {"columns": {"a": {"is_key": True}, "b": {"is_key": True}}}
    from types import SimpleNamespace
    b = SimpleNamespace(cfg=cfg)
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    sink.snapshot("t", b, df)
    assert coll.find_calls[0] == {"$or": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]}


def test_mongo_undo_deletes_new_documents_and_replaces_old_ones():
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["product_catalog"]
    img = BeforeImage("rows", "product_catalog", ("product_id",), [("1",)],
                      [{"_id": _OID, "product_id": "2"}])
    assert sink.undo_image(img) == 2
    assert coll.delete_many_calls == [{"product_id": {"$in": ["1"]}}]
    (ops, ordered), = coll.bulk_write_calls
    assert ordered is True and ops[0]._upsert
    assert ops[0]._filter == {"product_id": "2"} and ops[0]._doc["_id"] == _OID


def test_mongo_undo_restores_a_key_listed_in_both_absent_and_present():
    client, sink, binding = _mongo_fixture()
    events = []
    coll = client.dbs["shop"]["product_catalog"]
    coll.delete_many = lambda f: events.append("delete")
    coll.bulk_write = lambda ops, ordered=True: events.append("replace")
    img = BeforeImage("rows", "product_catalog", ("product_id",), [("2",)],
                      [{"_id": _OID, "product_id": "2"}])
    sink.undo_image(img)
    assert events == ["delete", "replace"]


def test_mongo_drop_structures():
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["c"]
    sink.drop_structure(Structure("index", "pic_key", parent="c"))
    sink.drop_structure(Structure("collection", "c", True))
    assert coll.dropped_indexes == ["pic_key"] and client.dbs["shop"].dropped == ["c"]


def test_mongo_drop_index_ignores_only_index_not_found():
    from pymongo.errors import OperationFailure
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["c"]
    coll.drop_index_error = OperationFailure("index not found", code=27)
    sink.drop_structure(Structure("index", "pic_key", parent="c"))
    coll.drop_index_error = OperationFailure("ns not found", code=26)
    sink.drop_structure(Structure("index", "pic_key", parent="c"))
    coll.drop_index_error = OperationFailure("denied", code=13)
    with pytest.raises(OperationFailure):
        sink.drop_structure(Structure("index", "pic_key", parent="c"))


def test_mongo_undo_with_a_composite_key_deletes_with_or():
    client, sink, binding = _mongo_fixture()
    coll = client.dbs["shop"]["t"]
    img = BeforeImage("rows", "t", ("a", "b"), [(1, "x"), (2, "y")], [])
    assert sink.undo_image(img) == 2
    assert coll.delete_many_calls == [{"$or": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]}]


# -- composite edge keys ---------------------------------------------------------------

MORA_EM = {"from": "Pessoa", "to": "Endereco", "type": "MORA_EM"}
PESSOA_CFG = {"source": "pessoas", "columns": {"cpf": {"is_key": True}, "nome": {}}}


def _pessoas_chunk(rows):
    return pd.DataFrame({"cpf": [r[0] for r in rows], "nome": ["x"] * len(rows),
                         "rua": [r[1] for r in rows], "n": [r[2] for r in rows],
                         "cidade": [r[3] for r in rows], SOURCE_COLUMN: ["pessoas"] * len(rows)})


def _mora_em_bindings():
    chunk = _pessoas_chunk([("111", "X", 10, "F")])
    return (_bind_sample("Pessoa", PESSOA_CFG, chunk, "pessoas"),
            _bind_sample("Endereco", ENDERECO_CFG, chunk, "pessoas"))


def test_relationship_columns_composite_to():
    pb, eb = _mora_em_bindings()
    cols = relationship_columns(MORA_EM, pb, eb, ["cpf", "nome", "rua", "n", "cidade"])
    assert (cols.from_srcs, cols.to_srcs, cols.from_keys, cols.to_keys) == (
        ["cpf"], ["rua", "n", "cidade"], ["cpf"], ["rua", "n", "cidade"])


def test_neo4j_write_composite_edges():
    pb, eb = _mora_em_bindings()
    session = _ScriptNeoSession()
    chunk = _pessoas_chunk([("111", "X", 10, "F"), ("222", "X", 10, "F"), ("333", "Y", 2, "")])
    assert _neo_sink(session).write_relationships("MORA_EM", MORA_EM, pb, eb, chunk) == 2
    assert ("MATCH (a:Pessoa {cpf: row.a.cpf}), "
            "(b:Endereco {rua: row.b.rua, n: row.b.n, cidade: row.b.cidade})") in session.queries[-1]
    assert [r["b"] for r in session.params[-1]["batch"]] == [{"rua": "X", "n": 10, "cidade": "F"}] * 2


def test_neo4j_snapshot_and_undo_composite_edges():
    pb, eb = _mora_em_bindings()
    session = _ScriptNeoSession(lambda q, p: [{"i": 0, "props": None}])
    img = _neo_sink(session).snapshot_relationships(
        "MORA_EM", MORA_EM, pb, eb, _pessoas_chunk([("222", "X", 10, "F")]))
    assert img.key_fields == ("a", "b")
    assert img.absent == [(("222",), ("X", 10, "F"))]
    assert img.extra["to_keys"] == ["rua", "n", "cidade"]
    fresh = _ScriptNeoSession()
    assert _neo_sink(fresh).undo_image(img) == 1
    assert fresh.queries[0].rstrip().endswith("DELETE r")
    assert fresh.params[0]["rows"] == [
        {"a": {"cpf": "222"}, "b": {"rua": "X", "n": 10, "cidade": "F"}, "mk": {}}]


def test_neo4j_undo_edges_old_format_image():
    extra = {"from_label": "User", "from_key": "user_id", "to_label": "Product",
             "to_key": "product_id", "merge_keys": ["order_number"]}
    img = BeforeImage("edges", "PURCHASED", ("a_id", "b_id", "order_number"), [("u2", "p2", "o2")],
                      [{"a_id": "u1", "b_id": "p1", "mk": {"order_number": "o1"}, "props": {"q": 1}}],
                      extra)
    session = _ScriptNeoSession()
    assert _neo_sink(session).undo_image(img) == 2
    assert session.params[0]["rows"] == [
        {"a": {"user_id": "u2"}, "b": {"product_id": "p2"}, "mk": {"order_number": "o2"}}]
    assert ("MERGE (a)-[r:PURCHASED {order_number: row.mk.order_number}]->(b) SET r = row.props"
            in session.queries[1])
    assert session.params[1]["rows"] == [{"a": {"user_id": "u1"}, "b": {"product_id": "p1"},
                                          "mk": {"order_number": "o1"}, "props": {"q": 1}}]


# -- Cassandra: grouped columns as frozen UDTs ----------------------------------

from polyglotimportcsv.importers.cassandra_importer import (  # noqa: E402
    GroupRef,
    _cassandra_column_plan,
    _cassandra_table_ddl,
    _cassandra_type_ddl,
    _row_values,
    cassandra_leaf_types,
    cassandra_udts,
)
from polyglotimportcsv.row_view import iter_rows  # noqa: E402

PESSOA_UDT_CFG = {
    "source": "pessoas", "cassandra_partition": ["cpf"],
    "columns": {"cpf": {}, "nome": {}, "endereco": {"rua": {}, "n": {}, "cidade": {}}},
}


def _pessoas_sample():
    return pd.DataFrame({
        "cpf": ["111", "222", "333"],
        "nome": ["Ana", "Bia", "Caio"],
        "rua": ["X", "Y", ""],
        "n": ["10", "", ""],
        "cidade": ["F", "J", ""],
        "lat": ["1.5", "2.5", ""],
        "lon": ["3.5", "4.5", ""],
        SOURCE_COLUMN: ["pessoas"] * 3,
    })


def _pessoa_plan(cfg):
    cfg = dict(cfg, source="pessoas")
    binding = _bind_sample("pessoa", cfg, _pessoas_sample(), "pessoas")
    plan = _cassandra_column_plan(binding.cfg, binding.kinds, list(binding.cfg["columns"]),
                                  entity="pessoa")
    return binding, plan


def test_cassandra_plan_and_type_ddl_for_a_group():
    binding, (pmap, ordered_src, ordered_db, cql_by_src, pk) = _pessoa_plan(PESSOA_UDT_CFG)
    assert binding.entity == "pessoa"
    assert _cassandra_table_ddl("pessoa", ordered_src, pmap, cql_by_src, pk) == (
        'CREATE TABLE IF NOT EXISTS "pessoa" ("cpf" bigint, "nome" text, '
        '"endereco" frozen<"pessoa_endereco">, PRIMARY KEY ("cpf"));')
    assert ordered_db == ["cpf", "nome", "endereco"]
    assert [_cassandra_type_ddl(g) for g in cassandra_udts(ordered_src)] == [
        'CREATE TYPE IF NOT EXISTS "pessoa_endereco" ("rua" text, "n" bigint, "cidade" text);']


def test_cassandra_nested_groups_inner_first():
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "endereco": {"rua": {}, "geo": {"lat": {}, "lon": {}}}}}
    _, (_, ordered_src, _, _, _) = _pessoa_plan(cfg)
    udts = cassandra_udts(ordered_src)
    assert [g.udt for g in udts] == ["pessoa_endereco_geo", "pessoa_endereco"]
    assert udts[1].fields == ("rua", "geo")
    assert udts[1].cql == ("text", 'frozen<"pessoa_endereco_geo">')
    assert udts[0].cql == ("double", "double")


def test_cassandra_group_field_db_type_and_schema_column():
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "endereco": {"rua": {"schema_column": "logradouro"},
                                               "n": {"db_type": "INT"}}}}
    _, (_, ordered_src, _, _, _) = _pessoa_plan(cfg)
    (group,) = cassandra_udts(ordered_src)
    assert isinstance(group, GroupRef)
    assert (group.fields, group.cql, group.members) == (("logradouro", "n"), ("text", "bigint"),
                                                         ("rua", "n"))


def test_cassandra_row_values_tuples():
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "nome": {}, "endereco": {"rua": {}, "n": {}, "cidade": {}},
                       "doc": {"cpf": {}}}}
    binding, (_, ordered_src, _, cql_by_src, _) = _pessoa_plan(cfg)
    df = pd.DataFrame({"cpf": [111, 222, 333], "nome": ["Ana", "Bia", "Caio"],
                       "rua": ["X", "Y", None], "n": [10, None, None],
                       "cidade": ["F", "J", None]})
    values = [_row_values(row, ordered_src, cql_by_src) for row in iter_rows(df)]
    assert values[0] == [111, "Ana", ("X", 10, "F"), (111,)]
    assert values[1][2] == ("Y", None, "J")
    assert values[2][2] is None
    assert cassandra_leaf_types(ordered_src, cql_by_src) == {
        "cpf": "bigint", "nome": "text", "rua": "text", "n": "bigint", "cidade": "text"}


def test_cassandra_flat_entity_plan_unchanged():
    binding = _bind_sample("user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock")
    pmap, ordered_src, _, cql_by_src, pk = _cassandra_column_plan(
        binding.cfg, binding.kinds, list(binding.cfg["columns"]), entity="user_activity_log")
    assert all(isinstance(s, str) for s in ordered_src)
    assert cassandra_udts(ordered_src) == []
    assert _cassandra_table_ddl("user_activity_log", ordered_src, pmap, cql_by_src, pk) == (
        'CREATE TABLE IF NOT EXISTS "user_activity_log" ("user_id" text, "event_time" timestamp, '
        '"event_type" text, "product_id" bigint, "order_number" text, "selected_product_id" text, '
        '"shopping_cart_id" text, PRIMARY KEY ("user_id", "event_time"));')


from collections import namedtuple  # noqa: E402

_TypeRow = namedtuple("_TypeRow", "type_name field_names field_types")


def _pessoa_binding(cfg=PESSOA_UDT_CFG):
    return _bind_sample("pessoa", dict(cfg, source="pessoas"), _pessoas_sample(), "pessoas")


def test_cassandra_ensure_partition_creates_types_before_the_table():
    sink, session = _cass_sink()
    binding = _pessoa_binding()
    sink.ensure_partition("pessoa", binding)
    ddl = [s for s in session.executes if s.startswith("CREATE")]
    assert ddl[0] == ('CREATE TYPE IF NOT EXISTS "pessoa_endereco" '
                      '("rua" text, "n" bigint, "cidade" text);')
    assert ddl[1].startswith('CREATE TABLE IF NOT EXISTS "pessoa" (')
    # another table of the same entity (an `each` partition) shares the type
    sink.ensure_partition("pessoa_2023", binding)
    assert sum(s.startswith("CREATE TYPE") for s in session.executes) == 1


def test_cassandra_existing_type_with_other_fields_stops():
    session = _RowsCassSession({"system_schema.types": [_TypeRow("pessoa_endereco", ["rua"], ["text"])]})
    sink, _ = _cass_sink(session)
    with pytest.raises(ImportExecutionError, match=(
            r"Cassandra type 'pessoa_endereco' already exists in keyspace 'ecommerce' with "
            r"fields \(rua text\), not \(rua text, n bigint, cidade text\); "
            r"drop it or rename the entity\.")):
        sink.ensure_partition("pessoa", _pessoa_binding())
    assert not any(s.startswith("CREATE TABLE") for s in session.executes)


def test_cassandra_existing_identical_type_passes():
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "endereco": {"rua": {}, "geo": {"lat": {}, "lon": {}}}}}
    session = _RowsCassSession({"system_schema.types": [
        _TypeRow("pessoa_endereco_geo", ["lat", "lon"], ["double", "double"]),
        _TypeRow("pessoa_endereco", ["rua", "geo"], ["text", "frozen<pessoa_endereco_geo>"]),
    ]})
    sink, _ = _cass_sink(session)
    sink.ensure_partition("pessoa", _pessoa_binding(cfg))  # must not raise
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS "pessoa"') for s in session.executes)


def test_cassandra_missing_partition_lists_types_before_table():
    sink, _ = _cass_sink()
    assert sink.missing_partition("pessoa", _pessoa_binding()) == [
        Structure("type", "pessoa_endereco"), Structure("table", "pessoa", implies_empty=True)]
    session = _RowsCassSession({"system_schema.types": [
        _TypeRow("pessoa_endereco", ["rua", "n", "cidade"], ["text", "bigint", "text"])]})
    sink, _ = _cass_sink(session)
    assert sink.missing_partition("pessoa", _pessoa_binding()) == [
        Structure("table", "pessoa", implies_empty=True)]


def test_cassandra_drop_type():
    sink, session = _cass_sink()
    sink.drop_structure(Structure("type", "pessoa_endereco"))
    assert session.executes[-1] == 'DROP TYPE IF EXISTS "ecommerce"."pessoa_endereco";'


def test_cassandra_drop_type_of_a_vanished_keyspace_is_a_noop():
    class _Failing(_RowsCassSession):
        def execute(self, stmt, params=None):
            if stmt.startswith("DROP TYPE"):
                raise RuntimeError("Keyspace ecommerce doesn't exist")
            return super().execute(stmt, params)
    sink, _ = _cass_sink(_Failing())
    sink.drop_structure(Structure("type", "pessoa_endereco"))  # must not raise


def test_cassandra_snapshot_turns_udt_values_into_plain_tuples(monkeypatch):
    import pickle
    import polyglotimportcsv.importers.cassandra_importer as ci

    sink, _ = _cass_sink()
    binding = _pessoa_binding()
    sink.ensure_partition("pessoa", binding)
    Endereco = namedtuple("ecommerce_pessoa_endereco", "rua n cidade")
    Row = namedtuple("Row", "cpf nome endereco")

    def fake_concurrent(sess, prepared, params, concurrency=64, **kw):
        params = list(params)
        return [(True, [Row(p[0], "Ana", Endereco("X", 10, "F"))]) for p in params]

    monkeypatch.setattr(ci, "execute_concurrent_with_args", fake_concurrent)
    df = pd.DataFrame({"cpf": [111], "nome": ["Ana"], "rua": ["X"], "n": [10], "cidade": ["F"]})
    img = sink.snapshot("pessoa", binding, df)
    assert img.present[0]["endereco"] == ("X", 10, "F")
    assert type(img.present[0]["endereco"]) is tuple
    del Endereco  # the driver's class is not importable by name either
    pickle.loads(pickle.dumps(img))


def test_cassandra_group_values_through_the_real_cast():
    # Sources are read with keep_default_na=False: an empty text cell is "" after casting.
    from polyglotimportcsv.casting import cast_frame
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "nome": {}, "endereco": {"rua": {}, "n": {}, "cidade": {}}}}
    kinds = {"cpf": "integer", "nome": "string", "rua": "string", "n": "integer", "cidade": "string"}
    raw = pd.DataFrame({"cpf": ["1", "2"], "nome": ["A", "B"],
                        "rua": ["", "X"], "n": ["", ""], "cidade": ["", "F"]})
    plan = _cassandra_column_plan(cfg, kinds, list(cfg["columns"]), entity="pessoa")
    values = [_row_values(row, plan[1], plan[3]) for row in iter_rows(cast_frame(raw, kinds))]
    assert values[0][2] is None  # every field empty: a null column
    assert values[1][2] == ("X", None, "F")


# --- configurable Cassandra replication (robustness, project 5) ---

_KsRow = namedtuple("_KsRow", "keyspace_name replication")


def _cass_sink_with_replication(session, replication):
    return CassandraSink(
        {"connection": {"keyspace": "ecommerce"}, "replication": replication},
        session_factory=lambda c: (_FakeCassCluster(), session),
    )


def test_cassandra_create_schema_uses_the_configured_replication():
    session = _FakeCassSession()
    sink = _cass_sink_with_replication(session, {"class": "SimpleStrategy", "replication_factor": 3})
    sink.create_schema()
    ddl = [s for s in session.executes if s.startswith("CREATE KEYSPACE")]
    assert len(ddl) == 1 and "'replication_factor': 3" in ddl[0]


def test_cassandra_existing_keyspace_with_other_replication_warns(caplog):
    session = _RowsCassSession({"system_schema.keyspaces": [_KsRow(
        "ecommerce", {"class": "org.apache.cassandra.locator.SimpleStrategy", "replication_factor": "1"})]})
    sink = _cass_sink_with_replication(session, {"class": "SimpleStrategy", "replication_factor": 3})
    with caplog.at_level(logging.WARNING):
        sink.create_schema()
    assert "'ecommerce'" in caplog.text
    assert "'replication_factor': '1'" in caplog.text and "'replication_factor': 3" in caplog.text
    assert "nothing was changed" in caplog.text


def test_cassandra_existing_keyspace_with_the_same_replication_does_not_warn(caplog):
    session = _RowsCassSession({"system_schema.keyspaces": [_KsRow(
        "ecommerce", {"class": "org.apache.cassandra.locator.SimpleStrategy", "replication_factor": "3"})]})
    sink = _cass_sink_with_replication(session, {"class": "SimpleStrategy", "replication_factor": 3})
    with caplog.at_level(logging.WARNING):
        sink.create_schema()
    assert "nothing was changed" not in caplog.text


def test_cassandra_without_replication_block_never_reads_it():
    sink, session = _cass_sink(_cass_session_with_keyspace())
    sink.create_schema()
    assert not any("SELECT replication" in s for s in session.executes)



# --- target schema check: the sinks read the catalog (robustness, project 5) ---

from polyglotimportcsv.target_schema import ColumnShape, TableDifferences, TableShape  # noqa: E402


def _products_binding():
    return _bind_sample("products", PRODUCTS_CFG, _stock_sample(), "stock")


def test_postgres_schema_differences_lists_every_mismatch():
    conn = _FakeConn()
    conn.cur.table_shapes["products"] = TableShape(
        columns={n: ColumnShape(t) for n, t in [
            ("product_id", "bigint"), ("product_name", "text"), ("product_variant", "text"),
            ("product_brand", "text"), ("category_id", "text")]},
        primary_key=["product_name"])
    sink = _pg_sink(conn)
    assert sink.schema_differences("products", _products_binding()) == TableDifferences(
        "postgres", '"public"."products"', [
            "primary key is (product_name), the import uses (product_id)",
            "column price missing",
            "column category_id is text, the import writes bigint",
        ])


def test_postgres_schema_differences_matching_table_is_none():
    conn = _FakeConn()
    conn.cur.table_shapes["products"] = TableShape(
        columns={n: ColumnShape(t) for n, t in [
            ("product_id", "bigint"), ("product_name", "text"), ("product_variant", "text"),
            ("product_brand", "text"), ("category_id", "bigint"), ("price", "numeric(14,2)")]},
        primary_key=["product_id"])
    assert _pg_sink(conn).schema_differences("products", _products_binding()) is None


def test_postgres_schema_differences_absent_table_is_none():
    assert _pg_sink(_FakeConn()).schema_differences("products", _products_binding()) is None


def test_postgres_schema_differences_runs_no_ddl():
    conn = _FakeConn()
    conn.cur.table_shapes["products"] = TableShape(
        columns={"product_id": ColumnShape("text")}, primary_key=[])
    _pg_sink(conn).schema_differences("products", _products_binding())
    assert conn.cur.executed == []


_ColRow = namedtuple("_ColRow", "column_name kind position type")


def _activity_binding():
    return _bind_sample("user_activity_log", CASSANDRA_CFG, _activity_sample(), "stock")


def test_cassandra_schema_differences_lists_key_and_type_mismatch():
    session = _RowsCassSession({"system_schema.columns": [
        _ColRow("product_id", "partition_key", 0, "bigint"),
        _ColRow("event_time", "clustering", 0, "timestamp"),
        _ColRow("user_id", "regular", -1, "int"),
        _ColRow("event_type", "regular", -1, "text"),
        _ColRow("order_number", "regular", -1, "text"),
        _ColRow("selected_product_id", "regular", -1, "varchar"),
        _ColRow("shopping_cart_id", "regular", -1, "ascii"),
    ]})
    sink, _ = _cass_sink(session)
    assert sink.schema_differences("user_activity_log", _activity_binding()) == TableDifferences(
        "cassandra", "ecommerce.user_activity_log", [
            "partition key is (product_id), the import uses (user_id)",
            "column user_id is int, the import writes text",
        ])


def test_cassandra_schema_differences_orders_key_columns_by_position():
    session = _RowsCassSession({"system_schema.columns": [
        _ColRow("event_time", "clustering", 0, "timestamp"),
        _ColRow("user_id", "partition_key", 0, "text"),
        _ColRow("event_type", "regular", -1, "text"),
        _ColRow("product_id", "regular", -1, "bigint"),
        _ColRow("order_number", "regular", -1, "text"),
        _ColRow("selected_product_id", "regular", -1, "text"),
        _ColRow("shopping_cart_id", "regular", -1, "text"),
    ]})
    sink, _ = _cass_sink(session)
    assert sink.schema_differences("user_activity_log", _activity_binding()) is None


def test_cassandra_schema_differences_reports_a_udt_with_other_fields_without_a_table():
    session = _RowsCassSession({"system_schema.types": [
        _TypeRow("pessoa_endereco", ["rua"], ["text"])]})
    sink, _ = _cass_sink(session)
    assert sink.schema_differences("pessoa", _pessoa_binding()) == TableDifferences(
        "cassandra", "ecommerce.pessoa", [
            "type pessoa_endereco has fields (rua text), "
            "the import uses (rua text, n bigint, cidade text)"])


def test_cassandra_schema_differences_sets_no_keyspace():
    session = _RowsCassSession({"system_schema.columns": [
        _ColRow("cpf", "partition_key", 0, "text")]})
    sink, _ = _cass_sink(session)
    sink.schema_differences("pessoa", _pessoa_binding())
    assert session.keyspace is None
    assert not any(str(s).startswith("CREATE") for s in session.executes)



_TYPES_CFG = {"columns": {"id": {"is_key": True, "db_type": "BIGINT"},
                          "hora": {"db_type": "TIME"}, "valor": {"db_type": "DEC(10,2)"},
                          "quando": {"db_type": "TIMESTAMPTZ"}, "n": {"db_type": "SERIAL"}}}


def _types_binding():
    sample = pd.DataFrame({"id": ["1"], "hora": ["12:30:00"], "valor": ["1.5"],
                           "quando": ["2023-01-01"], "n": ["1"], SOURCE_COLUMN: ["t"]})
    return _bind_sample("tipos", dict(_TYPES_CFG, source="t"), sample, "t")


def test_postgres_schema_differences_compares_the_canonical_written_type():
    conn = _FakeConn()
    conn.cur.table_shapes["tipos"] = TableShape(columns={
        "id": ColumnShape("bigint"), "hora": ColumnShape("time without time zone"),
        "valor": ColumnShape("numeric(10,2)"), "quando": ColumnShape("text"),
        "n": ColumnShape("integer", True, True)}, primary_key=["id"])
    assert _pg_sink(conn).schema_differences("tipos", _types_binding()) == TableDifferences(
        "postgres", '"public"."tipos"',
        ["column quando is text, the import writes timestamp with time zone"])


def test_postgres_schema_differences_looks_each_type_up_once():
    conn = _FakeConn()
    conn.cur.table_shapes["tipos"] = TableShape(columns={"id": ColumnShape("bigint")},
                                                primary_key=["id"])
    sink = _pg_sink(conn)
    sink.schema_differences("tipos", _types_binding())
    sink.schema_differences("tipos_2", _types_binding())  # absent: no lookups at all
    conn.cur.table_shapes["tipos_3"] = conn.cur.table_shapes["tipos"]
    sink.schema_differences("tipos_3", _types_binding())
    assert conn.cur.regtype_queries == 5




# ---------------------------------------------------------------------------
# Review of the sinks: abort, factories, Cassandra columns and types, Neo4j edges
# ---------------------------------------------------------------------------


def _all_sinks():
    """``(sink, released)`` of each sink built on its fake client: ``released()`` tells
    whether the client was let go."""
    conn = _FakeConn()
    client = _FakeClient()
    cluster, session = _FakeCassCluster(), _FakeCassSession()
    redis = _FakeRedisClient()
    driver = _FakeNeoDriver({"run": [], "tx_run": []})
    return [
        (PostgresSink({"schema": "public"}, connection_factory=lambda c: conn),
         lambda: conn.closed),
        (MongoSink({"connection": {"database": "shop"}}, client_factory=lambda c: client),
         lambda: client.closed),
        (CassandraSink({"connection": {"keyspace": "ecom"}},
                       session_factory=lambda c: (cluster, session)),
         lambda: cluster.shutdown_called),
        (RedisSink({"connection": {}}, client_factory=lambda c: redis), lambda: redis.closed),
        (Neo4jSink({"connection": {}}, driver_factory=lambda c: driver), lambda: driver.closed),
    ]


def test_every_sink_releases_its_client_when_aborted():
    for sink, released in _all_sinks():
        sink.abort()
        assert released(), type(sink).__name__


def test_the_default_factories_build_a_sink_for_every_dbms():
    from polyglotimportcsv.sinks import default_sink_factories
    from polyglotimportcsv.validation import DBMS_NAMES

    factories = default_sink_factories()
    assert set(factories) == set(DBMS_NAMES)
    assert factories["postgres"] is PostgresSink and factories["neo4j"] is Neo4jSink


def test_cassandra_resolves_a_csv_column_position_against_the_source_header(monkeypatch):
    """Position 2 is the second column of the file, not of the entity's columns."""
    import polyglotimportcsv.importers.cassandra_importer as ci

    sent = []
    monkeypatch.setattr(ci, "execute_concurrent_with_args",
                        lambda s, p, params, **kw: sent.extend(params) or [])
    session = _FakeCassSession()
    sink = CassandraSink({"connection": {"keyspace": "ecom"}},
                         session_factory=lambda c: (_FakeCassCluster(), session))
    sample = pd.DataFrame({"id": ["k1", "k2"], "x": ["x1", "x2"], "real_name": ["a", "b"],
                           SOURCE_COLUMN: ["s", "s"]})
    cfg = {"source": "s", "cassandra_partition": ["id"],
           "columns": {"name": {"csv_column": 2}, "id": {}}}
    binding = _bind_sample("t", cfg, sample, "s")

    sink.ensure_partition("t", binding)
    sink.write_batch("t", binding, sample)

    assert '"name" text' in session.executes[0]
    assert sorted(sent) == [["k1", "x1"], ["k2", "x2"]]  # partition first, then name <- x


@pytest.mark.parametrize("db_type, cql", [
    ("NUMERIC(14,2)", "double"),
    ("double precision", "double"),
    ("SMALLINT", "bigint"),
    ("DATE", "timestamp"),
    ("TIMESTAMP WITH TIME ZONE", "timestamp"),
    ("BOOLEAN", "boolean"),
    ("VARCHAR(10)", "text"),
    ("JSONB", "text"),
    ("TINYINT", "bigint"),
    ("VARINT", "varint"),                     # bigint would overflow past 2**63
    ("ASCII", "text"),
])
def test_cassandra_reads_a_declared_type_like_the_cast(db_type, cql):
    """A column cast to a number must not be stored as text because its type has
    parameters or a second word."""
    from polyglotimportcsv.importers.cassandra_importer import _cassandra_type_for

    assert _cassandra_type_for({"db_type": db_type}, "string") == cql


def test_cassandra_quotes_the_key_columns_as_it_quotes_their_definitions():
    """Unquoted, CQL lowers a name: a mixed-case key column would name no column."""
    from polyglotimportcsv.importers.cassandra_importer import _primary_key_clause

    assert _primary_key_clause(["UserId"], ["ts"]) == 'PRIMARY KEY ("UserId", "ts")'
    assert _primary_key_clause(["a", "b"], []) == 'PRIMARY KEY (("a", "b"))'


def test_cassandra_give_up_message_shows_the_error_of_a_failed_row(monkeypatch):
    import polyglotimportcsv.importers.cassandra_importer as ci

    monkeypatch.setattr(ci, "execute_concurrent_with_args", lambda s, p, params, **kw: [
        (True, "a result") if row == ["ok"] else (False, ValueError("bad value"))
        for row in params
    ])
    with pytest.raises(ImportExecutionError, match=r"\['bad'\] -> bad value"):
        ci._write_batched(object(), object(), [["ok"], ["bad"]], lambda n: None,
                          sleep=lambda s: None)


def test_neo4j_writes_a_relationship_batch_as_one_unwind():
    """The engine cuts the edges in write batches; the sink must not cut them again."""
    rec = {"run": [], "tx_run": []}
    sink = Neo4jSink({"connection": {}}, driver_factory=lambda c: _FakeNeoDriver(rec))
    n = 1500
    chunk = pd.DataFrame({
        "user_id": [f"u{i}" for i in range(n)], "product_id": [f"p{i}" for i in range(n)],
        "order_number": [f"o{i}" for i in range(n)], "quantity": ["1"] * n,
        "price": ["10"] * n, "rating": ["5"] * n, SOURCE_COLUMN: ["purchase"] * n,
    })
    from_b = _bind_sample("User", NEO4J_USER_CFG, chunk, "purchase")
    to_b = _bind_sample("Product", NEO4J_PRODUCT_CFG, chunk, "stock")

    assert sink.write_relationships("PURCHASED", PURCHASED_RSPEC, from_b, to_b, chunk) == n
    assert len([q for q, _ in rec["tx_run"] if "MERGE (a)" in q]) == 1
