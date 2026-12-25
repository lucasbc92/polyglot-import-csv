"""The PICSV sheet example (data/folha-picsv) against the real DBMS.

Needs the DBMS up (``docker compose up -d``) and ``PIC_LIVE_DBMS=1``; skipped
otherwise. Uses the same test-only targets as ``tests/test_rollback_live.py``
(``DBMS_CONFIG``), emptied before and after each test.

WARNING: Neo4j Community has a single database, so the fixture DELETES every
node and edge of ``live_state.LABELS`` / ``live_state.EDGES`` (``Pessoa``,
``Endereco`` and ``MORA_EM`` among them) and every ``pic_*`` constraint in the
``neo4j`` database. Do not run these tests against a Neo4j holding data you need.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_state import _cassandra, _mongo, _neo4j, _redis, clean_all, dump_all
from polyglotimportcsv.benchmark_faults import failing_sink_factories
from polyglotimportcsv.business_exception import ImportExecutionError, TargetSchemaError
from polyglotimportcsv.runner import run_import
from polyglotimportcsv.sinks import default_sink_factories
from polyglotimportcsv.sinks.neo4j_sink import Neo4jSink
from polyglotimportcsv.undo_journal import BeforeImage
from test_rollback_live import DBMS_CONFIG

pytestmark = [
    pytest.mark.dbms,
    pytest.mark.skipif(
        os.environ.get("PIC_LIVE_DBMS") != "1",
        reason="needs the DBMS up (docker compose up -d) and PIC_LIVE_DBMS=1",
    ),
]

FOLHA = Path(__file__).resolve().parents[1] / "data" / "folha-picsv"
#: The DBMS of the example's import configuration: the DBMS config names only these.
FOLHA_DBMS = ("redis", "mongodb", "cassandra", "neo4j")


@pytest.fixture
def _dbms_always_up():
    """Overrides the conftest stub: these tests use the real DBMS check."""
    yield


@pytest.fixture
def folha(tmp_path, _dbms_always_up):
    for name in ("import_config.json", "pessoas.csv"):
        shutil.copy(FOLHA / name, tmp_path)
    dbms_config = tmp_path / "dbms_config.json"
    dbms_config.write_text(
        json.dumps({"version": 1, **{d: DBMS_CONFIG[d] for d in FOLHA_DBMS}}), encoding="utf-8"
    )
    with open(FOLHA / "pessoas.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    clean_all(DBMS_CONFIG)
    yield SimpleNamespace(config=tmp_path / "import_config.json", dbms_config=dbms_config,
                          rows=rows)
    clean_all(DBMS_CONFIG)


def _neo4j_query(q):
    driver, database = _neo4j(DBMS_CONFIG)
    try:
        with driver.session(database=database) as s:
            return [r.data() for r in s.run(q)]
    finally:
        driver.close()


def test_folha_import(folha):
    run_import(folha.config, dbms_config_path=folha.dbms_config)
    addresses = {(r["rua"], r["n"], r["cidade"]) for r in folha.rows}
    assert _neo4j_query("MATCH (p:Pessoa) RETURN count(p) AS c") == [{"c": len(folha.rows)}]
    assert _neo4j_query("MATCH (e:Endereco) RETURN count(e) AS c") == [{"c": len(addresses)}]
    shared = _neo4j_query(
        "MATCH (p:Pessoa)-[:MORA_EM]->(e:Endereco {rua: 'Rua das Flores', n: 120}) "
        "RETURN count(DISTINCT e) AS nodes, count(p) AS people")
    assert shared == [{"nodes": 1, "people": 2}]
    assert _neo4j_query("MATCH ()-[r:MORA_EM]->() RETURN count(r) AS c") == [{"c": len(folha.rows)}]

    first = folha.rows[0]
    client = _redis(DBMS_CONFIG)
    try:
        value = json.loads(client.get(f"pessoa:{first['cpf']}"))
    finally:
        client.close()
    assert "cpf" not in value and value["nome"] == first["nome"] and value["rua"] == first["rua"]

    client, database = _mongo(DBMS_CONFIG)
    try:
        doc = client[database]["pessoas"].find_one({"cpf": int(first["cpf"])})
    finally:
        client.close()
    assert doc["endereco"] == {"rua": first["rua"], "n": int(first["n"]), "cidade": first["cidade"]}

    cluster, session = _cassandra(DBMS_CONFIG)
    try:
        (row,) = session.execute("SELECT nome, endereco FROM pic_live.pessoa WHERE cpf = %s",
                                 (int(first["cpf"]),))
    finally:
        cluster.shutdown()
    assert row.nome == first["nome"]
    assert tuple(row.endereco) == (first["rua"], int(first["n"]), first["cidade"])


def test_folha_import_twice_equals_once(folha):
    run_import(folha.config, dbms_config_path=folha.dbms_config)
    once = dump_all(DBMS_CONFIG)
    run_import(folha.config, dbms_config_path=folha.dbms_config)
    assert dump_all(DBMS_CONFIG) == once


def _cassandra_execute(*statements):
    cluster, session = _cassandra(DBMS_CONFIG)
    try:
        for statement in statements:
            session.execute(statement, timeout=60)
    finally:
        cluster.shutdown()


_CREATE_KEYSPACE = ("CREATE KEYSPACE pic_live WITH replication = "
                    "{'class': 'SimpleStrategy', 'replication_factor': 1}")


@pytest.mark.parametrize("failing", ["neo4j", "cassandra"])
def test_folha_failed_import_is_rolled_back(folha, failing):
    # An existing (empty) keyspace: the rollback must drop the new table and type
    # themselves, not just the keyspace of an initial load.
    _cassandra_execute(_CREATE_KEYSPACE)
    before = dump_all(DBMS_CONFIG)
    assert before["cassandra"] == {"keyspace": True, "tables": {}, "types": []}
    with pytest.raises(ImportExecutionError, match="Rolled back"):
        run_import(
            folha.config, dbms_config_path=folha.dbms_config,
            sink_factories=failing_sink_factories(
                default_sink_factories(), dbms=failing, point="close", after_batches=0),
        )
    assert dump_all(DBMS_CONFIG) == before


def test_folha_existing_type_with_other_fields_stops(folha):
    _cassandra_execute(_CREATE_KEYSPACE, "CREATE TYPE pic_live.pessoa_endereco (rua text)")
    before = dump_all(DBMS_CONFIG)
    # Caught by the target schema check, before anything is written; the check at
    # preparation time (_ensure_types) stays as the safety net.
    with pytest.raises(TargetSchemaError, match=(
            r"Target schema check failed: 1 difference\(s\) in 1 table\(s\)")):
        run_import(folha.config, dbms_config_path=folha.dbms_config)
    assert dump_all(DBMS_CONFIG) == before


def _hash_config(folha) -> Path:
    """A copy of the example's import config with every Redis entity as a hash."""
    config = json.loads(folha.config.read_text(encoding="utf-8"))
    for entity in config["redis"]["entities"].values():
        entity["value_type"] = "hash"
    path = folha.config.with_name("hash_config.json")
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_folha_redis_hash_replaces_json(folha):
    run_import(folha.config, dbms_config_path=folha.dbms_config)        # JSON first
    run_import(_hash_config(folha), dbms_config_path=folha.dbms_config)
    first = folha.rows[0]
    client = _redis(DBMS_CONFIG)
    try:
        key = f"pessoa:{first['cpf']}"
        assert client.type(key) == "hash"
        fields = client.hgetall(key)
    finally:
        client.close()
    assert set(fields) == {"nome", "dn", "rua", "n", "cidade"}
    assert fields["nome"] == first["nome"] and fields["n"] == first["n"]


def test_folha_redis_hash_twice_equals_once(folha):
    run_import(_hash_config(folha), dbms_config_path=folha.dbms_config)
    once = dump_all(DBMS_CONFIG)
    run_import(_hash_config(folha), dbms_config_path=folha.dbms_config)
    assert dump_all(DBMS_CONFIG) == once


def test_folha_redis_hash_failed_import_is_rolled_back(folha):
    # Neo4j is the last DBMS and fails at close: Redis has written its hashes by then.
    run_import(folha.config, dbms_config_path=folha.dbms_config)        # JSON keys exist
    before = dump_all(DBMS_CONFIG)
    with pytest.raises(ImportExecutionError, match="Rolled back"):
        run_import(
            _hash_config(folha), dbms_config_path=folha.dbms_config,
            sink_factories=failing_sink_factories(
                default_sink_factories(), dbms="neo4j", point="close", after_batches=0),
        )
    assert dump_all(DBMS_CONFIG) == before


def test_old_format_edge_image_rolls_back_live(folha):
    _neo4j_query("CREATE (:User {user_id: 'u1'})-[:PURCHASED {order_number: 'o1'}]->"
                 "(:Product {product_id: 'p1'})")
    extra = {"from_label": "User", "from_key": "user_id", "to_label": "Product",
             "to_key": "product_id", "merge_keys": ["order_number"]}
    image = BeforeImage("edges", "PURCHASED", ("a_id", "b_id", "order_number"),
                        [("u1", "p1", "o1")], [], extra)
    sink = Neo4jSink(DBMS_CONFIG["neo4j"])
    try:
        assert sink.undo_image(image) == 1
    finally:
        sink.close()
    assert _neo4j_query("MATCH ()-[r:PURCHASED]->() RETURN count(r) AS c") == [{"c": 0}]
    assert _neo4j_query("MATCH (n:User) RETURN count(n) AS c") == [{"c": 1}]
