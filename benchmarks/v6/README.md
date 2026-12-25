# Campaign v6 — DBMS check with login, rollback lock, journal corruption

**Language / Idioma / Língua:** [English](#english) · [Português (BR)](#português-br)

## English

Measured on 2026-12-24 at commit `2d8869c` (branch `sobras-rollback`), with Python
3.14.5 on Windows 11 (8 logical CPUs, 8 GB of memory). The journal read was also
measured at commit `7ff4f55` (`main` before project 6) for comparison. It measures the
overheads that project 6 adds: the DBMS check now logs in after the TCP probe, a
`--rollback` locks every journal it undoes, and reading a journal tells a corrupt
middle record apart from a torn tail.

### Environment

The five DBMS ran in Docker Desktop from `docker-compose.yml` as in v5 (unchanged).
Only PostgreSQL and Neo4j have authentication on there, so only they can refuse a
login. The connection settings are those of the live tests (`DBMS_CONFIG` in
`tests/test_rollback_live.py`).

### Commands

    python scripts/measure_project6.py --check-runs 20
    python scripts/measure_project6.py --boot
    python scripts/measure_project6.py --journal-mb 256 --label branch-runK
    git worktree add --detach <scratch>/main7ff 7ff4f55
    python scripts/measure_project6.py --journal-mb 256 --label 7ff4f55-runK --src <scratch>/main7ff
    python scripts/measure_project6.py --schema-runs 10

The journal runs alternated between the two commits (7ff4f55, branch, 7ff4f55, branch,
7ff4f55, branch: `run0` to `run2`) on the same 256 MB journal file. Each JSON file holds
the raw samples, the host and the commit. In `journal-7ff4f55-run0.json` the commit was
filled in by hand: git refused the scratch worktree in that first run (the field
`commit_note` says so); the script was fixed before the next runs.

### The check: TCP only vs TCP + login

Milliseconds, median (min–max). A DBMS's time runs from the start of the check to the
end of its login, so it includes the TCP phase, which all DBMS share; the check takes
as long as its slowest DBMS.

| Series | Runs | Total | postgres | mongodb | cassandra | redis | neo4j |
|---|---:|---:|---:|---:|---:|---:|---:|
| TCP only (old check) | 20 | 8 (7–17) | 6 | 7 | 7 | 7 | 7 |
| TCP + login, warm process | 20 | 121 (77–280) | 50 | 45 | 121 | 49 | 44 |
| TCP + login, fresh process | 5 | 491 (409–816) | 136 | 491 | 385 | 255 | 81 |
| redis stopped (`down`) | 5 | 2110 (2072–2241) | 2057 | 2044 | 2109 | 2019 | 2041 |
| wrong PostgreSQL and Neo4j password (`refused`) | 5 | 108 (101–113) | 40 | 43 | 107 | 42 | 35 |

"Fresh process" is what each CLI run pays: one new Python process per check, which
also loads the drivers' connection code (the Cassandra driver is imported only inside
the login). Importing `dbms_check` itself took 1747 ms (1116–2393) in those processes;
that import already happened before project 6 (it loads the MongoDB and Neo4j drivers
to parse addresses), so it is not part of the login's cost.

What the numbers say:

- The login adds about 0.1 s to a check in a warm process and about 0.5 s to a CLI
  run's check, against imports that take seconds to minutes (v5). Cassandra is the
  slowest DBMS when warm; MongoDB's first connection is the slowest in a fresh process.
- A stopped DBMS still costs about 2 s: on Windows a refused connection to 127.0.0.1
  takes that long (TCP retries the SYN), and the other DBMS log in after the TCP phase.
  This is the same bound as the old check.
- A refused login is as fast as an accepted one: the server answers right away.

### A booting Cassandra

`docker compose restart cassandra`, then both checks every second until the login
check says `up` (`boot.json`). The TCP probe said `up` from the first sample (0 s),
while the login check said `starting` until 30.25 s: five samples at 0, 6.0, 12.1, 18.2
and 24.2 s, each ending with the driver's `OperationTimedOut` after its 5 s connect
timeout. For half a minute the old check would have let an import start and fail on
Cassandra after writing to the DBMS before it. The live test
`test_a_booting_cassandra_is_starting_until_it_accepts_the_login` saw the same window
(up after 36.7 s, `starting` from 5.1 to 35.4 s).

### Lock and journal read

A journal of 268 444 544 bytes (10 091 records of 1000-row before-images: 500 absent
keys and 500 old rows each). `refs()` read the whole file 10 times per run; seconds,
median (min–max):

| Run | 7ff4f55 | branch |
|---|---:|---:|
| run0 | 4.16 (3.50–5.31) | 4.79 (3.61–5.99) |
| run1 | 4.75 (3.62–7.52) | 4.20 (3.56–5.68) |
| run2 | 4.22 (3.85–4.94) | 4.34 (3.59–5.57) |

The two commits overlap in every run, and which one is faster flips from run to run:
the corruption check adds nothing measurable (it only runs on a record that fails to
load). `try_lock` + the `rolling_back` marker + `release` took 674, 543 and 661 µs
(median of 1000 each; at most 2.2 ms) — a few milliseconds for a `--rollback` over a
handful of journals.

### The schema check

Measured on 2026-12-25 at commit `7ed9318` (`main`), same host. The target schema
check (project 5) reads the catalog of every PostgreSQL and Cassandra table the
import writes that already exists. One import of `data/ecommerce` created the tables;
then 10 real imports repeated the load, each comparing 5 existing tables (4 in
PostgreSQL, 1 in Cassandra) and recording the `schema` phase (`schema.json`). Seconds,
median (min–max):

| Schema check | Whole import |
|---:|---:|
| 0.21 (0.15–0.31) | 3.95 (1.82–5.97) |

About 5% of an import of the store example. The check costs per table, not per row,
so its share shrinks as the data grows. A first series of 5 runs, taken while the
test suite ran on the same computer, gave 0.41 (0.15–0.70) s and was discarded.

### Not measured

The `refused` state of MongoDB, Redis and Cassandra: their containers run without
authentication, so it is covered only by unit tests with the drivers' real exception
types (spec §1).

## Português (BR)

Medida em 24/12/2026 no *commit* `2d8869c` (ramo `sobras-rollback`), com Python 3.14.5
no Windows 11 (8 CPUs lógicas, 8 GB de memória). A leitura do diário também foi medida
no *commit* `7ff4f55` (a `main` antes do projeto 6), para comparar. Ela mede o que o
projeto 6 acrescenta: a verificação dos SGBDs agora faz *login* depois da sondagem
TCP, um `--rollback` trava cada diário que desfaz, e a leitura do diário distingue um
registro corrompido no meio de uma cauda rasgada.

### Ambiente

Os cinco SGBDs rodaram no Docker Desktop a partir do `docker-compose.yml`, como na v5
(sem mudança). Só o PostgreSQL e o Neo4j têm autenticação ligada ali, então só eles
podem recusar um *login*. As configurações de conexão são as dos testes ao vivo
(`DBMS_CONFIG` em `tests/test_rollback_live.py`).

### Comandos

Os mesmos da seção em inglês. As leituras do diário alternaram entre os dois *commits*
(`run0` a `run2`) sobre o mesmo arquivo de 256 MB. Cada JSON guarda as amostras brutas,
a máquina e o *commit*. Em `journal-7ff4f55-run0.json` o *commit* foi preenchido à mão:
o git recusou a *worktree* temporária nessa primeira rodada (o campo `commit_note`
registra isso); o script foi corrigido antes das rodadas seguintes.

### A verificação: só TCP vs TCP + *login*

Milissegundos, mediana (mín–máx). O tempo de um SGBD vai do início da verificação ao
fim do seu *login*, então inclui a fase TCP, comum a todos; a verificação dura o
quanto dura o SGBD mais lento.

| Série | Rodadas | Total | postgres | mongodb | cassandra | redis | neo4j |
|---|---:|---:|---:|---:|---:|---:|---:|
| Só TCP (verificação antiga) | 20 | 8 (7–17) | 6 | 7 | 7 | 7 | 7 |
| TCP + *login*, processo aquecido | 20 | 121 (77–280) | 50 | 45 | 121 | 49 | 44 |
| TCP + *login*, processo novo | 5 | 491 (409–816) | 136 | 491 | 385 | 255 | 81 |
| redis parado (`down`) | 5 | 2110 (2072–2241) | 2057 | 2044 | 2109 | 2019 | 2041 |
| senha errada no PostgreSQL e no Neo4j (`refused`) | 5 | 108 (101–113) | 40 | 43 | 107 | 42 | 35 |

"Processo novo" é o que cada execução da CLI paga: um processo Python novo por
verificação, que também carrega o código de conexão dos *drivers* (o *driver* do
Cassandra só é importado dentro do *login*). Importar o próprio `dbms_check` levou
1747 ms (1116–2393) nesses processos; essa importação já existia antes do projeto 6
(ela carrega os *drivers* do MongoDB e do Neo4j para interpretar endereços), então não
entra no custo do *login*.

O que os números dizem:

- O *login* acrescenta cerca de 0,1 s à verificação num processo aquecido e cerca de
  0,5 s à verificação de uma execução da CLI, diante de importações que levam de
  segundos a minutos (v5). Aquecido, o Cassandra é o SGBD mais lento; num processo
  novo, a primeira conexão do MongoDB é a mais lenta.
- Um SGBD parado continua custando cerca de 2 s: no Windows uma conexão recusada a
  127.0.0.1 demora isso (o TCP repete o SYN), e os outros SGBDs fazem *login* depois da
  fase TCP. É o mesmo limite da verificação antiga.
- Um *login* recusado é tão rápido quanto um aceito: o servidor responde na hora.

### Um Cassandra subindo

`docker compose restart cassandra` e, a cada segundo, as duas verificações até a com
*login* dizer `up` (`boot.json`). A sondagem TCP disse `up` desde a primeira amostra
(0 s), enquanto a verificação com *login* disse `starting` até 30,25 s: cinco amostras,
em 0; 6,0; 12,1; 18,2 e 24,2 s, cada uma terminando com o `OperationTimedOut` do
*driver* depois do seu limite de conexão de 5 s. Por meio minuto a verificação antiga
teria deixado uma importação começar e falhar no Cassandra depois de gravar no SGBD
anterior. O teste ao vivo
`test_a_booting_cassandra_is_starting_until_it_accepts_the_login` viu a mesma janela
(`up` depois de 36,7 s, `starting` de 5,1 a 35,4 s).

### Trava e leitura do diário

Um diário de 268 444 544 bytes (10 091 registros de imagens anteriores de 1000 linhas:
500 chaves ausentes e 500 linhas antigas cada). `refs()` leu o arquivo inteiro 10 vezes
por rodada; segundos, mediana (mín–máx):

| Rodada | 7ff4f55 | ramo |
|---|---:|---:|
| run0 | 4,16 (3,50–5,31) | 4,79 (3,61–5,99) |
| run1 | 4,75 (3,62–7,52) | 4,20 (3,56–5,68) |
| run2 | 4,22 (3,85–4,94) | 4,34 (3,59–5,57) |

Os dois *commits* se sobrepõem em todas as rodadas, e qual é o mais rápido troca de uma
rodada para outra: a checagem de corrupção não acrescenta nada mensurável (ela só roda
num registro que não carrega). `try_lock` + a marca `rolling_back` + `release` levaram
674, 543 e 661 µs (mediana de 1000 cada; no máximo 2,2 ms): poucos milissegundos para
um `--rollback` sobre alguns diários.

### A conferência do esquema

Medida em 25/12/2026 no *commit* `7ed9318` (`main`), na mesma máquina. A conferência
do esquema de destino (projeto 5) lê o catálogo de cada tabela do PostgreSQL e do
Cassandra que a importação grava e que já existe. Uma importação de `data/ecommerce`
criou as tabelas; depois, 10 importações reais repetiram a carga, cada uma conferindo
5 tabelas existentes (4 no PostgreSQL, 1 no Cassandra) e registrando a fase `schema`
(`schema.json`). Segundos, mediana (mín–máx):

| Conferência do esquema | Importação inteira |
|---:|---:|
| 0,21 (0,15–0,31) | 3,95 (1,82–5,97) |

Cerca de 5% de uma importação do exemplo da loja. A conferência custa por tabela, não
por linha, então a sua parte diminui conforme os dados crescem. Uma primeira série de
5 rodadas, feita enquanto a suíte de testes rodava no mesmo computador, deu 0,41
(0,15–0,70) s e foi descartada.

### Não medido

O estado `refused` do MongoDB, do Redis e do Cassandra: os contêineres deles rodam sem
autenticação, então ele é coberto só por testes unitários com as exceções reais dos
*drivers* (spec §1).
