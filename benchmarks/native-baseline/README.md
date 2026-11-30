# Native importers baseline / Roteiros com os importadores nativos

**EN.** The e-commerce scenario load (`data/ecommerce/import_config.json`) written with each
DBMS's own importer, as a user would write it without Polyglot Import CSV. It backs the
qualitative comparison in the report (chapter 5, "Comparação com os Importadores Nativos").

| DBMS | Importer | Script |
|---|---|---|
| PostgreSQL | `COPY` (server-side) | `postgres.sql`: staging tables + SQL for projection, casts, dedup and FKs |
| MongoDB | `mongoimport` | `mongodb.js`: aggregations for subdocuments, dates and the per-state split |
| Cassandra | `cqlsh COPY FROM` | `cassandra.cql` + `activity_csv()` in `run_native_baseline.py` (merges the four sources into the table's columns) |
| Redis | `redis-cli --pipe` | `redis_commands()` in `run_native_baseline.py` (one `SET` per row, JSON value) |
| Neo4j | `LOAD CSV` | `neo4j.cypher`: constraints, nodes and edges with `MERGE` |

`run_native_baseline.py` times each DBMS (file copy, preparation, import and post-processing)
and the same load through Polyglot Import CSV, cleaning the DBMSs before each run:

```bash
docker compose up -d --wait
.venv/Scripts/python.exe benchmarks/native-baseline/run_native_baseline.py --size 262144 --reps 3
```

Status: the PostgreSQL, MongoDB, Cassandra and Redis steps ran without errors on the
1,024-row dataset; the Neo4j step and the timed campaign have not been run yet (future work in
the report). `work/` holds temporary files and is not versioned.

**PT.** A carga do cenário e-commerce escrita com o importador de cada SGBD, como um usuário a
escreveria sem a Polyglot Import CSV; base da comparação qualitativa do Cap. 5 do relatório.
Situação: os passos do PostgreSQL, MongoDB, Cassandra e Redis rodaram sem erros com 1.024
linhas; o passo do Neo4j e a campanha cronometrada ainda não foram executados.
