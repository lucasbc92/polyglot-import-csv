"""Robustness against the real DBMS: target schema check, ${VAR} password, replication.

Needs the DBMS up (``docker compose up -d``) and ``PIC_LIVE_DBMS=1``; skipped
otherwise. Imports the ecommerce example, restricted to PostgreSQL and Cassandra,
into the test-only targets of ``test_rollback_live`` (schema ``pic_live``, keyspace
``pic_live``), emptied with ``live_state.clean_all`` before and after each test
(see that module for what it deletes in Neo4j).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_state import _cassandra, _pg, clean_all, dump_all
from polyglotimportcsv.business_exception import TargetSchemaError
from polyglotimportcsv.runner import run_import
from test_rollback_live import DBMS_CONFIG, EXAMPLE, SOURCES

pytestmark = [
    pytest.mark.dbms,
    pytest.mark.skipif(
        os.environ.get("PIC_LIVE_DBMS") != "1",
        reason="needs the DBMS up (docker compose up -d) and PIC_LIVE_DBMS=1",
    ),
]


@pytest.fixture
def _dbms_always_up():
    """Overrides the conftest stub: these tests use the real DBMS check."""
    yield


@pytest.fixture
def live(tmp_path, _dbms_always_up):
    config = json.loads((EXAMPLE / "import_config.json").read_text(encoding="utf-8"))
    config = {k: v for k, v in config.items() if k in ("sources", "postgres", "cassandra")}
    (tmp_path / "import_config.json").write_text(json.dumps(config), encoding="utf-8")
    for name in SOURCES:
        shutil.copy(EXAMPLE / name, tmp_path)

    def write_dbms_config(cfg):
        path = tmp_path / "dbms_config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    clean_all(DBMS_CONFIG)
    yield SimpleNamespace(
        config=tmp_path / "import_config.json",
        dbms_config=write_dbms_config(DBMS_CONFIG),
        write_dbms_config=write_dbms_config,
        cfg=DBMS_CONFIG,
    )
    clean_all(DBMS_CONFIG)


def _pg_execute(cfg, *statements):
    cx = _pg(cfg)
    try:
        cur = cx.cursor()
        for stmt in statements:
            cur.execute(stmt)
    finally:
        cx.close()


def _cassandra_execute(cfg, *statements):
    cluster, session = _cassandra(cfg)
    try:
        for stmt in statements:
            session.execute(stmt, timeout=60)
    finally:
        cluster.shutdown()


def _keyspace_replication(cfg):
    cluster, session = _cassandra(cfg)
    try:
        (row,) = session.execute(
            "SELECT replication FROM system_schema.keyspaces WHERE keyspace_name = %s",
            (cfg["cassandra"]["connection"]["keyspace"],))
        return dict(row.replication)
    finally:
        cluster.shutdown()


def test_mismatched_tables_stop_the_import_with_every_difference(live, caplog):
    _pg_execute(
        live.cfg,
        'CREATE SCHEMA "pic_live"',
        'CREATE TABLE "pic_live"."products" (product_id BIGINT, product_name TEXT, '
        "product_variant TEXT, product_brand TEXT, category_id TEXT, PRIMARY KEY (product_name))",
    )
    _cassandra_execute(
        live.cfg,
        "CREATE KEYSPACE pic_live WITH replication = "
        "{'class': 'SimpleStrategy', 'replication_factor': 1}",
        "CREATE TABLE pic_live.user_activity_log (user_id text, event_time timestamp, "
        "event_type text, product_id bigint, order_number text, selected_product_id bigint, "
        "shopping_cart_id text, PRIMARY KEY ((product_id), event_time))",
    )
    before = dump_all(live.cfg)
    with caplog.at_level(logging.ERROR), pytest.raises(TargetSchemaError) as exc:
        run_import(live.config, dbms_config_path=live.dbms_config)
    assert str(exc.value) == (
        "Target schema check failed: 4 difference(s) in 2 table(s); nothing was written.")
    assert ('postgres "pic_live"."products": '
            "primary key is (product_name), the import uses (product_id); "
            "column price missing; "
            "column category_id is text, the import writes bigint") in caplog.text
    assert ("cassandra pic_live.user_activity_log: "
            "partition key is (product_id), the import uses (user_id)") in caplog.text
    assert dump_all(live.cfg) == before


def test_importing_twice_passes_the_check(live, capsys):
    run_import(live.config, dbms_config_path=live.dbms_config)
    capsys.readouterr()
    run_import(live.config, dbms_config_path=live.dbms_config)
    out = capsys.readouterr().out
    assert "→ Check target schema" in out and "Finished import" in out


def test_password_from_an_environment_variable_connects(live, monkeypatch):
    monkeypatch.setenv("PIC_LIVE_PG_PASSWORD", DBMS_CONFIG["postgres"]["connection"]["password"])
    cfg = copy.deepcopy(DBMS_CONFIG)
    cfg["postgres"]["connection"]["password"] = "${PIC_LIVE_PG_PASSWORD}"
    run_import(live.config, dbms_config_path=live.write_dbms_config(cfg))
    assert dump_all(live.cfg)["postgres"]["tables"]["products"]["rows"]


def test_configured_replication_creates_the_keyspace_with_it(live, caplog):
    cfg = copy.deepcopy(DBMS_CONFIG)
    cfg["cassandra"]["replication"] = {"class": "SimpleStrategy", "replication_factor": 2}
    run_import(live.config, dbms_config_path=live.write_dbms_config(cfg))
    assert _keyspace_replication(live.cfg)["replication_factor"] == "2"
    cfg["cassandra"]["replication"]["replication_factor"] = 3
    with caplog.at_level(logging.WARNING):
        run_import(live.config, dbms_config_path=live.write_dbms_config(cfg))
    assert "Cassandra keyspace 'pic_live' already exists with replication" in caplog.text
    assert "nothing was changed" in caplog.text
    assert _keyspace_replication(live.cfg)["replication_factor"] == "2"


def test_importing_twice_passes_for_types_postgres_spells_differently(live, tmp_path):
    """TIME, INT[] and DEC(10,2) are stored as time without time zone, integer[] and numeric."""
    folder = tmp_path / "types"
    folder.mkdir()
    (folder / "t.csv").write_text("id,hora,valor\n1,12:30:00,1.50\n2,08:00:00,2.25\n",
                                  encoding="utf-8")
    (folder / "import_config.json").write_text(json.dumps({
        "sources": {"t": "t.csv"},
        "postgres": {"entities": {"tipos": {"source": "t", "columns": {
            "id": {"is_key": True, "db_type": "BIGINT"},
            "hora": {"db_type": "TIME"},
            "valor": {"db_type": "DEC(10,2)"},
        }}}},
    }), encoding="utf-8")
    dbms_config = folder / "dbms_config.json"
    dbms_config.write_text(json.dumps({"version": 1, "postgres": DBMS_CONFIG["postgres"]}),
                           encoding="utf-8")
    run_import(folder / "import_config.json", dbms_config_path=dbms_config)
    run_import(folder / "import_config.json", dbms_config_path=dbms_config)
