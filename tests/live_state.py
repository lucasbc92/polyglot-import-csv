"""Snapshot and cleanup of the live test targets (tests/test_rollback_live.py).

``dump_all(cfg)`` photographs everything the live tests can write to, so that two
snapshots compare with ``==``; ``clean_all(cfg)`` empties those targets. ``cfg`` is
the DBMS connection settings (a ``dbms_config`` dict) that point at the test targets:
the PostgreSQL schema, the MongoDB database, the Cassandra keyspace and the Redis db
it names. Neo4j Community has a single database, so there the targets are the
``LABELS`` labels, the ``EDGES`` edges and the ``pic_*`` constraints, wherever
``cfg`` points: cleaning deletes them.
"""

from __future__ import annotations

from typing import Any, Dict, List

LABELS = ("User", "Product", "Pessoa", "Endereco")
EDGES = ("PURCHASED", "MORA_EM")


def _sorted(items) -> List[Any]:
    """Driver values of mixed types (None, Decimal, datetime...) in a stable order."""
    return sorted(items, key=repr)


# -- PostgreSQL ---------------------------------------------------------------------


def _pg(cfg):
    from polyglotimportcsv.importers.postgres_importer import _connect

    cx = _connect(cfg["postgres"]["connection"])
    cx.autocommit = True
    return cx


def _pg_dump(cfg) -> Dict[str, Any]:
    schema = cfg["postgres"]["schema"]
    cx = _pg(cfg)
    try:
        cur = cx.cursor()
        cur.execute("SELECT to_regnamespace(%s)", (schema,))
        if cur.fetchone()[0] is None:
            return {"schema": False}
        cur.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s "
            "ORDER BY table_name",
            (schema,),
        )
        tables = {}
        for (table,) in cur.fetchall():
            cur.execute(f'SELECT * FROM "{schema}"."{table}"')
            columns = [d[0] for d in cur.description]
            tables[table] = {"columns": columns, "rows": _sorted(cur.fetchall())}
        cur.execute(
            "SELECT conname FROM pg_constraint WHERE contype = 'f' "
            "AND connamespace = to_regnamespace(%s) ORDER BY conname",
            (schema,),
        )
        fks = [name for (name,) in cur.fetchall()]
        return {"schema": True, "tables": tables, "foreign_keys": fks}
    finally:
        cx.close()


def _pg_clean(cfg) -> None:
    cx = _pg(cfg)
    try:
        cx.cursor().execute(f'DROP SCHEMA IF EXISTS "{cfg["postgres"]["schema"]}" CASCADE')
    finally:
        cx.close()


# -- MongoDB ------------------------------------------------------------------------


def _mongo(cfg):
    from pymongo import MongoClient

    conn = cfg["mongodb"]["connection"]
    return MongoClient(conn["uri"], serverSelectionTimeoutMS=5000), conn["database"]


def _mongo_dump(cfg) -> Dict[str, Any]:
    client, name = _mongo(cfg)
    try:
        db = client[name]
        out = {}
        for coll in sorted(db.list_collection_names()):
            out[coll] = {
                "documents": _sorted(dict(d) for d in db[coll].find()),
                "indexes": {
                    iname: (info["key"], bool(info.get("unique")))
                    for iname, info in db[coll].index_information().items()
                },
            }
        return out
    finally:
        client.close()


def _mongo_clean(cfg) -> None:
    client, name = _mongo(cfg)
    try:
        client.drop_database(name)
    finally:
        client.close()


# -- Cassandra ----------------------------------------------------------------------


def _cassandra(cfg):
    from polyglotimportcsv.importers.cassandra_importer import _default_cassandra_session

    return _default_cassandra_session(cfg["cassandra"]["connection"])


def _cassandra_dump(cfg) -> Dict[str, Any]:
    keyspace = cfg["cassandra"]["connection"]["keyspace"]
    cluster, session = _cassandra(cfg)
    try:
        names = [r.keyspace_name for r in session.execute(
            "SELECT keyspace_name FROM system_schema.keyspaces")]
        if keyspace not in names:
            return {"keyspace": False}
        tables = sorted(r.table_name for r in session.execute(
            "SELECT table_name FROM system_schema.tables WHERE keyspace_name = %s", (keyspace,)))
        rows = {
            t: _sorted(sorted(r._asdict().items())
                       for r in session.execute(f'SELECT * FROM "{keyspace}"."{t}"'))
            for t in tables
        }
        types = sorted(r.type_name for r in session.execute(
            "SELECT type_name FROM system_schema.types WHERE keyspace_name = %s", (keyspace,)))
        return {"keyspace": True, "tables": rows, "types": types}
    finally:
        cluster.shutdown()


def _cassandra_clean(cfg) -> None:
    keyspace = cfg["cassandra"]["connection"]["keyspace"]
    cluster, session = _cassandra(cfg)
    try:
        session.execute(f'DROP KEYSPACE IF EXISTS "{keyspace}"', timeout=60)
    finally:
        cluster.shutdown()


# -- Redis --------------------------------------------------------------------------


def _redis(cfg):
    from polyglotimportcsv.importers.redis_importer import _default_redis_client

    return _default_redis_client(cfg["redis"]["connection"])


def _redis_dump(cfg) -> Dict[str, Any]:
    client = _redis(cfg)
    try:
        out = {}
        for key in sorted(client.scan_iter()):
            kind = client.type(key)
            value = client.get(key) if kind == "string" else client.dump(key)
            out[key] = (kind, value, client.ttl(key))
        return out
    finally:
        client.close()


def _redis_clean(cfg) -> None:
    client = _redis(cfg)
    try:
        client.flushdb()
    finally:
        client.close()


# -- Neo4j --------------------------------------------------------------------------


def _neo4j(cfg):
    from polyglotimportcsv.importers.neo4j_importer import _default_neo4j_driver

    conn = cfg["neo4j"]["connection"]
    return _default_neo4j_driver(conn), conn.get("database") or None


def _neo4j_dump(cfg) -> Dict[str, Any]:
    driver, database = _neo4j(cfg)
    try:
        with driver.session(database=database) as s:
            nodes = {
                label: _sorted(sorted(r["p"].items()) for r in s.run(
                    f"MATCH (n:{label}) RETURN properties(n) AS p"))
                for label in LABELS
            }
            edges = {
                edge: _sorted(
                    (sorted(r["a"].items()), sorted(r["b"].items()), sorted(r["p"].items()))
                    for r in s.run(
                        f"MATCH (a)-[r:{edge}]->(b) "
                        "RETURN properties(a) AS a, properties(b) AS b, properties(r) AS p")
                )
                for edge in EDGES
            }
            constraints = sorted(
                r["name"] for r in s.run("SHOW CONSTRAINTS YIELD name RETURN name")
                if r["name"].startswith("pic_")
            )
        return {"nodes": nodes, "edges": edges, "constraints": constraints}
    finally:
        driver.close()


def _neo4j_clean(cfg) -> None:
    driver, database = _neo4j(cfg)
    try:
        with driver.session(database=database) as s:
            for edge in EDGES:
                s.run(f"MATCH ()-[r:{edge}]->() DELETE r").consume()
            for label in LABELS:
                s.run(f"MATCH (n:{label}) DETACH DELETE n").consume()
            names = [r["name"] for r in s.run("SHOW CONSTRAINTS YIELD name RETURN name")]
            for name in names:
                if name.startswith("pic_"):
                    s.run(f"DROP CONSTRAINT {name} IF EXISTS").consume()
    finally:
        driver.close()


_DUMPS = {
    "postgres": _pg_dump, "mongodb": _mongo_dump, "cassandra": _cassandra_dump,
    "redis": _redis_dump, "neo4j": _neo4j_dump,
}
_CLEANS = {
    "postgres": _pg_clean, "mongodb": _mongo_clean, "cassandra": _cassandra_clean,
    "redis": _redis_clean, "neo4j": _neo4j_clean,
}


def dump_all(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the live tests can write, per DBMS, in a form that compares with ``==``."""
    return {dbms: dump(cfg) for dbms, dump in _DUMPS.items()}


def clean_all(cfg: Dict[str, Any]) -> None:
    """Empty every live test target (see the module docstring for Neo4j)."""
    for clean in _CLEANS.values():
        clean(cfg)
