<!-- Language selector: keep this block at the top for GitHub / editors -->
**Language / Idioma / Língua:** [English](#english) · [Português (BR)](#português-br)

---

## English

Python CLI that imports CSV data into **PostgreSQL, Redis, MongoDB, Apache Cassandra, and Neo4j** using **two JSON files** validated with **JSON Schema**:

- `import_config.json` — a required `sources` block declaring where to read CSV data from, plus the entity/relationship/column mapping from each source to each DBMS.
- `dbms_config.json` — the connection settings for each DBMS (which DBMS are available).

The import configuration may only target DBMS declared in the DBMS configuration; otherwise the run aborts before touching any CSV or database.

### Sources

The `sources` block supports two input modes, chosen per config:

- **Per-entity CSVs (default):** one CSV path per named source, e.g. `"sources": {"stock": "ecommerce_stock.csv", "purchase": "ecommerce_purchase.csv"}`. Each file IS the origin of its rows — no discriminator column needed.
- **Combined CSV:** a single CSV whose column 0 values become source names, e.g. `"sources": {"ecommerce": {"file": "ecommerce_join.csv", "origin_column": true}}`. The importer slices the file by that column's distinct values; each value is exposed to mappings as the `_source` pseudo-column.

Any source's path can be overridden at run time with `--source NAME=PATH` (repeatable), without editing the config.

### Download

Ready-to-run executables for Windows and Linux — the CLI and the GUI, no Python
needed — are attached to each release on the
[releases page](https://github.com/lucasbc92/polyglot-import-csv/releases). Every
package ships the e-commerce example, `docker-compose.yml` and a `README.md`
with the first steps.

### Requirements

- Python 3.9+ (official Cassandra driver C extensions are easiest on Python ≤3.11; `--dry-run` never opens sockets).

### Install

```bash
pip install -e ".[dev]"
```

### Graphical interface

```bash
pip install -e ".[gui]"
polyglotimportcsv-gui
```

The window builds the command for you, shows it before running, and streams the
CLI's output into an integrated console. The command shown is the command that
runs — you can switch the panel to edit mode and type it yourself. The options
panel has one control for each option it offers. It has none for the read block
and the write batch: the CLI chooses them for each run (see `--chunk-size` below),
so the command leaves them out.

The integrated console shows the CLI's colours: with `FORCE_COLOR` set, the CLI
writes ANSI escapes even into a pipe. The GUI does not offer `--benchmark`, which remains available in the CLI.
Before a run, the GUI validates both configurations and the CSV headers with
the CLI's own code; the inference and validation reads run in the CLI itself.
After a run, **Save log…** copies the session log, and clicking the log path in
the status bar opens its folder.

### Usage

```bash
python -m polyglotimportcsv \
  --config data/ecommerce/import_config.json \
  --dbms-config data/ecommerce/dbms_config.json \
  --dry-run
```

`--dbms-config` is optional; when omitted it defaults to `dbms_config.json` next to `--config`. Add `--source NAME=PATH` (repeatable) to override individual source paths without editing the config.

**Running example** (single script; use [Git Bash](https://git-scm.com/) on Windows or any Unix shell):

```bash
./run_example.sh                  # Docker (if needed) + clean + dry-run + import + inspect
./run_example.sh --dry-run        # validate config and CSV data only (no Docker)
./run_example.sh --fresh-start      # first-time: wipe volumes/images, re-pull, full default flow
./run_example.sh --clean --dry-run --import --inspect   # explicit equivalent of default
./run_example.sh --config data/ecommerce/import_config_combined.json   # combined CSV mode
```

Requires Docker for import/clean/inspect. Use `--fresh-start` for a true first-time run (removes volumes and images, re-pulls, then default flow). Every command is printed as `$ ...` in the terminal and in `logs/`.

Options:

- `--only postgres,redis` — run only the listed DBMS. If none of them is configured, the run stops with an error.
- `--dry-run` — run every check, on the headers and on the data rows, and print the row counts per entity or partition and per relationship, connecting to no DBMS and writing nothing. It reads the files (the inference and validation reads) in chunks, so it also works on large files.
- `--chunk-size MB` — memory budget of each read chunk, in MB (minimum 16, maximum 256). The rows per chunk of each source are computed from the width of its rows, measured on its first 1000 rows, so a chunk takes about this much memory. A value out of range is a usage error. Without it, the block is chosen for each run: the one that reads the largest source whole, unless the predicted peak memory would exceed a quarter of the free memory, in which case it is the largest block that fits (`auto_size.py`). The chosen size and the reason are printed and recorded in the session log, e.g. `Read block: 96 MB (auto: largest source read whole (96.1 MB); 1033 MB free)`.
- `--batch-size N` — rows per write batch (default 2048, minimum 512, maximum 8192). The batch of an entity is the smaller of N and the rows of one read chunk of its sources.
- `--log-level DEBUG|INFO|WARNING|ERROR` — terminal verbosity (default `INFO`); the session log file under `logs/` always records `DEBUG`.
- `--show-data` — force the per-entity record dump to show every row; `--no-data` suppresses it entirely. The default (neither flag) is `--sample`, below.
- `--sample N` — show the first N rows of each entity (default 50). `--show-data` shows every row; `--no-data` none. `--sample` cannot be combined with either.
- `--benchmark` — write per-phase metrics (`infer`, `validate` and one `write` per DBMS) to `benchmarks/benchmark_<timestamp>.json` and append `benchmarks/benchmark_history.csv` (implies `--no-data`).
- `--check-dbms` — only check that the target DBMS answer and exit (see "Checking the DBMS").
- `--rollback` — undo the interrupted import recorded in the rollback journal, then exit (see "Rollback after a failed write"). It only takes `--config`, `--dbms-config` and `--log-level`: combined with any other option (`--dry-run`, `--no-rollback`, `--benchmark`, `--check-dbms`, `--only`, `--source`, `--chunk-size`, `--batch-size`, `--show-data`/`--no-data`, `--sample`) it is a usage error.
- `--no-rollback` — write without the rollback journal: a failed write leaves partial data.

### Validation before writing

The upfront validation has three stages:

1. **JSON Schema** — `import_config.json` and `dbms_config.json`, each against its bundled schema.
2. **Cross-file consistency** — the import configuration only targets DBMS declared in the DBMS configuration.
3. **Columns, keys and data, checked against the CSVs** — first the headers, then the data, in an inference read and a validation read.

If any stage fails, nothing is written in any DBMS and the command exits with code 1.

An import runs in this order:

1. Stages 1 and 2, then the headers of every source. The header check finds a mapped column, a filter column, or a Cassandra partition or clustering column that does not exist; a PostgreSQL or Neo4j relationship that names an unknown entity, key or property; a PostgreSQL foreign key whose `references_key` is not the key of its `to` entity, since a foreign key must reference a primary key; a PostgreSQL or MongoDB entity with no `is_key` column (MongoDB's must sit at the top level of the document, since the key identifies the document); and nested columns in a DBMS that takes only flat ones. An `--only` that names no DBMS the configuration declares is an error too.
2. The DBMS check (see "Checking the DBMS"), which `--dry-run` skips.
3. The **inference read**: every source the selected DBMS use is read in chunks, and the type of each column is inferred over the whole file, not over a sample. It connects to no DBMS and keeps only per-column aggregates in memory.
4. The **validation read**: every source is read again, with those types, and each chunk goes through the same code the write uses (filters, type conversion, `each`, row shaping per DBMS), with the writes replaced by checks. Each kind of problem is reported with a count and up to 5 examples, with file, line, column and value.
5. The **write read**: one DBMS at a time (postgres, mongodb, cassandra, redis, neo4j), in batches, through its sink, the DBMS's write adapter. Neo4j relationships are written in a second pass, after all nodes. The summary compares the rows written with those counted by the validation read; a difference is a warning, not a failure, because what was written stays written.

The validation read reports these problems:

- a value that does not convert to the type inferred for its column, such as a malformed date in a column of dates;
- a value that the declared `db_type` (PostgreSQL) or the CQL type (Cassandra) would refuse, such as text in a `BIGINT`, an integer out of range, an invalid `TIMESTAMP` or `DATE`, or a non-boolean in a `BOOLEAN`;
- an integer beyond 64 bits in a column written to MongoDB or Neo4j, which refuse it;
- an empty key: an empty `is_key` column (PostgreSQL, MongoDB, Redis, Neo4j) or an empty Cassandra partition or clustering column;
- a dangling reference: in PostgreSQL, a `foreign_key` value with no equal `references_key` among the rows written to the `to` entity; in Neo4j, a relationship endpoint with no node in its entity.

A combined CSV adds two errors: an empty origin value, and a source named in the mapping that never appears in the origin column (the message lists the origin values found).

These are not errors:

- an empty `foreign_key` or relationship endpoint, which means no relationship;
- an integral number such as `3.0` or `1e3` in an integer column, which is converted exactly to the integer;
- repeated keys: the last row wins in every DBMS;
- rows excluded by filters;
- origin values of a combined CSV that no entity uses, which are only noted, with their row counts.

An entity with 0 rows is only a warning.

### Checking the DBMS

Before reading any data row, a real import checks that every target DBMS (those in
the import configuration, narrowed by `--only`) answers on its address, and
stops before writing anything if one does not. `--check-dbms` runs only that
check and exits, with code 0 when all are up:

```bash
python -m polyglotimportcsv --config data/ecommerce/import_config.json \
  --dbms-config data/ecommerce/dbms_config_windows.json --check-dbms
```

For each DBMS that is down, the output shows how to start it, taken from the
optional `start` block of that DBMS in the connection file: a command for a
DBMS installed on the machine, or a Docker Compose service (the file path is
relative to the connection file).

```json
"postgres":  { "connection": { "...": "..." }, "start": { "command": "net start postgresql-x64-16" } },
"cassandra": { "connection": { "...": "..." }, "start": { "compose": { "file": "../../docker-compose.yml", "service": "cassandra" } } }
```

The tool never runs these commands: copy them into a terminal (service commands
usually need an administrator terminal or `sudo`). `data/ecommerce/` ships three
connection files with the same connections and different `start` blocks:
`dbms_config.json` (Docker Compose, the default), `dbms_config_windows.json` and
`dbms_config_linux.json`. Service names vary between installations; adjust them
to yours. In the GUI, the "Verificar SGBDs" button runs the same check.

### Rollback after a failed write

A real import records, before each batch, what that batch is about to overwrite in a rollback journal (write-ahead, flushed to disk), and also the tables, collections, keyspaces, indexes and constraints it creates. The journal holds no user name or password.

- If the write fails, or you press Ctrl+C, the import undoes what it wrote, DBMS by DBMS, newest first, and ends with an error that says `Rolled back: ...`. A DBMS that cannot be restored (for instance, because it went down) is listed as `Still pending`, and its journal stays.
- When the run finishes, its journal is deleted. A dry-run writes none.
- While a journal is pending, no new import starts: it stops with the run, its start time, the DBMS it wrote to and the command to run, `polyglotimportcsv --config <config> --rollback`. `--rollback` connects with `--dbms-config` or, when omitted, with the connection file the interrupted run recorded (the default one next to `--config` if that file is gone), and refuses to touch anything if the server differs from the one the run wrote to. It exits with status 1 while a DBMS is still pending.
- A running import holds a lock on its journal, so it never counts as pending: while one runs, another import stops with `Another import is running` (its run and start time), and `--rollback` refuses to touch anything. A process that is killed loses the lock, and its journal is then pending.
- Ctrl+C during the rollback itself leaves the journal pending; run `--rollback` again. A Ctrl+C anywhere else exits with status 130 and prints that command.
- `--no-rollback` writes no journal and warns; a failure then leaves partial data.

The journals live in `%LOCALAPPDATA%\polyglotimportcsv\journal` on Windows and in `$XDG_STATE_HOME/polyglotimportcsv/journal` (default `~/.local/state/polyglotimportcsv/journal`) elsewhere. Set `POLYGLOTIMPORTCSV_JOURNAL_DIR` to use another folder. The graphical interface runs the same command; its stop button ends the process and leaves the journal pending, so the next import shows the `--rollback` command.

### Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (English + PT) for layering, SOLID mapping, and how **injectable sink factories** keep tests free of real databases. The TCC report lives in [docs-tcc/](docs-tcc/).

### Layout

| Path | Purpose |
|------|---------|
| `src/polyglotimportcsv/` | CLI, validation, filters, runner |
| `src/polyglotimportcsv/sinks/` | One `DbmsSink` per DBMS; the write port is `dbms_sink.py` |
| `src/polyglotimportcsv/importers/` | DBMS-specific helpers the sinks use (connections, DDL and statements, row shaping) |
| `src/polyglotimportcsv/schemas/` | Bundled JSON Schemas (`import_config`, `dbms_config`) |
| `data/ecommerce/` | Sample CSVs + `import_config.json` + `dbms_config*.json` |
| `logs/` | Session logs from `run_example.sh` and direct CLI runs (gitignored) |
| `tests/` | `pytest` (stubs for I/O per TDD skill) |
| `docs-tcc/` | TCC I report (Markdown, BibTeX); `docs-tcc/scripts/` for Pandoc PDF/ODT |

### Scripts

- `./run_example.sh` — orchestrates Docker, import, clean, and inspect (see `--help`).
- `scripts/inspect_persisted_data.py` — low-level `clean` / `inspect` helpers (usually invoked via `run_example.sh`).

**Tab completion (Git Bash / bash):** add to `~/.bashrc` (use the absolute path of *your* clone), then open a new terminal:

```bash
# Replace with the path where you cloned the repository, e.g.:
#   ~/Documentos/UFSC/TCC1/polyglot-import-csv
source "/path/to/polyglot-import-csv/scripts/run_example.completion.bash"
```

After that, `./run_example.sh --` + TAB suggests flags (`--fresh-start`, `--clean`, `--inspect`, …); `--config` / `--log-file` suggest paths under `data/ecommerce/` and `logs/`.

### Benchmarks

Generate a deterministic synthetic e-commerce dataset. `--rows` is the **total
number of rows across all sources** (split ~1:3:2:2 among stock/purchase/select/
cart with slight seeded jitter), not the product count; the same `--seed`
reproduces byte-identical files:

    python scripts/generate_benchmark_data.py --rows 100000 --seed 42 \
      --out data/benchmark/generated/100000 --mode both

A small 1 000-row reference dataset is committed under `data/benchmark/` (both
input modes) for quick tests and CI.

Run the benchmark matrix (sizes × modes × chunk sizes × repetitions) over **live** databases —
bring them up first (`docker compose up --wait` or `./run_example.sh`). Each
import is preceded by a clean, so every measurement is a cold load:

    python scripts/run_benchmarks.py --sizes 1000,10000,100000 \
      --modes multi,combined --repetitions 3

`--chunk-sizes` lists the read chunk sizes to measure, in MB (each from 16 to 256).
Every size is another cell of the matrix, which is how a campaign compares memory and
time across chunk sizes. The default, `auto`, is the block the CLI would choose,
resolved once per (size, mode) when the matrix starts, with one reading of the free
memory, and saved in the metadata (`auto_chunks`) so that every repetition, and a
`--resume`, measures the same block; `--auto-chunks-from <campaign JSON>` reuses the
blocks of another campaign, so a memory campaign measures the blocks its timing
campaign measured. `--batch-sizes` lists the write batches to measure (default `2048`;
each from 512 to 8192):

    python scripts/run_benchmarks.py --sizes 100000 --modes multi \
      --chunk-sizes 16,64,256 --repetitions 3 --out benchmarks/chunk-sizes

`benchmarks/` (the default `--out`) keeps the report's campaigns, whose
`benchmark_results.csv` has an older header (an `execution` column where the new
header has `chunk_mb`), so new runs should pass `--out` with another folder;
otherwise the script stops before measuring anything.

A crash part-way through does not cost the runs already measured: they are written
to `benchmarks/benchmark_checkpoint.json` after every import. Re-run with the same
axis flags plus `--resume` to measure only the missing cells:

    python scripts/run_benchmarks.py --sizes 1000,10000,100000 \
      --modes multi,combined --repetitions 3 --resume

Three more flags measure the rollback journal (see "Rollback after a failed write"):

- `--scenarios initial,repeated` (default `initial`): `initial` loads into emptied
  DBMS; `repeated` loads the data once with no journal, then measures a second load of
  the same keys with other values (`--seed + 1` draws them), the load of data the DBMS
  already holds.
- `--rollback on|off|on,off` (default `on`): the journal on, off (the `--no-rollback`
  baseline), or both as an axis of the matrix.
- `--failure none|middle|end` (default `none`): every measured import fails on purpose,
  so the run measures the rollback. `middle` fails the DBMS in the middle of the import
  order (`postgres, mongodb, cassandra, redis, neo4j`) in its second write batch; `end`
  fails the last one when it closes. It needs `--rollback on`. The run keeps its
  metrics, with one `rollback` phase per DBMS undone.

A failure run needs the failing DBMS to get a second write batch, so the failure
campaigns use `--sizes 16384,32768,65536,131072,262144` (the later `--sizes` replaces the
protocol's); a size too small for it stops the matrix with an error. The three go into the metadata, and `--resume` only continues a matrix with the same
values. The `journal` phase (the time the journal costs a DBMS) and the `rollback`
phase come out beside `write`. The measurement campaign (`benchmarks/v5`) is:

    PROTOCOL="--sizes 1024,16384,32768,65536,131072,262144 --modes multi,combined \
      --repetitions 3 --chunk-sizes auto --batch-sizes 2048 --seed 42"
    python scripts/run_benchmarks.py $PROTOCOL --scenarios initial,repeated \
      --rollback on,off --no-trace-memory --out benchmarks/v5/timings
    python scripts/run_benchmarks.py $PROTOCOL --scenarios initial,repeated \
      --rollback on,off \
      --auto-chunks-from benchmarks/v5/timings/benchmark_run_<timestamp>.json \
      --out benchmarks/v5/memory
    python scripts/run_benchmarks.py $PROTOCOL --sizes 16384,32768,65536,131072,262144 \
      --scenarios repeated --rollback on --failure middle --out benchmarks/v5/rollback-middle
    python scripts/run_benchmarks.py $PROTOCOL --sizes 16384,32768,65536,131072,262144 \
      --scenarios repeated --rollback on --failure end --out benchmarks/v5/rollback-end

A repetition is a full sweep of the matrix, not a burst of runs of the same cell.
The databases stay up for the whole matrix, so the first measurements pay the
warm-up (JVM JIT on Cassandra/Neo4j, DB buffers, OS page cache); sweeping spreads
that cost over every cell's first pass, and the median across passes drops it.

The tool has a single write strategy: vectorized type casting and batched
writes. The row-at-a-time baseline the report compares it against (`naive`) was
removed in 2.0.0; `benchmarks/naive/` and `benchmarks/timings-naive/` were
measured before the removal; version 1.1.0 is the last release that has it.

Cassandra absorbs those batched writes at concurrency 64, and a node busy flushing
or compacting can stop answering for longer than the driver's 10s default request
timeout. The session therefore uses 30s (`cassandra.connection.request_timeout` in
`dbms_config.json` overrides it), and rows a batch reports as failed are retried
with backoff — retrying is safe because a Cassandra `INSERT` is an upsert on the
primary key. Without that, one slow response ends the whole matrix.

Each run records `peak_memory_mb` (whole-import peak measured with `tracemalloc`),
which is what a larger chunk size trades against time. The same knob exists on a
single import: `python -m polyglotimportcsv --chunk-size 64`.

`tracemalloc` instruments every allocation, so it inflates the recorded seconds by
an amount that depends on how many allocations a run makes — and chunk sizes do not
allocate alike (a larger chunk means fewer, larger pandas allocations), so the
overhead does not simply cancel out between them. Measure it before trusting a
timing comparison:

    python scripts/benchmark_tracemalloc_ab.py --size 10000 \
      --chunk-sizes 16,64,256 --repetitions 3

It runs the same cell with and without tracing, interleaving the two arms pass by
pass so both share the warm-up, and prints the overhead per chunk size.

Results land in `benchmarks/`: a `benchmark_run_<timestamp>.json` plus an
append-only `benchmark_results.csv` (`timestamp,size,mode,chunk_mb,batch_lines,scenario,rollback,failure,dbms,
entity,phase,rows,median_seconds,rows_per_second,peak_memory_mb,journal_bytes,free_memory_mb`) for the
report graphs. The JSON metadata also records the measured commit (`git_commit`,
suffixed `-dirty` when `src/` has uncommitted changes).
The `phase` column holds `infer` and `validate`, once per import, and `write`, `journal`
and `rollback`, once per DBMS (the last two only when the journal is on, and `rollback`
only after a failure). `journal_bytes` is the size of the undo journal of the import
(median over the repetitions; at rollback time on a failed run; `0` without the journal).

### Use of AI tools

This project was developed with the assistance of Claude Code (Anthropic), an AI
assistant used throughout the work.

### License

MIT — see [LICENSE](LICENSE).

---

## Português (BR)

Ferramenta em Python para importar dados de CSV para **vários SGBDs** ao mesmo tempo — PostgreSQL, Redis, MongoDB, Apache Cassandra e Neo4j — com base em **dois arquivos JSON** validados por *JSON Schema*:

- `import_config.json` — um bloco `sources` obrigatório que declara de onde ler os dados CSV, além do mapeamento de entidades, relacionamentos e colunas de cada origem para cada SGBD.
- `dbms_config.json` — as configurações de conexão de cada SGBD (quais bancos estão disponíveis).

A configuração de importação só pode referenciar SGBDs declarados na configuração de conexão; caso contrário, a execução é abortada antes de ler qualquer CSV ou conectar a qualquer banco.

### Origens dos dados (`sources`)

O bloco `sources` admite dois modos de entrada, escolhidos por configuração:

- **Um CSV por entidade (padrão):** um caminho de CSV por origem nomeada, por exemplo `"sources": {"stock": "ecommerce_stock.csv", "purchase": "ecommerce_purchase.csv"}`. Cada arquivo já é a origem de suas linhas — não é preciso coluna discriminadora.
- **CSV combinado:** um único CSV cuja coluna 0 designa a origem de cada linha, por exemplo `"sources": {"ecommerce": {"file": "ecommerce_join.csv", "origin_column": true}}`. O importador particiona o arquivo pelos valores distintos dessa coluna; cada valor fica disponível aos mapeamentos como a pseudocoluna `_source`.

O caminho de qualquer origem pode ser sobrescrito em tempo de execução com `--source NOME=CAMINHO` (repetível), sem editar a configuração.

### Download

Executáveis prontos para Windows e Linux — a CLI e a interface gráfica, sem
precisar de Python — acompanham cada versão na
[página de releases](https://github.com/lucasbc92/polyglot-import-csv/releases).
Todo pacote traz o exemplo de e-commerce, o `docker-compose.yml` e um
`README.md` com os primeiros passos.

### Requisitos

- Python 3.9+ (para o *driver* oficial do Cassandra, versões LTS até 3.11 costumam ser mais simples por causa das extensões C; `--dry-run` não abre conexões).

### Instalação

```bash
pip install -e ".[dev]"
```

### Interface gráfica

```bash
pip install -e ".[gui]"
polyglotimportcsv-gui
```

A janela monta o comando, mostra-o antes de executar e transmite a saída da CLI
para um console integrado. O comando exibido é o comando executado — o painel
pode ser colocado em modo de edição para digitá-lo à mão. O painel de opções
tem um controle para cada opção que oferece. Não há controle para o bloco de leitura
nem para o lote de gravação: a CLI os escolhe a cada execução (ver `--chunk-size`
abaixo), por isso o comando não os inclui. Os textos da janela estão em inglês.

O console integrado mostra as cores da CLI: com `FORCE_COLOR` definido, a CLI
escreve sequências ANSI mesmo dentro de um *pipe*. A GUI não oferece `--benchmark`, que continua disponível na CLI. Antes de executar, a GUI valida as duas configurações e os
cabeçalhos dos CSVs com o próprio código da CLI; as leituras de inferência e de
validação rodam na própria CLI. Depois de executar, **Save log…** copia o log
da sessão, e clicar no caminho do log na barra de status abre a pasta
correspondente.

### Uso

```bash
python -m polyglotimportcsv \
  --config data/ecommerce/import_config.json \
  --dbms-config data/ecommerce/dbms_config.json \
  --dry-run
```

O `--dbms-config` é opcional; quando omitido, usa-se `dbms_config.json` ao lado do `--config`. Use `--source NOME=CAMINHO` (repetível) para sobrescrever caminhos de origens individuais sem editar a configuração.

**Exemplo de execução** (um único script; no Windows use [Git Bash](https://git-scm.com/) ou WSL):

```bash
./run_example.sh                  # Docker (se necessário) + clean + dry-run + importação + inspect
./run_example.sh --dry-run        # só validação da configuração e dos dados dos CSVs (sem Docker)
./run_example.sh --fresh-start      # primeiro uso: apaga volumes/imagens, baixa de novo, fluxo padrão
./run_example.sh --clean --dry-run --import --inspect   # equivalente explícito ao padrão
./run_example.sh --config data/ecommerce/import_config_combined.json   # modo CSV combinado
```

Requer Docker para importar/limpar/inspecionar. Use `--fresh-start` para simular o primeiro uso (remove volumes e imagens, `pull`, fluxo padrão). Cada comando aparece como `$ ...` no terminal e em `logs/`.

Opções úteis:

- `--only postgres,redis` — executa só os SGBDs listados. Se nenhum deles estiver configurado, a execução termina com erro.
- `--dry-run` — faz todas as verificações, nos cabeçalhos e nas linhas de dados, e mostra a contagem de linhas por entidade ou partição e por relacionamento, sem conectar a nenhum SGBD e sem gravar nada. Lê os arquivos (as leituras de inferência e de validação) em blocos, então também funciona em arquivos grandes.
- `--chunk-size MB` — memória reservada a cada bloco de leitura, em MB (mínimo 16, máximo 256). As linhas por bloco de cada fonte são calculadas pela largura das suas linhas, medida nas primeiras 1000, de modo que um bloco ocupa cerca desse tanto de memória. Um valor fora da faixa é erro de uso. Sem a opção, o bloco é escolhido a cada execução: o que lê a maior fonte inteira, a menos que o pico de memória previsto passe de um quarto da memória livre; nesse caso, é o maior bloco que cabe (`auto_size.py`). O tamanho escolhido e o motivo aparecem na saída e no log da sessão, por exemplo `Read block: 96 MB (auto: largest source read whole (96.1 MB); 1033 MB free)`.
- `--batch-size N` — linhas por lote de gravação (padrão 2048, mínimo 512, máximo 8192). O lote de uma entidade é o menor entre N e as linhas de um bloco de leitura das suas fontes.
- `--log-level DEBUG|INFO|WARNING|ERROR` — verbosidade do terminal (padrão `INFO`); o arquivo de log de sessão em `logs/` sempre grava `DEBUG`.
- `--show-data` — força a exibição de todos os registros de cada entidade; `--no-data` suprime a exibição por completo. O padrão (sem nenhuma das duas flags) é `--sample`, abaixo.
- `--sample N` — mostra as primeiras N linhas de cada entidade (padrão 50). `--show-data` mostra todas as linhas; `--no-data`, nenhuma. `--sample` não se combina com nenhuma das duas.
- `--benchmark` — grava métricas por fase (`infer`, `validate` e um `write` por SGBD) em `benchmarks/benchmark_<timestamp>.json` e acrescenta `benchmarks/benchmark_history.csv` (implica `--no-data`).
- `--check-dbms` — só verifica se os SGBDs de destino respondem e sai (veja "Verificação dos SGBDs").
- `--rollback` — desfaz a importação interrompida registrada no diário de reversão e sai (veja "Reversão após uma gravação com falha"). Só aceita `--config`, `--dbms-config` e `--log-level`: combinado com qualquer outra opção (`--dry-run`, `--no-rollback`, `--benchmark`, `--check-dbms`, `--only`, `--source`, `--chunk-size`, `--batch-size`, `--show-data`/`--no-data`, `--sample`), é erro de uso.
- `--no-rollback` — grava sem o diário de reversão: uma gravação que falha deixa dados parciais.

### Validação prévia

A validação prévia tem três etapas:

1. **JSON Schema** — `import_config.json` e `dbms_config.json`, cada um contra o seu schema embutido.
2. **Consistência entre os arquivos** — a configuração de importação só referencia SGBDs declarados na configuração de conexão.
3. **Colunas, chaves e dados conferidos contra os CSVs** — primeiro os cabeçalhos, depois os dados, em uma leitura de inferência e uma leitura de validação.

Se qualquer etapa falhar, nada é gravado em nenhum SGBD e o comando termina com código 1.

Uma importação segue esta ordem:

1. As etapas 1 e 2, e então os cabeçalhos de cada fonte. A conferência dos cabeçalhos encontra coluna mapeada, coluna de filtro ou coluna de partição ou agrupamento do Cassandra que não existe; relacionamento do PostgreSQL ou do Neo4j que cita entidade, chave ou propriedade desconhecida; chave estrangeira do PostgreSQL cuja `references_key` não é a chave da sua entidade `to`, pois uma chave estrangeira deve referenciar uma chave primária; entidade do PostgreSQL ou do MongoDB sem coluna `is_key` (a do MongoDB deve ficar no primeiro nível do documento, pois a chave identifica o documento); e colunas aninhadas em um SGBD que aceita só colunas planas. Um `--only` que não cita nenhum SGBD declarado na configuração também é um erro.
2. A verificação dos SGBDs (veja "Verificação dos SGBDs"), que o `--dry-run` pula.
3. A **leitura de inferência**: cada fonte usada pelos SGBDs selecionados é lida em blocos, e o tipo de cada coluna é inferido sobre o arquivo inteiro, não sobre uma amostra. Ela não conecta a nenhum SGBD e guarda na memória só agregados por coluna.
4. A **leitura de validação**: cada fonte é lida de novo, com esses tipos, e cada bloco passa pelo mesmo código que a gravação usa (filtros, conversão de tipos, `each`, montagem das linhas de cada SGBD), com a escrita trocada por conferências. Cada tipo de problema é reportado com a contagem e até 5 exemplos, com arquivo, linha, coluna e valor.
5. A **leitura de gravação**: um SGBD por vez (postgres, mongodb, cassandra, redis, neo4j), em lotes, por meio do seu *sink*, o adaptador de escrita do SGBD. Os relacionamentos do Neo4j são gravados em uma segunda passagem, depois de todos os nós. O resumo compara as linhas gravadas com as contadas na leitura de validação; uma diferença é um aviso, não uma falha, porque o que já foi gravado continua gravado.

A leitura de validação reporta estes problemas:

- valor que não converte para o tipo inferido da coluna, como uma data malformada em uma coluna de datas;
- valor que o `db_type` declarado (PostgreSQL) ou o tipo CQL (Cassandra) recusaria, como texto em `BIGINT`, inteiro fora da faixa, `TIMESTAMP` ou `DATE` inválido ou valor não booleano em `BOOLEAN`;
- inteiro além de 64 bits em coluna gravada no MongoDB ou no Neo4j, que os recusam;
- chave vazia: coluna `is_key` vazia (PostgreSQL, MongoDB, Redis, Neo4j) ou coluna de partição ou agrupamento do Cassandra vazia;
- referência pendente: no PostgreSQL, valor de `foreign_key` sem valor igual de `references_key` entre as linhas gravadas na entidade `to`; no Neo4j, extremidade de relacionamento sem nó na sua entidade.

Um CSV combinado soma dois erros: valor de origem vazio e fonte citada no mapeamento que nunca aparece na coluna de origem (a mensagem lista os valores de origem encontrados).

Não são erros:

- `foreign_key` ou extremidade de relacionamento vazia, que significa ausência de relacionamento;
- número inteiro escrito como `3.0` ou `1e3` em uma coluna de inteiros, que é convertido exatamente para o inteiro;
- chaves repetidas: a última linha vence em todos os SGBDs;
- linhas excluídas por filtros;
- valores de origem do CSV combinado que nenhuma entidade usa, que só aparecem em uma nota, com a contagem de linhas.

Uma entidade com 0 linhas é só um aviso.

### Verificação dos SGBDs

Antes de ler qualquer linha de dados, uma importação real verifica se cada SGBD de destino
(os presentes na configuração de importação, filtrados por `--only`) responde
no seu endereço, e para sem gravar nada se algum não responder. `--check-dbms`
faz só essa verificação e sai, com código 0 quando todos respondem:

```bash
python -m polyglotimportcsv --config data/ecommerce/import_config.json \
  --dbms-config data/ecommerce/dbms_config_windows.json --check-dbms
```

Para cada SGBD fora do ar, a saída mostra como subi-lo, a partir do bloco
opcional `start` daquele SGBD no arquivo de conexão: um comando, para um SGBD
instalado na máquina, ou um serviço do Docker Compose (o caminho do arquivo é
relativo ao arquivo de conexão).

```json
"postgres":  { "connection": { "...": "..." }, "start": { "command": "net start postgresql-x64-16" } },
"cassandra": { "connection": { "...": "..." }, "start": { "compose": { "file": "../../docker-compose.yml", "service": "cassandra" } } }
```

A ferramenta nunca executa esses comandos: copie-os para um terminal (comandos
de serviço costumam exigir um terminal de administrador ou `sudo`). A pasta
`data/ecommerce/` traz três arquivos de conexão com as mesmas conexões e blocos
`start` diferentes: `dbms_config.json` (Docker Compose, o padrão),
`dbms_config_windows.json` e `dbms_config_linux.json`. Os nomes de serviço
variam de uma instalação para outra; ajuste-os à sua. Na interface gráfica, o
botão "Verificar SGBDs" faz a mesma verificação.

### Reversão após uma gravação com falha

Uma importação real registra, antes de cada lote, o que ele vai sobrescrever, em um diário de reversão (escrito antes da ação e forçado ao disco), e também as tabelas, coleções, *keyspaces*, índices e restrições que ela cria. O diário não guarda usuário nem senha.

- Se a gravação falha, ou você pressiona Ctrl+C, a importação desfaz o que gravou, SGBD por SGBD, do mais recente ao mais antigo, e termina com um erro que diz `Rolled back: ...`. Um SGBD que não pôde ser restaurado (por exemplo, porque caiu) aparece como `Still pending`, e o seu diário fica.
- Quando a execução termina, o diário dela é apagado. O `--dry-run` não grava nenhum.
- Enquanto houver um diário pendente, nenhuma nova importação começa: ela para informando a execução, a hora de início, os SGBDs em que gravou e o comando a rodar, `polyglotimportcsv --config <config> --rollback`. O `--rollback` conecta com o `--dbms-config` ou, se omitido, com o arquivo de conexão que a execução interrompida registrou (o padrão ao lado do `--config`, se esse arquivo não existir mais), e se recusa a mexer em qualquer coisa se o servidor for diferente daquele em que a execução gravou. Sai com status 1 enquanto algum SGBD continuar pendente.
- Uma importação em andamento trava o seu diário, que por isso nunca conta como pendente: enquanto ela roda, outra importação para com `Another import is running` (a execução e a hora de início), e o `--rollback` se recusa a mexer em qualquer coisa. Um processo encerrado à força perde a trava, e o seu diário passa a ser pendente.
- Ctrl+C durante a própria reversão deixa o diário pendente; rode `--rollback` de novo. Um Ctrl+C em qualquer outro ponto sai com status 130 e mostra esse comando.
- `--no-rollback` não grava diário e avisa; uma falha deixa então dados parciais.

Os diários ficam em `%LOCALAPPDATA%\polyglotimportcsv\journal` no Windows e em `$XDG_STATE_HOME/polyglotimportcsv/journal` (padrão `~/.local/state/polyglotimportcsv/journal`) nos demais sistemas. Defina `POLYGLOTIMPORTCSV_JOURNAL_DIR` para usar outra pasta. A interface gráfica roda o mesmo comando; o botão de parar encerra o processo e deixa o diário pendente, de modo que a próxima importação mostra o comando `--rollback`.

### Arquitetura

Consulte [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (inglês + PT) para camadas, princípios SOLID e fábricas de *sinks* injetáveis nos testes. O relatório do TCC está em [docs-tcc/](docs-tcc/).

### Layout

| Caminho | Descrição |
|--------|------------|
| `src/polyglotimportcsv/` | CLI, validação, filtros, *runner* |
| `src/polyglotimportcsv/sinks/` | Um `DbmsSink` por SGBD; a porta de escrita é `dbms_sink.py` |
| `src/polyglotimportcsv/importers/` | Funções auxiliares de cada SGBD, usadas pelos *sinks* (conexão, DDL e comandos, montagem das linhas) |
| `src/polyglotimportcsv/schemas/` | JSON Schemas embutidos (`import_config`, `dbms_config`) |
| `data/ecommerce/` | CSVs de exemplo + `import_config.json` + `dbms_config*.json` |
| `tests/` | `pytest` (stubs, sem I/O real) |
| `docs-tcc/` | Relatório TCC I (Markdown + BibTeX); `docs-tcc/scripts/` para PDF/ODT via Pandoc |

### Scripts

- `./run_example.sh` — orquestra Docker, importação, limpeza e inspeção (`--help`).
- `scripts/inspect_persisted_data.py` — comandos `clean` / `inspect` (chamados pelo `run_example.sh`).

**Autocompletar com TAB (Git Bash / bash):** inclua no `~/.bashrc` (use o caminho absoluto do *seu* clone) e abra um terminal novo:

```bash
# Troque pelo caminho onde você clonou o repositório, por exemplo:
#   ~/Documentos/UFSC/TCC1/polyglot-import-csv
source "/caminho/para/polyglot-import-csv/scripts/run_example.completion.bash"
```

Depois, `./run_example.sh --` + TAB sugere flags (`--fresh-start`, `--clean`, `--inspect`, …); `--config` / `--log-file` sugerem caminhos em `data/ecommerce/` e `logs/`.

### Benchmarks

Gere um dataset e-commerce sintético determinístico. `--rows` é o **total de
linhas somando todas as fontes** (dividido ~1:3:2:2 entre stock/purchase/select/
cart com leve jitter seedado), não o número de produtos; a mesma `--seed` reproduz
arquivos byte-idênticos:

    python scripts/generate_benchmark_data.py --rows 100000 --seed 42 \
      --out data/benchmark/generated/100000 --mode both

Um dataset de referência pequeno (1 000 linhas) está versionado em
`data/benchmark/` (ambos os modos) para testes rápidos e CI.

Rode a matriz de benchmark (tamanhos × modos × tamanhos de bloco × repetições) sobre bancos **vivos** —
suba-os antes (`docker compose up --wait` ou `./run_example.sh`). Cada importação é
precedida de uma limpeza, então cada medição é uma carga a frio:

    python scripts/run_benchmarks.py --sizes 1000,10000,100000 \
      --modes multi,combined --repetitions 3

`--chunk-sizes` lista os tamanhos de bloco de leitura a medir, em MB (cada um de 16 a
256). Cada tamanho é mais uma célula da matriz, e é assim que uma campanha compara
memória e tempo entre tamanhos de bloco. O padrão, `auto`, é o bloco que a CLI
escolheria, resolvido uma vez por (volume, modo) no início da matriz, com uma só
leitura da memória livre, e salvo nos metadados (`auto_chunks`), para que todas as
repetições, e um `--resume`, meçam o mesmo bloco; `--auto-chunks-from <JSON de uma
campanha>` reaproveita os blocos de outra campanha, para que a campanha de memória meça
os blocos que a de tempo mediu. `--batch-sizes` lista os lotes de gravação a medir
(padrão `2048`; cada um de 512 a 8192):

    python scripts/run_benchmarks.py --sizes 100000 --modes multi \
      --chunk-sizes 16,64,256 --repetitions 3 --out benchmarks/chunk-sizes

`benchmarks/` (o `--out` padrão) guarda as campanhas do relatório, cujo
`benchmark_results.csv` tem um cabeçalho mais antigo (uma coluna `execution` onde o
cabeçalho novo tem `chunk_mb`), então novas execuções devem passar `--out` com outra
pasta; caso contrário o script para antes de medir qualquer coisa.

Uma queda no meio da matriz não custa as execuções já medidas: elas são gravadas em
`benchmarks/benchmark_checkpoint.json` após cada importação. Rode de novo com os
mesmos flags de eixo mais `--resume` para medir só as células que faltam:

    python scripts/run_benchmarks.py --sizes 1000,10000,100000 \
      --modes multi,combined --repetitions 3 --resume

Três opções a mais medem o diário de reversão (veja "Reversão após uma gravação com falha"):

- `--scenarios initial,repeated` (padrão `initial`): `initial` carrega em SGBDs
  esvaziados; `repeated` carrega os dados uma vez sem diário e depois mede uma segunda
  carga das mesmas chaves com outros valores (o `--seed + 1` sorteia os valores), a
  carga de dados que o SGBD já tem.
- `--rollback on|off|on,off` (padrão `on`): o diário ligado, desligado (a linha de base
  `--no-rollback`) ou os dois como um eixo da matriz.
- `--failure none|middle|end` (padrão `none`): toda importação medida falha de
  propósito, e a execução passa a medir a reversão. `middle` derruba o SGBD do meio da
  ordem de importação (`postgres, mongodb, cassandra, redis, neo4j`) no segundo lote de
  escrita; `end` derruba o último ao fechar. Exige `--rollback on`. A execução guarda as
  métricas, com uma fase `rollback` por SGBD desfeito.

Uma execução com falha precisa que o SGBD derrubado receba um segundo lote de escrita;
por isso as campanhas de falha usam `--sizes 16384,32768,65536,131072,262144` (o
`--sizes` posterior substitui o do protocolo), e um tamanho pequeno demais para isso
interrompe a matriz com um erro. As três vão para os metadados, e o `--resume` só retoma uma matriz com os mesmos
valores. A fase `journal` (o tempo que o diário custa a um SGBD) e a fase `rollback`
saem ao lado de `write`. A campanha de medição (`benchmarks/v5`) é:

    PROTOCOL="--sizes 1024,16384,32768,65536,131072,262144 --modes multi,combined \
      --repetitions 3 --chunk-sizes auto --batch-sizes 2048 --seed 42"
    python scripts/run_benchmarks.py $PROTOCOL --scenarios initial,repeated \
      --rollback on,off --no-trace-memory --out benchmarks/v5/timings
    python scripts/run_benchmarks.py $PROTOCOL --scenarios initial,repeated \
      --rollback on,off \
      --auto-chunks-from benchmarks/v5/timings/benchmark_run_<timestamp>.json \
      --out benchmarks/v5/memory
    python scripts/run_benchmarks.py $PROTOCOL --sizes 16384,32768,65536,131072,262144 \
      --scenarios repeated --rollback on --failure middle --out benchmarks/v5/rollback-middle
    python scripts/run_benchmarks.py $PROTOCOL --sizes 16384,32768,65536,131072,262144 \
      --scenarios repeated --rollback on --failure end --out benchmarks/v5/rollback-end

Uma repetição é uma varredura completa da matriz, não uma rajada de execuções da
mesma célula. Os bancos ficam de pé durante toda a matriz, então as primeiras
medições pagam o aquecimento (JIT da JVM em Cassandra/Neo4j, buffers dos bancos,
page cache do SO); a varredura distribui esse custo pela primeira passada de cada
célula, e a mediana entre as passadas o descarta.

A ferramenta tem uma única estratégia de escrita: conversão de tipos vetorizada
e escritas em lote. A linha de base linha a linha com que o relatório a compara
(`naive`) foi removida na versão 2.0.0; `benchmarks/naive/` e
`benchmarks/timings-naive/` foram medidos antes da remoção; a versão 1.1.0 é a última que a tem.

O Cassandra recebe as escritas em lote com concorrência 64, e um nó ocupado com
*flush* ou *compaction* pode parar de responder por mais que os 10s de timeout
padrão do driver. A sessão usa 30s (`cassandra.connection.request_timeout` no
`dbms_config.json` sobrescreve), e as linhas que um lote reporta como falhas são
reenviadas com backoff — reenviar é seguro porque um `INSERT` no Cassandra é um
upsert pela chave primária. Sem isso, uma resposta lenta derruba a matriz inteira.

Cada execução registra `peak_memory_mb` (pico da importação inteira medido com
`tracemalloc`), que é o que um bloco maior troca por tempo. A mesma opção vale para
uma importação avulsa: `python -m polyglotimportcsv --chunk-size 64`.

O `tracemalloc` instrumenta cada alocação, então infla os segundos registrados em
uma medida que depende de quantas alocações uma execução faz — e os tamanhos de
bloco não alocam da mesma forma (um bloco maior significa menos alocações do pandas,
porém maiores), então o custo não se cancela entre eles. Meça antes de confiar em uma
comparação de tempo:

    python scripts/benchmark_tracemalloc_ab.py --size 10000 \
      --chunk-sizes 16,64,256 --repetitions 3

O script roda a mesma célula com e sem rastreamento, intercalando os dois braços a
cada passada (para que ambos dividam o aquecimento), e imprime o custo por tamanho
de bloco.

Os resultados vão para `benchmarks/`: um `benchmark_run_<timestamp>.json` e um
`benchmark_results.csv` append-only (`timestamp,size,mode,chunk_mb,batch_lines,scenario,rollback,failure,dbms,
entity,phase,rows,median_seconds,rows_per_second,peak_memory_mb,journal_bytes,free_memory_mb`) para os
gráficos do relatório. Os metadados do JSON também registram o commit medido
(`git_commit`, com o sufixo `-dirty` quando `src/` tem mudanças não commitadas).
A coluna `phase` traz `infer` e `validate`, uma vez por importação, e `write`, `journal`
e `rollback`, uma vez por SGBD (as duas últimas só com o diário ligado, e `rollback`
só depois de uma falha). `journal_bytes` é o tamanho do diário da importação (mediana
das repetições; no momento da reversão numa execução que falhou; `0` sem o diário).

### Uso de ferramentas de IA

Este projeto foi desenvolvido com o auxílio do Claude Code (Anthropic), assistente de
IA usado ao longo do trabalho.

### Licença

MIT — ver [LICENSE](LICENSE).
