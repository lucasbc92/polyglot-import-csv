# Orders with their items (MongoDB arrays)

**Language / Idioma / Língua:** [English](#english) · [Português (BR)](#português-br)

## English

A CSV exported from a join repeats the order on every item row. This folder loads it into
MongoDB as one document per order, with the items embedded as an array.

| File | Purpose |
|------|---------|
| `itens_pedido.csv` | Six rows, three orders: `1001` has three items in non-consecutive rows, `1002` has two, `1003` has none (its item cells are empty). |
| `import_config.json` | `mongodb.pedidos`: `order_number` is the key; `itens` is written as a list holding one object, the item template. |

Expected documents in the `pedidos` collection:

```json
{"order_number": 1001, "user_id": "u1", "order_date": ...,
 "itens": [{"product_id": "p1", "quantity": 2, "price": 10.5},
           {"product_id": "p2", "quantity": 1, "price": 4.0},
           {"product_id": "p5", "quantity": 1, "price": 7.25}]}
{"order_number": 1002, ..., "itens": [{"product_id": "p3", ...}, {"product_id": "p4", ...}]}
{"order_number": 1003, "user_id": "u3", ..., "itens": []}
```

Check it without writing anything (no DBMS needed):

```bash
python -m polyglotimportcsv --config data/pedidos-itens/import_config.json --dbms-config data/ecommerce/dbms_config.json --dry-run
```

Drop `--dry-run` to import into the MongoDB of `data/ecommerce/dbms_config.json`.

## Português (BR)

Um CSV exportado de uma junção repete o pedido em cada linha de item. Esta pasta o carrega
no MongoDB como um documento por pedido, com os itens embutidos num array.

| Arquivo | Para quê |
|---------|----------|
| `itens_pedido.csv` | Seis linhas, três pedidos: `1001` tem três itens em linhas não consecutivas, `1002` tem dois, `1003` não tem nenhum (as células do item estão vazias). |
| `import_config.json` | `mongodb.pedidos`: `order_number` é a chave; `itens` é escrito como uma lista com um objeto, o modelo do item. |

Documentos esperados na coleção `pedidos`:

```json
{"order_number": 1001, "user_id": "u1", "order_date": ...,
 "itens": [{"product_id": "p1", "quantity": 2, "price": 10.5},
           {"product_id": "p2", "quantity": 1, "price": 4.0},
           {"product_id": "p5", "quantity": 1, "price": 7.25}]}
{"order_number": 1002, ..., "itens": [{"product_id": "p3", ...}, {"product_id": "p4", ...}]}
{"order_number": 1003, "user_id": "u3", ..., "itens": []}
```

Para conferir sem gravar nada (não precisa dos SGBDs):

```bash
python -m polyglotimportcsv --config data/pedidos-itens/import_config.json --dbms-config data/ecommerce/dbms_config.json --dry-run
```

Sem `--dry-run`, a importação grava no MongoDB de `data/ecommerce/dbms_config.json`.
