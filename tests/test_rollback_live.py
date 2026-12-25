"""Rollback against the real DBMS: a failed import leaves every DBMS as it was.

Needs the DBMS up (``docker compose up -d``) and ``PIC_LIVE_DBMS=1``; skipped
otherwise. Each test imports the ecommerce example into test-only targets: the
``pic_live`` schema in PostgreSQL, the ``pic_live`` database in MongoDB, the
``pic_live`` keyspace in Cassandra and db 15 in Redis, all emptied before and
after each test.

WARNING: Neo4j Community has a single database, so the Neo4j targets live in the
``neo4j`` database itself: before and after each test the fixture DELETES every
node and edge of ``live_state.LABELS`` / ``live_state.EDGES`` (``User``,
``Product``, ``PURCHASED`` and the PICSV sheet's ``Pessoa``, ``Endereco``,
``MORA_EM``) and every ``pic_*`` constraint there. Do not run these tests against a Neo4j holding data you need.

``config_v1`` is the example as is; ``config_v2`` reads the same sources with
``price``, ``quantity_available``, ``rating``, ``comment`` and ``order_status``
changed in every row and two new rows per source, with new keys.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_state import clean_all, dump_all
from polyglotimportcsv.benchmark_faults import failing_sink_factories
from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.runner import run_import, run_rollback
from polyglotimportcsv.sinks import default_sink_factories
from polyglotimportcsv.undo_journal import find_pending, journal_root

pytestmark = [
    pytest.mark.dbms,
    pytest.mark.skipif(
        os.environ.get("PIC_LIVE_DBMS") != "1",
        reason="needs the DBMS up (docker compose up -d) and PIC_LIVE_DBMS=1",
    ),
]

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "data" / "ecommerce"
SOURCES = ("ecommerce_stock.csv", "ecommerce_purchase.csv",
           "ecommerce_select_product.csv", "ecommerce_add_to_cart.csv")

DBMS_CONFIG = {
    "version": 1,
    "postgres": {
        "connection": {"host": "127.0.0.1", "port": 5432, "database": "ecommerce",
                       "user": "postgres", "password": "postgres"},
        "schema": "pic_live",
    },
    "mongodb": {"connection": {"uri": "mongodb://127.0.0.1:27017", "database": "pic_live"}},
    "cassandra": {"connection": {"hosts": ["127.0.0.1"], "port": 9042, "keyspace": "pic_live"}},
    "redis": {"connection": {"host": "127.0.0.1", "port": 6379, "db": 15}},
    "neo4j": {"connection": {"uri": "bolt://127.0.0.1:7687", "user": "neo4j",
                             "password": "password", "database": "neo4j"}},
}


@pytest.fixture
def _dbms_always_up():
    """Overrides the conftest stub: these tests use the real DBMS check."""
    yield


def _changed(row):
    """The v2 values of the columns every v2 row changes."""
    out = dict(row)
    if row.get("price"):
        out["price"] = str(Decimal(row["price"]) + 1)
    if row.get("quantity_available"):
        out["quantity_available"] = str(int(row["quantity_available"]) + 1)
    if row.get("rating"):
        out["rating"] = str(int(row["rating"]) % 5 + 1)
    if "comment" in row:
        out["comment"] = f"{row['comment']} (v2)" if row["comment"] else "v2"
    if row.get("order_status"):
        out["order_status"] = "Shipped"
    return out


def _new_rows(name, last):
    """Two rows with new keys, copied from the source's last row."""
    rows = []
    for i in (1, 2):
        row = dict(last)
        row["timestamp"] = f"2023-12-0{i} 10:00:00Z"
        user = f"00000000-0000-4000-8000-00000000000{i}"
        if name == "ecommerce_stock.csv":
            row["product_id"] = row["category_id"] = str(100 + i)
            row["product_name"], row["category_name"] = f"Product10{i}", f"Categoria10{i}"
        elif name == "ecommerce_purchase.csv":
            row.update(order_number=f"ORD10{i}", user_id=user, user_name=f"new{i}",
                       product_id=str(100 + i), state="PR")
        elif name == "ecommerce_select_product.csv":
            row.update(user_id=user, user_name=f"new{i}")
        else:  # add to cart
            row.update(user_id=user, shopping_cart_id=f"user:{user}:cart")
        rows.append(row)
    return rows


def _write_v2(src: Path, dst: Path) -> None:
    with open(src, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header, rows = reader.fieldnames, list(reader)
    rows = [_changed(r) for r in rows] + _new_rows(src.name, rows[-1])
    with open(dst, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def live(tmp_path, _dbms_always_up):
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    for folder in (v1, v2):
        folder.mkdir()
        shutil.copy(EXAMPLE / "import_config.json", folder)
    for name in SOURCES:
        shutil.copy(EXAMPLE / name, v1)
        _write_v2(EXAMPLE / name, v2 / name)
    dbms_config = tmp_path / "dbms_config.json"
    dbms_config.write_text(json.dumps(DBMS_CONFIG), encoding="utf-8")
    clean_all(DBMS_CONFIG)
    yield SimpleNamespace(
        config_v1=v1 / "import_config.json",
        config_v2=v2 / "import_config.json",
        dbms_config=dbms_config,
        cfg=DBMS_CONFIG,
        env=dict(os.environ),  # carries the test's journal folder to the driver
    )
    clean_all(DBMS_CONFIG)


@pytest.mark.parametrize("scenario", ["initial", "repeated"])
@pytest.mark.parametrize("dbms,point,after", [("postgres", "write", 1), ("neo4j", "close", 0)])
def test_a_failed_import_leaves_every_dbms_as_before(live, scenario, dbms, point, after):
    if scenario == "repeated":
        run_import(live.config_v1, dbms_config_path=live.dbms_config, rollback=False)
    before = dump_all(live.cfg)
    with pytest.raises(ImportExecutionError, match="Rolled back"):
        run_import(
            live.config_v2, dbms_config_path=live.dbms_config,
            sink_factories=failing_sink_factories(
                default_sink_factories(), dbms=dbms, point=point, after_batches=after),
        )
    assert dump_all(live.cfg) == before
    assert find_pending(journal_root()) == []


def test_a_killed_import_is_undone_by_rollback(live):
    run_import(live.config_v1, dbms_config_path=live.dbms_config, rollback=False)
    before = dump_all(live.cfg)
    driver = Path(__file__).with_name("live_kill_driver.py")
    proc = subprocess.run(
        [sys.executable, str(driver), str(live.config_v2), str(live.dbms_config)], env=live.env
    )
    assert proc.returncode == 3 and len(find_pending(journal_root())) == 1
    run_rollback(live.config_v2, dbms_config_path=live.dbms_config)
    assert dump_all(live.cfg) == before


def test_importing_twice_equals_importing_once(live):
    run_import(live.config_v2, dbms_config_path=live.dbms_config)
    once = dump_all(live.cfg)
    run_import(live.config_v2, dbms_config_path=live.dbms_config)
    assert dump_all(live.cfg) == once
