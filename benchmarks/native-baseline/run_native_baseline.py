"""Compara a Polyglot Import CSV com os importadores nativos de cada SGBD.

Reproduz, com as ferramentas de cada SGBD, a mesma carga que o arquivo
``data/ecommerce/import_config.json`` descreve, sobre os CSVs gerados para a
avaliação (``data/benchmark/generated/<N>``), e mede o tempo de parede de cada SGBD:
cópia dos arquivos para o contêiner, preparo dos CSVs (quando o importador exige),
importação e o SQL, as agregações ou o Cypher que dão à carga a forma final. Em cada
repetição, a mesma carga é feita também pela Polyglot Import CSV, com os SGBDs limpos
antes de cada uma.

Uso (na raiz do repositório, com ``docker compose up -d --wait``):
    .venv/Scripts/python.exe benchmarks/native-baseline/run_native_baseline.py --size 262144 --reps 3
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCES = ("stock", "purchase", "select_product", "add_to_cart")


def sh(args, stdin: bytes | None = None) -> str:
    proc = subprocess.run(args, input=stdin, capture_output=True, cwd=ROOT)
    if proc.returncode != 0:
        raise RuntimeError(f"{args}: {proc.stderr.decode(errors='replace')[-2000:]}")
    return proc.stdout.decode(errors="replace")


def dc_exec(service: str, *cmd: str, stdin: bytes | None = None) -> str:
    return sh(["docker", "compose", "exec", "-T", service, *cmd], stdin)


def dc_cp(path: Path, service: str, dest: str) -> None:
    sh(["docker", "compose", "cp", str(path), f"{service}:{dest}"])


# --- preparo dos CSVs para os importadores que não leem o CSV como ele é ----------------

def activity_csv(data: Path, out: Path) -> None:
    """Une as quatro fontes nas colunas da tabela user_activity_log (cqlsh COPY)."""
    cols = ("user_id", "timestamp", "_source", "product_id", "order_number",
            "selected_product_id", "shopping_cart_id")
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["user_id", "event_time", "event_type", "product_id", "order_number",
                    "selected_product_id", "shopping_cart_id"])
        for src in SOURCES:
            with (data / f"ecommerce_{src}.csv").open(newline="", encoding="utf-8") as fin:
                for row in csv.DictReader(fin):
                    row["_source"] = src
                    w.writerow([row.get(c, "") for c in cols])


def _resp(*parts: str) -> bytes:
    out = [f"*{len(parts)}\r\n".encode()]
    for p in parts:
        b = p.encode("utf-8")
        out.append(b"$%d\r\n%s\r\n" % (len(b), b))
    return b"".join(out)


def _num(v: str):
    try:
        return int(v)
    except ValueError:
        return v


def redis_commands(data: Path) -> bytes:
    """Gera o arquivo de comandos SET, no protocolo do Redis, para o redis-cli --pipe."""
    chunks = []
    with (data / "ecommerce_add_to_cart.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            key = row.pop("shopping_cart_id")
            value = {k: _num(v) for k, v in row.items()}
            chunks.append(_resp("SET", key, json.dumps(value)))
    with (data / "ecommerce_select_product.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            value = {"user_name": row["user_name"], "user_email": row["user_email"],
                     "last_seen": row["timestamp"]}
            chunks.append(_resp("SET", row["user_id"], json.dumps(value)))
    return b"".join(chunks)


# --- carga nativa, um SGBD por vez -------------------------------------------------------

def native_postgres(data: Path, work: Path) -> None:
    for src in ("stock", "purchase"):
        dc_cp(data / f"ecommerce_{src}.csv", "postgres", "/tmp/")
    dc_exec("postgres", "psql", "-q", "-U", "postgres", "-d", "ecommerce", "-f", "-",
            stdin=(HERE / "postgres.sql").read_bytes())


def native_mongodb(data: Path, work: Path) -> None:
    for src in ("stock", "purchase"):
        dc_cp(data / f"ecommerce_{src}.csv", "mongodb", "/tmp/")
        dc_exec("mongodb", "mongoimport", "--quiet", "--db", "ecommerce", "--collection",
                f"stg_{src}", "--type", "csv", "--headerline",
                "--file", f"/tmp/ecommerce_{src}.csv")
    dc_cp(HERE / "mongodb.js", "mongodb", "/tmp/")
    dc_exec("mongodb", "mongosh", "--quiet", "/tmp/mongodb.js")


def native_cassandra(data: Path, work: Path) -> None:
    activity_csv(data, work / "activity.csv")
    dc_cp(work / "activity.csv", "cassandra", "/tmp/")
    dc_cp(HERE / "cassandra.cql", "cassandra", "/tmp/")
    out = dc_exec("cassandra", "cqlsh", "--request-timeout=120", "-f", "/tmp/cassandra.cql")
    (work / "cqlsh.log").write_text(out, encoding="utf-8")


def native_redis(data: Path, work: Path) -> None:
    out = dc_exec("redis", "redis-cli", "--pipe", stdin=redis_commands(data))
    if "errors: 0" not in out:
        raise RuntimeError(f"redis-cli --pipe: {out}")


def native_neo4j(data: Path, work: Path) -> None:
    for src in ("stock", "purchase"):
        dc_cp(data / f"ecommerce_{src}.csv", "neo4j", "/var/lib/neo4j/import/")
    dc_cp(HERE / "neo4j.cypher", "neo4j", "/tmp/")
    dc_exec("neo4j", "cypher-shell", "-u", "neo4j", "-p", "password", "-f", "/tmp/neo4j.cypher")


NATIVE = {
    "postgres": native_postgres,
    "mongodb": native_mongodb,
    "cassandra": native_cassandra,
    "redis": native_redis,
    "neo4j": native_neo4j,
}


# --- limpeza e contagens -------------------------------------------------------------------

def clean_all() -> None:
    import psycopg2
    import redis
    from cassandra.cluster import Cluster
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    cx = psycopg2.connect(host="127.0.0.1", dbname="ecommerce", user="postgres",
                          password="postgres")
    cx.autocommit = True
    with cx.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    cx.close()
    MongoClient("mongodb://127.0.0.1:27017").drop_database("ecommerce")
    cluster = Cluster(["127.0.0.1"])
    session = cluster.connect()
    session.default_timeout = 120
    session.execute("DROP KEYSPACE IF EXISTS ecommerce")
    cluster.shutdown()
    redis.Redis().flushall()
    driver = GraphDatabase.driver("bolt://127.0.0.1:7687", auth=("neo4j", "password"))
    with driver.session() as s:
        s.run("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS").consume()
        for rec in list(s.run("SHOW CONSTRAINTS YIELD name")):
            s.run(f"DROP CONSTRAINT `{rec['name']}`").consume()
    driver.close()


def counts() -> dict:
    import psycopg2
    import redis
    from cassandra.cluster import Cluster
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    res = {}
    cx = psycopg2.connect(host="127.0.0.1", dbname="ecommerce", user="postgres",
                          password="postgres")
    with cx.cursor() as cur:
        for t in ("categories", "products", "inventory", "orders"):
            cur.execute(f"SELECT count(*) FROM {t}")
            res[f"postgres.{t}"] = cur.fetchone()[0]
    cx.close()
    db = MongoClient("mongodb://127.0.0.1:27017")["ecommerce"]
    res["mongodb.product_catalog"] = db.product_catalog.count_documents({})
    res["mongodb.orders_state_*"] = sum(db[c].count_documents({})
                                        for c in db.list_collection_names()
                                        if c.startswith("orders_state_"))
    cluster = Cluster(["127.0.0.1"])
    session = cluster.connect()
    session.default_timeout = 120
    res["cassandra.user_activity_log"] = session.execute(
        "SELECT count(*) FROM ecommerce.user_activity_log").one()[0]
    cluster.shutdown()
    res["redis.keys"] = redis.Redis().dbsize()
    driver = GraphDatabase.driver("bolt://127.0.0.1:7687", auth=("neo4j", "password"))
    with driver.session() as s:
        res["neo4j.User"] = s.run("MATCH (n:User) RETURN count(n) AS c").single()["c"]
        res["neo4j.Product"] = s.run("MATCH (n:Product) RETURN count(n) AS c").single()["c"]
        res["neo4j.PURCHASED"] = s.run(
            "MATCH ()-[e:PURCHASED]->() RETURN count(e) AS c").single()["c"]
    driver.close()
    return res


def run_picsv(data: Path) -> float:
    args = [sys.executable, "-m", "polyglotimportcsv",
            "--config", "data/ecommerce/import_config.json",
            "--dbms-config", "data/ecommerce/dbms_config.json",
            "--no-data", "--log-level", "WARNING"]
    for src in SOURCES:
        args += ["--source", f"{src}={data / f'ecommerce_{src}.csv'}"]
    t0 = time.perf_counter()
    sh(args)
    return time.perf_counter() - t0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", type=int, default=262144)
    ap.add_argument("--reps", type=int, default=3)
    a = ap.parse_args()
    data = ROOT / "data" / "benchmark" / "generated" / str(a.size)
    work = HERE / "work"
    work.mkdir(exist_ok=True)
    out = HERE / f"results-{a.size}.csv"
    rows = []
    for rep in range(1, a.reps + 1):
        clean_all()
        total = 0.0
        for dbms, fn in NATIVE.items():
            t0 = time.perf_counter()
            fn(data, work)
            dt = time.perf_counter() - t0
            total += dt
            rows.append({"rep": rep, "tool": "native", "dbms": dbms, "seconds": round(dt, 2)})
            print(f"rep {rep} native {dbms}: {dt:.2f} s", flush=True)
        rows.append({"rep": rep, "tool": "native", "dbms": "total", "seconds": round(total, 2)})
        native_counts = counts()
        print(f"rep {rep} native counts: {native_counts}", flush=True)
        clean_all()
        dt = run_picsv(data)
        rows.append({"rep": rep, "tool": "picsv", "dbms": "total", "seconds": round(dt, 2)})
        print(f"rep {rep} picsv total: {dt:.2f} s", flush=True)
        picsv_counts = counts()
        print(f"rep {rep} picsv counts: {picsv_counts}", flush=True)
        (HERE / f"counts-{a.size}.json").write_text(
            json.dumps({"native": native_counts, "picsv": picsv_counts}, indent=2),
            encoding="utf-8")
        with out.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["rep", "tool", "dbms", "seconds"])
            w.writeheader()
            w.writerows(rows)
    for tool, dbms in sorted({(r["tool"], r["dbms"]) for r in rows}):
        vals = [r["seconds"] for r in rows if r["tool"] == tool and r["dbms"] == dbms]
        print(f"median {tool} {dbms}: {statistics.median(vals):.2f} s ({vals})", flush=True)


if __name__ == "__main__":
    main()
