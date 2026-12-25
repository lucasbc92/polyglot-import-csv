"""The orders-with-items example (data/pedidos-itens) against the real MongoDB.

Needs the DBMS up (``docker compose up -d``) and ``PIC_LIVE_DBMS=1``; skipped
otherwise. Uses the test-only ``pic_live`` database of ``tests/test_rollback_live.py``
(``DBMS_CONFIG``), emptied before and after each test.
"""

from __future__ import annotations

import csv
import json
import os
import random
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_state import _mongo, clean_all, dump_all
from polyglotimportcsv.benchmark_faults import failing_sink_factories
from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.runner import run_import
from polyglotimportcsv.sinks import default_sink_factories
from test_rollback_live import DBMS_CONFIG

pytestmark = [
    pytest.mark.dbms,
    pytest.mark.skipif(
        os.environ.get("PIC_LIVE_DBMS") != "1",
        reason="needs the DBMS up (docker compose up -d) and PIC_LIVE_DBMS=1",
    ),
]

PEDIDOS = Path(__file__).resolve().parents[1] / "data" / "pedidos-itens"
HEADER = ["order_number", "user_id", "order_date", "product_id", "quantity", "price"]


@pytest.fixture
def _dbms_always_up():
    """Overrides the conftest stub: these tests use the real DBMS check."""
    yield


@pytest.fixture
def pedidos(tmp_path, _dbms_always_up):
    for name in ("import_config.json", "itens_pedido.csv"):
        shutil.copy(PEDIDOS / name, tmp_path)
    dbms_config = tmp_path / "dbms_config.json"
    dbms_config.write_text(json.dumps({"version": 1, "mongodb": DBMS_CONFIG["mongodb"]}),
                           encoding="utf-8")
    clean_all(DBMS_CONFIG)
    yield SimpleNamespace(config=tmp_path / "import_config.json", dbms_config=dbms_config,
                          dir=tmp_path)
    clean_all(DBMS_CONFIG)


def _find_all(collection):
    client, database = _mongo(DBMS_CONFIG)
    try:
        return [{k: v for k, v in d.items() if k != "_id"}
                for d in client[database][collection].find()]
    finally:
        client.close()


def _generated_rows(orders, items, seed):
    rows = [{"order_number": str(o), "user_id": f"u{o}", "order_date": "2024-02-01",
             "product_id": f"p{o}_{i}", "quantity": str(i + 1), "price": f"{i}.5"}
            for o in range(1, orders + 1) for i in range(items)]
    random.Random(seed).shuffle(rows)
    return rows


def _write_source(pedidos, rows) -> Path:
    with open(pedidos.dir / "itens_pedido.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=HEADER)
        writer.writeheader()
        writer.writerows(rows)
    return pedidos.config


def test_pedidos_import(pedidos):
    run_import(pedidos.config, dbms_config_path=pedidos.dbms_config)
    docs = {d["order_number"]: d for d in _find_all("pedidos")}
    assert [i["product_id"] for i in docs[1001]["itens"]] == ["p1", "p2", "p5"]
    assert docs[1001]["itens"][0] == {"product_id": "p1", "quantity": 2, "price": 10.5}
    assert [i["product_id"] for i in docs[1002]["itens"]] == ["p3", "p4"]
    assert docs[1003]["itens"] == [] and docs[1003]["user_id"] == "u3"
    assert len(docs) == 3


def test_pedidos_import_twice_equals_once(pedidos):
    run_import(pedidos.config, dbms_config_path=pedidos.dbms_config)
    once = dump_all(DBMS_CONFIG)
    run_import(pedidos.config, dbms_config_path=pedidos.dbms_config)
    assert dump_all(DBMS_CONFIG) == once


def test_generated_orders_span_batches(pedidos):
    # 300 orders x 5 items, shuffled with a fixed seed; batch_size=512 spreads orders over 3 batches.
    rows = _generated_rows(orders=300, items=5, seed=7)
    config = _write_source(pedidos, rows)
    run_import(config, dbms_config_path=pedidos.dbms_config, batch_size=512)
    docs = _find_all("pedidos")
    assert len(docs) == 300
    for d in docs:
        expected = [r["product_id"] for r in rows if int(r["order_number"]) == d["order_number"]]
        assert [i["product_id"] for i in d["itens"]] == expected      # complete, in CSV row order


def test_generated_orders_failed_import_is_rolled_back(pedidos):
    first = _generated_rows(orders=300, items=1, seed=1)               # documents with arrays exist
    run_import(_write_source(pedidos, first), dbms_config_path=pedidos.dbms_config)
    before = dump_all(DBMS_CONFIG)
    rows = _generated_rows(orders=300, items=5, seed=7)
    with pytest.raises(ImportExecutionError, match="Rolled back"):
        run_import(_write_source(pedidos, rows), dbms_config_path=pedidos.dbms_config,
                   batch_size=512,
                   sink_factories=failing_sink_factories(
                       default_sink_factories(), dbms="mongodb", point="write", after_batches=2))
    assert dump_all(DBMS_CONFIG) == before
