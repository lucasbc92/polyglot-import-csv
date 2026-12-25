# PICSV sheet example

**Language / Idioma / Língua:** [English](#english) · [Português (BR)](#português-br)

## English

At the start of the project, the advisor sketched on a sheet of paper how one CSV
(`CPF, name, date of birth, street, number, city`) would land in four DBMS. This folder
reproduces that sheet.

| File | Purpose |
|------|---------|
| `pessoas.csv` | Ten people; two pairs share an address. |
| `import_config.json` | The sheet's mappings (below). |

| Sheet | Block of `import_config.json` |
|-------|-------------------------------|
| Redis: key CPF, value "the rest" | `redis.pessoa`: `auto_map` maps every column, `cpf` is the key and `key_template` makes it `pessoa:<cpf>`; the value is a JSON object with every other column. |
| MongoDB: `cpf, nome, endereco: {rua, n, cidade}` | `mongodb.pessoas`, with the `endereco` subdocument. |
| Neo4j: node Pessoa, node Endereço, edge Pessoa→Endereço | `neo4j`: `Pessoa` keyed by `cpf`; `Endereco` keyed by `rua` + `n` + `cidade` (composite key), so people at the same address share one node; `MORA_EM` links them. |
| Cassandra: `cpf, nome`, "column family endereço" | `cassandra.pessoa`, partitioned by `cpf`; the `endereco` group becomes the column `endereco` of the frozen user-defined type `pessoa_endereco (rua text, n bigint, cidade text)`, inside each person's row. |

Check it without writing anything (no DBMS needed):

```bash
python -m polyglotimportcsv --config data/folha-picsv/import_config.json --dbms-config data/ecommerce/dbms_config.json --dry-run
```

Drop `--dry-run` to import into the DBMS of `data/ecommerce/dbms_config.json`.

## Português (BR)

No início do projeto, o orientador desenhou numa folha como um CSV (`CPF, nome, data de
nascimento, rua, número, cidade`) chegaria a quatro SGBDs. Esta pasta reproduz a folha.

| Arquivo | Para quê |
|---------|----------|
| `pessoas.csv` | Dez pessoas; dois pares moram no mesmo endereço. |
| `import_config.json` | Os mapeamentos da folha (abaixo). |

| Folha | Bloco do `import_config.json` |
|-------|-------------------------------|
| Redis: chave CPF, valor "o resto" | `redis.pessoa`: o `auto_map` mapeia todas as colunas, `cpf` é a chave e o `key_template` a transforma em `pessoa:<cpf>`; o valor é um objeto JSON com as demais colunas. |
| MongoDB: `cpf, nome, endereco: {rua, n, cidade}` | `mongodb.pessoas`, com o subdocumento `endereco`. |
| Neo4j: nó Pessoa, nó Endereço, aresta Pessoa→Endereço | `neo4j`: `Pessoa` com chave `cpf`; `Endereco` com chave `rua` + `n` + `cidade` (chave composta), de modo que quem mora no mesmo endereço partilha um único nó; `MORA_EM` liga os dois. |
| Cassandra: `cpf, nome`, "column family endereço" | `cassandra.pessoa`, particionada por `cpf`; o grupo `endereco` vira a coluna `endereco` do tipo definido pelo usuário `frozen` `pessoa_endereco (rua text, n bigint, cidade text)`, dentro da linha de cada pessoa. |

Para conferir sem gravar nada (não precisa dos SGBDs):

```bash
python -m polyglotimportcsv --config data/folha-picsv/import_config.json --dbms-config data/ecommerce/dbms_config.json --dry-run
```

Sem `--dry-run`, a importação grava nos SGBDs de `data/ecommerce/dbms_config.json`.
