# Campaign v5 — rollback journal

**Language / Idioma / Língua:** [English](#english) · [Português (BR)](#português-br)

## English

Measured on 2026-12-06 at commit `4a5c85d` (branch `limitacoes-ferramenta`), with
Python 3.14.5 on Windows 11. It measures the cost of the rollback journal: the same
imports with the journal on and off, as an initial load (empty DBMS) and a repeated
load (the same data already in the DBMS), plus the time to undo a run that fails.

### Environment

The five DBMS ran in Docker Desktop with 3.88 GiB of memory. Cassandra has a 1 GB
heap, MongoDB's WiredTiger cache is capped at 0.5 GB and Neo4j has a 512 MB heap and
a 512 MB page cache (`docker-compose.yml`, commit `4a5c85d`). The host has 8 GB of
memory; the automatic blocks were chosen with 666 MB free.

The two caps on MongoDB and Neo4j are new in this campaign. A first attempt, without
them, froze the host (Windows restarted at 05:24, Kernel-Power 41) after the
DBMS stopped answering; it was discarded, and every number below comes from the
second attempt, run in one go with the caps. Cassandra runs on native protocol v4
(commit `257f9d2`, driver bug PYTHON-1337), while the v3 and v4 campaigns used v5:
compare Cassandra figures only within this campaign.

### Commands

Common axes (`<axes>`): `--sizes 1024,16384,32768,65536 --modes multi,combined
--repetitions 2 --chunk-sizes auto --batch-sizes 2048 --seed 42`.

    python scripts/run_benchmarks.py <axes> --scenarios initial,repeated --rollback on,off --no-trace-memory --out benchmarks/v5/timings
    python scripts/run_benchmarks.py <axes> --scenarios initial,repeated --rollback on,off --auto-chunks-from benchmarks/v5/timings/benchmark_run_20261206_073057.json --out benchmarks/v5/memory
    python scripts/run_benchmarks.py <axes> --sizes 16384,32768,65536 --scenarios repeated --rollback on --failure middle --out benchmarks/v5/rollback-middle
    python scripts/run_benchmarks.py <axes> --sizes 16384,32768,65536 --scenarios repeated --rollback on --failure end --out benchmarks/v5/rollback-end

`run_campaign.ps1` runs the four in sequence, detached, one instance at a time, and
logs to `campaign-status.txt`. The plan asked for six volumes up to 262 144 rows and
3 repetitions; at that size the campaign would take about four days on this host,
so the author cut it to four volumes up to 65 536 rows and 2 repetitions. With 2
repetitions, a "median" is the mean of the two runs.

| Folder | Runs | Started | Ended |
|---|---:|---|---|
| `timings/` | 64 | 05:43 | 07:30 |
| `memory/` | 64 | 07:31 | 11:15 |
| `rollback-middle/` | 12 | 11:15 | 11:53 |
| `rollback-end/` | 12 | 11:53 | 13:26 |

### Verification performed

- Each `benchmark_results.csv` has one `timestamp`, and its row count matches its
  `benchmark_run_*.json` (304 / 304 / 54 / 90).
- No repeated `(size, mode, chunk_mb, batch_lines, scenario, rollback, failure, dbms,
  entity, phase)` key; all 32 cells in `timings/` and `memory/`, all 6 in each
  failure folder.
- `infer` and `validate` read exactly `size` rows in every cell; `chunk_mb` equals
  `auto_chunks` in every row, and the blocks are identical in `timings/` and
  `memory/`.
- `peak_memory_mb` is empty in every `timings/` row and filled in every row of the
  other three folders.
- Row counts are identical between `timings/` and `memory/` for all 304 keys.
- No run failed, no `ERROR` in the logs, and no journal was left pending.

### How to read the phases

The `journal` phase is **part of** the `write` phase of the same DBMS, not an extra
phase: it is the time spent taking each batch's before-image and writing it to the
journal (`stream_runner.py`, `run_stream_import`). A total is `infer` + `validate` +
the `write` of every DBMS; adding `journal` counts it twice. `rollback` is a separate
phase, after the failure.

### Results

**Journal off and on, `timings/` (seconds, sum of phase medians):**

| Rows | mode | load | off | on | change | of which `journal` | journal size (MB) |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 024 | multi | initial | 4.71 | 11.73 | +149% | 2.03 | 0.0 |
| 1 024 | multi | repeated | 4.47 | 7.04 | +58% | 2.06 | 0.4 |
| 1 024 | combined | initial | 5.55 | 6.69 | +21% | 0.88 | 0.0 |
| 1 024 | combined | repeated | 11.70 | 11.55 | −1% | 3.05 | 0.4 |
| 16 384 | multi | initial | 36.97 | 49.94 | +35% | 4.82 | 0.5 |
| 16 384 | multi | repeated | 29.73 | 58.94 | +98% | 28.58 | 6.1 |
| 16 384 | combined | initial | 38.46 | 36.72 | −5% | 3.14 | 0.5 |
| 16 384 | combined | repeated | 33.27 | 62.17 | +87% | 26.22 | 6.2 |
| 32 768 | multi | initial | 54.42 | 63.10 | +16% | 5.00 | 1.4 |
| 32 768 | multi | repeated | 54.61 | 118.55 | +117% | 56.45 | 12.6 |
| 32 768 | combined | initial | 62.48 | 70.87 | +13% | 8.07 | 1.8 |
| 32 768 | combined | repeated | 62.46 | 111.58 | +79% | 51.09 | 13.1 |
| 65 536 | multi | initial | 112.82 | 122.89 | +9% | 11.20 | 4.3 |
| 65 536 | multi | repeated | 106.56 | 215.99 | +103% | 104.01 | 26.8 |
| 65 536 | combined | initial | 119.37 | 136.54 | +14% | 14.40 | 6.0 |
| 65 536 | combined | repeated | 117.45 | 238.30 | +103% | 112.45 | 28.7 |

On an initial load the DBMS hold nothing, so the before-images are almost empty and
the journal adds 9–16% from 32 768 rows on. On a repeated load every key already
exists and its old value has to be read and saved: the time doubles at 65 536 rows.
Cassandra takes most of it: at 65 536 multi repeated, its `journal` is 87.9 s of
104.0 s, and its `write` grows from 56.3 s to 144.8 s. At 1 024 rows the totals are a
few seconds, and the fixed cost of the journal (the run folder and header, one fsync per journal entry)
dominates the change.

**Peak memory, `memory/` (MB, largest phase peak of the cell):**

| Rows | multi initial off / on | multi repeated off / on | combined initial off / on | combined repeated off / on |
|---:|---:|---:|---:|---:|
| 1 024 | 10.4 / 11.1 | 10.4 / 24.7 | 11.0 / 10.8 | 10.8 / 22.2 |
| 16 384 | 58.5 / 57.0 | 55.6 / 78.1 | 71.8 / 71.0 | 72.6 / 90.1 |
| 32 768 | 74.3 / 71.8 | 71.1 / 87.5 | 96.8 / 94.5 | 97.1 / 109.1 |
| 65 536 | 98.0 / 97.8 | 97.8 / 112.3 | 123.3 / 123.3 | 123.4 / 137.1 |

With the journal on, a repeated load holds one batch's before-image at a time:
11–23 MB more than with it off, and that difference does not grow with the volume.
At 65 536 combined the block is 95 MB, limited by the free memory; the other blocks
read the largest source whole (16 MB is the minimum).

**Undo after a failure (seconds; `write` already includes `journal`):**

| Failure | Rows | mode | `write` | of which `journal` | `rollback` | journal size (MB) |
|---|---:|---|---:|---:|---:|---:|
| middle | 16 384 | multi | 12.14 | 2.26 | 9.40 | 3.7 |
| middle | 32 768 | multi | 24.01 | 4.62 | 13.25 | 7.1 |
| middle | 65 536 | multi | 49.29 | 9.20 | 22.51 | 13.8 |
| middle | 65 536 | combined | 49.87 | 9.22 | 23.24 | 14.0 |
| end | 16 384 | multi | 94.54 | 60.41 | 30.11 | 6.1 |
| end | 32 768 | multi | 184.61 | 113.60 | 58.58 | 12.6 |
| end | 65 536 | multi | 372.57 | 230.06 | 121.69 | 26.8 |
| end | 65 536 | combined | 391.03 | 244.62 | 122.58 | 28.7 |

`middle` fails on the second batch of the third DBMS (Cassandra), after its first batch
was written, so PostgreSQL, MongoDB and that one Cassandra batch are undone; `end`
fails when the last DBMS (Neo4j) closes, so all five are undone
(`benchmark_runner.py`, `_failure_plan`). With a failure at the end, the undo time
doubles each time the volume doubles. At 65 536 rows with a failure at the end, Cassandra takes 81.4 s of
the 121.7 s of `rollback` in multi (Neo4j 19.6 s, PostgreSQL 10.0 s, MongoDB 8.7 s,
Redis 2.0 s).

### Real failure: a DBMS container stopped during the load

Run on 2026-12-06, 23:50–23:59, same commit and containers, with
`real-failure/real_failure.py` and `real-failure/real_failure_continue.py`; their
output is in `real-failure/*.out` and the failed import's report in
`real-failure/failed-import.txt`. The plan asked for an import of 262 144 rows; the
first attempt at 65 536 rows was stopped by the host running out of memory during
the seed load, so the check used 32 768 rows. The size does not change what is
checked.

1. All five DBMS were cleaned, 16 384 rows were imported and a hash of each DBMS's
   contents was taken.
2. An import of 32 768 rows (journal on) was started. When the journal held three
   Cassandra batches (PostgreSQL and MongoDB already done), `docker compose stop
   cassandra` stopped the container.
3. The import failed (exit 1): Cassandra could not write 280 rows after 4 attempts.
   The tool undid PostgreSQL and MongoDB at once and reported Cassandra as still
   pending, because it could not connect to undo it. Redis and Neo4j had not been
   written yet. With Cassandra still down, the hashes of the other four matched
   the ones taken before.
4. A new import was refused while Cassandra was down, by the DBMS readiness check.
5. `docker compose start cassandra`; `--check-dbms` answered "up" 14 s later. The
   first `--rollback` then failed (exit 1) with a 5 s connection timeout to
   Cassandra and kept the journal pending, with the command to run again.
   `--check-dbms` only tests that the TCP port accepts a connection, and Docker
   Desktop's port forwarding accepts it while Cassandra is still starting.
6. About a minute later, with every DBMS answering, a new import was refused
   (exit 1) with "An interrupted import is waiting to be rolled back: run
   20261206-235310-604c99, … Roll it back first: … --rollback".
7. `--rollback` (exit 0) restored 6 144 Cassandra records (three batches of 2 048).
   `--check-dbms` exit 0; the hashes of all five DBMS matched the ones taken
   before; no journal was pending; a new import of 16 384 rows finished with exit 0.

## Português (BR)

Medida em 06/12/2026 no *commit* `4a5c85d` (ramo `limitacoes-ferramenta`), com
Python 3.14.5 no Windows 11. Ela mede o custo do diário de reversão: as mesmas
importações com o diário ligado e desligado, numa carga inicial (SGBDs vazios) e numa
carga repetida (os mesmos dados já nos SGBDs), e o tempo de desfazer uma execução que
falha.

### Ambiente

Os cinco SGBDs rodaram no Docker Desktop com 3,88 GiB de memória. O Cassandra tem
*heap* de 1 GB, o cache do WiredTiger do MongoDB está limitado a 0,5 GB e o Neo4j tem
*heap* de 512 MB e *page cache* de 512 MB (`docker-compose.yml`, *commit* `4a5c85d`).
A máquina tem 8 GB de memória; os blocos automáticos foram escolhidos com 666 MB
livres.

Os dois limites, no MongoDB e no Neo4j, são novos nesta campanha. Uma primeira
tentativa, sem eles, travou a máquina (o Windows reiniciou às 05:24, Kernel-Power 41)
depois que os SGBDs pararam de responder; ela foi descartada, e todo número abaixo
vem da segunda tentativa, que correu de uma só vez com os limites. O Cassandra usa o
protocolo nativo v4 (*commit* `257f9d2`, defeito PYTHON-1337 do *driver*), e as
campanhas v3 e v4 usaram o v5: compare os números do Cassandra só dentro desta
campanha.

### Comandos

Eixos comuns (`<eixos>`): `--sizes 1024,16384,32768,65536 --modes multi,combined
--repetitions 2 --chunk-sizes auto --batch-sizes 2048 --seed 42`.

    python scripts/run_benchmarks.py <eixos> --scenarios initial,repeated --rollback on,off --no-trace-memory --out benchmarks/v5/timings
    python scripts/run_benchmarks.py <eixos> --scenarios initial,repeated --rollback on,off --auto-chunks-from benchmarks/v5/timings/benchmark_run_20261206_073057.json --out benchmarks/v5/memory
    python scripts/run_benchmarks.py <eixos> --sizes 16384,32768,65536 --scenarios repeated --rollback on --failure middle --out benchmarks/v5/rollback-middle
    python scripts/run_benchmarks.py <eixos> --sizes 16384,32768,65536 --scenarios repeated --rollback on --failure end --out benchmarks/v5/rollback-end

O `run_campaign.ps1` roda as quatro em sequência, destacado do terminal, uma
instância por vez, e registra o andamento em `campaign-status.txt`. O plano previa
seis volumes até 262 144 linhas e 3 repetições; nesse tamanho a campanha levaria
cerca de quatro dias nesta máquina, e o autor a reduziu a quatro volumes até 65 536
linhas e 2 repetições. Com 2 repetições, a "mediana" é a média das duas execuções.

| Pasta | Execuções | Início | Fim |
|---|---:|---|---|
| `timings/` | 64 | 05:43 | 07:30 |
| `memory/` | 64 | 07:31 | 11:15 |
| `rollback-middle/` | 12 | 11:15 | 11:53 |
| `rollback-end/` | 12 | 11:53 | 13:26 |

### Verificação realizada

- Cada `benchmark_results.csv` tem um só `timestamp`, e o número de linhas bate com o
  do seu `benchmark_run_*.json` (304 / 304 / 54 / 90).
- Nenhuma chave `(size, mode, chunk_mb, batch_lines, scenario, rollback, failure,
  dbms, entity, phase)` repetida; as 32 células em `timings/` e `memory/`, as 6 em
  cada pasta de falha.
- `infer` e `validate` leram exatamente `size` linhas em todas as células; `chunk_mb`
  é igual a `auto_chunks` em todas as linhas, e os blocos são idênticos em `timings/`
  e `memory/`.
- `peak_memory_mb` vazio em todas as linhas de `timings/` e preenchido em todas as
  linhas das outras três pastas.
- Contagens de linhas idênticas entre `timings/` e `memory/` nas 304 chaves.
- Nenhuma execução falhou, nenhum `ERROR` nos logs, e nenhum diário ficou pendente.

### Como ler as fases

A fase `journal` é **parte** da fase `write` do mesmo SGBD, e não uma fase a mais: é
o tempo de tirar a imagem anterior de cada lote e gravá-la no diário
(`stream_runner.py`, `run_stream_import`). Um total é `infer` + `validate` + a `write`
de cada SGBD; somar a `journal` a conta duas vezes. `rollback` é uma fase à parte,
depois da falha.

### Resultados

**Diário desligado e ligado, `timings/` (segundos, soma das medianas das fases):**

| Linhas | modo | carga | desligado | ligado | variação | dos quais `journal` | diário (MB) |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 024 | multi | inicial | 4,71 | 11,73 | +149% | 2,03 | 0,0 |
| 1 024 | multi | repetida | 4,47 | 7,04 | +58% | 2,06 | 0,4 |
| 1 024 | combined | inicial | 5,55 | 6,69 | +21% | 0,88 | 0,0 |
| 1 024 | combined | repetida | 11,70 | 11,55 | −1% | 3,05 | 0,4 |
| 16 384 | multi | inicial | 36,97 | 49,94 | +35% | 4,82 | 0,5 |
| 16 384 | multi | repetida | 29,73 | 58,94 | +98% | 28,58 | 6,1 |
| 16 384 | combined | inicial | 38,46 | 36,72 | −5% | 3,14 | 0,5 |
| 16 384 | combined | repetida | 33,27 | 62,17 | +87% | 26,22 | 6,2 |
| 32 768 | multi | inicial | 54,42 | 63,10 | +16% | 5,00 | 1,4 |
| 32 768 | multi | repetida | 54,61 | 118,55 | +117% | 56,45 | 12,6 |
| 32 768 | combined | inicial | 62,48 | 70,87 | +13% | 8,07 | 1,8 |
| 32 768 | combined | repetida | 62,46 | 111,58 | +79% | 51,09 | 13,1 |
| 65 536 | multi | inicial | 112,82 | 122,89 | +9% | 11,20 | 4,3 |
| 65 536 | multi | repetida | 106,56 | 215,99 | +103% | 104,01 | 26,8 |
| 65 536 | combined | inicial | 119,37 | 136,54 | +14% | 14,40 | 6,0 |
| 65 536 | combined | repetida | 117,45 | 238,30 | +103% | 112,45 | 28,7 |

Numa carga inicial os SGBDs não têm nada, então as imagens anteriores saem quase
vazias e o diário acrescenta de 9% a 16% a partir de 32 768 linhas. Numa carga
repetida toda chave já existe e o valor antigo precisa ser lido e guardado: o tempo
dobra em 65 536 linhas. O Cassandra responde pela maior parte: em 65 536 multi
repetida, a `journal` dele é 87,9 s dos 104,0 s, e a `write` dele cresce de 56,3 s
para 144,8 s. Em 1 024 linhas os totais são de poucos segundos, e o custo fixo do
diário (a pasta da execução e o cabeçalho, um fsync por entrada do diário) domina a variação.

**Pico de memória, `memory/` (MB, maior pico de fase da célula):**

| Linhas | multi inicial desl. / lig. | multi repetida desl. / lig. | combined inicial desl. / lig. | combined repetida desl. / lig. |
|---:|---:|---:|---:|---:|
| 1 024 | 10,4 / 11,1 | 10,4 / 24,7 | 11,0 / 10,8 | 10,8 / 22,2 |
| 16 384 | 58,5 / 57,0 | 55,6 / 78,1 | 71,8 / 71,0 | 72,6 / 90,1 |
| 32 768 | 74,3 / 71,8 | 71,1 / 87,5 | 96,8 / 94,5 | 97,1 / 109,1 |
| 65 536 | 98,0 / 97,8 | 97,8 / 112,3 | 123,3 / 123,3 | 123,4 / 137,1 |

Com o diário ligado, uma carga repetida guarda a imagem anterior de um lote por vez:
de 11 a 23 MB a mais do que com ele desligado, e essa diferença não cresce com o
volume. Em 65 536 combined o bloco é de 95 MB, limitado pela memória livre; os demais
blocos leem a maior fonte inteira (16 MB é o mínimo).

**Desfazer depois de uma falha (segundos; a `write` já inclui a `journal`):**

| Falha | Linhas | modo | `write` | dos quais `journal` | `rollback` | diário (MB) |
|---|---:|---|---:|---:|---:|---:|
| meio | 16 384 | multi | 12,14 | 2,26 | 9,40 | 3,7 |
| meio | 32 768 | multi | 24,01 | 4,62 | 13,25 | 7,1 |
| meio | 65 536 | multi | 49,29 | 9,20 | 22,51 | 13,8 |
| meio | 65 536 | combined | 49,87 | 9,22 | 23,24 | 14,0 |
| fim | 16 384 | multi | 94,54 | 60,41 | 30,11 | 6,1 |
| fim | 32 768 | multi | 184,61 | 113,60 | 58,58 | 12,6 |
| fim | 65 536 | multi | 372,57 | 230,06 | 121,69 | 26,8 |
| fim | 65 536 | combined | 391,03 | 244,62 | 122,58 | 28,7 |

`middle` falha no segundo lote do terceiro SGBD (o Cassandra), depois de gravado o
primeiro, então PostgreSQL, MongoDB e esse lote do Cassandra são desfeitos; `end`
falha no fechamento do último SGBD (o Neo4j), então os cinco são desfeitos
(`benchmark_runner.py`, `_failure_plan`). Com a falha no fim, o tempo de desfazer
dobra a cada vez que o volume dobra. Em 65 536 linhas com falha no fim, o Cassandra
leva 81,4 s dos 121,7 s de `rollback` no multi (Neo4j 19,6 s, PostgreSQL 10,0 s,
MongoDB 8,7 s, Redis 2,0 s).

### Falha real: contêiner de um SGBD parado durante a carga

Executado em 06/12/2026, 23h50–23h59, no mesmo commit e com os mesmos contêineres,
com `real-failure/real_failure.py` e `real-failure/real_failure_continue.py`; a
saída está em `real-failure/*.out` e o relatório da importação que falhou em
`real-failure/failed-import.txt`. O plano pedia uma importação de 262 144 linhas; a
primeira tentativa, com 65 536 linhas, foi interrompida por falta de memória no
computador durante a carga inicial, então a verificação usou 32 768 linhas. O
tamanho não muda o que é verificado.

1. Os cinco SGBDs foram limpos, 16 384 linhas foram importadas e foi calculado um
   hash do conteúdo de cada SGBD.
2. Começou uma importação de 32 768 linhas (diário ligado). Quando o diário tinha
   três lotes do Cassandra (PostgreSQL e MongoDB já concluídos), `docker compose
   stop cassandra` parou o contêiner.
3. A importação falhou (exit 1): o Cassandra não gravou 280 linhas depois de 4
   tentativas. A ferramenta desfez o PostgreSQL e o MongoDB na hora e informou que o
   Cassandra continuava pendente, porque não conseguiu conectar para desfazê-lo. O
   Redis e o Neo4j ainda não tinham recebido dados. Com o Cassandra ainda parado, os
   hashes dos outros quatro eram iguais aos de antes.
4. Uma nova importação foi recusada enquanto o Cassandra estava parado, pela
   verificação de prontidão dos SGBDs.
5. `docker compose start cassandra`; o `--check-dbms` respondeu "up" 14 s depois. O
   primeiro `--rollback` falhou (exit 1) por tempo esgotado (5 s) na conexão com o
   Cassandra e manteve o diário pendente, com o comando para tentar de novo. O
   `--check-dbms` só testa se a porta TCP aceita conexão, e o encaminhamento de
   portas do Docker Desktop aceita enquanto o Cassandra ainda está subindo.
6. Cerca de um minuto depois, com todos os SGBDs respondendo, uma nova importação foi
   recusada (exit 1) com "An interrupted import is waiting to be rolled back: run
   20261206-235310-604c99, … Roll it back first: … --rollback".
7. O `--rollback` (exit 0) restaurou 6 144 registros do Cassandra (três lotes de
   2 048). `--check-dbms` exit 0; os hashes dos cinco SGBDs eram iguais aos de antes;
   nenhum diário pendente; uma nova importação de 16 384 linhas terminou com exit 0.
