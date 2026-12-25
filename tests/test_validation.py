"""validate_dbms_entities: per-entity columns, filters, keys, relationships."""

import logging

import pandas as pd
import pytest

from polyglotimportcsv.business_exception import MappingError
from polyglotimportcsv.mapping_resolver import BoundEntity
from polyglotimportcsv.validation import validate_dbms_entities, validate_headers


def _be(name, cfg, columns):
    df = pd.DataFrame({c: ["v"] for c in columns})
    kinds = {c: "string" for c in columns}
    return BoundEntity(name=name, cfg=cfg, df=df, kinds=kinds)


def test_unknown_column_raises():
    be = _be("t", {"columns": {"nope": {}}}, ["a", "_source"])
    with pytest.raises(MappingError, match="unknown column"):
        validate_dbms_entities("redis", {}, {"t": be})


def test_source_pseudo_column_is_valid():
    be = _be(
        "t",
        {"columns": {"a": {"is_key": True}, "_source": {"schema_column": "event_type"}}},
        ["a", "_source"],
    )
    validate_dbms_entities("redis", {}, {"t": be})


def test_nested_columns_rejected_for_flat_dbms():
    be = _be("t", {"columns": {"outer": {"inner": {}}}}, ["inner", "_source"])
    with pytest.raises(MappingError, match="nested"):
        validate_dbms_entities("postgres", {}, {"t": be})


def test_postgres_entity_without_key_is_refused():
    be = _be("products", {"columns": {"a": {}}}, ["a", "_source"])
    with pytest.raises(
        MappingError, match="Entity 'products' in 'postgres' must have at least one is_key column"
    ):
        validate_dbms_entities("postgres", {}, {"products": be})


def test_mongodb_entity_without_key_is_refused():
    be = _be("product_catalog", {"columns": {"a": {}}}, ["a", "_source"])
    with pytest.raises(
        MappingError,
        match="Entity 'product_catalog' in 'mongodb' must have at least one is_key column",
    ):
        validate_dbms_entities("mongodb", {}, {"product_catalog": be})


def test_mongodb_key_inside_a_subdocument_is_refused():
    cfg = {"columns": {"a": {"is_key": True}, "category": {"category_id": {"is_key": True}}}}
    be = _be("product_catalog", cfg, ["a", "category_id", "_source"])
    with pytest.raises(
        MappingError, match="is_key column 'category_id' must be at the top level of the document"
    ):
        validate_dbms_entities("mongodb", {}, {"product_catalog": be})


def test_mongodb_nested_columns_are_fine_beside_a_top_level_key():
    cfg = {"columns": {"a": {"is_key": True}, "category": {"category_id": {}}}}
    be = _be("product_catalog", cfg, ["a", "category_id", "_source"])
    validate_dbms_entities("mongodb", {}, {"product_catalog": be})


def test_filter_on_unknown_column_raises():
    be = _be("t", {"columns": {"a": {}}, "filters": [{"column": "x", "operator": "==", "value": 1}]},
             ["a", "_source"])
    with pytest.raises(MappingError, match="Filter column"):
        validate_dbms_entities("redis", {}, {"t": be})


def test_cassandra_partition_must_exist():
    be = _be("t", {"columns": {"a": {}}, "cassandra_partition": ["missing"]}, ["a", "_source"])
    with pytest.raises(MappingError, match="partition"):
        validate_dbms_entities("cassandra", {}, {"t": be})


def test_postgres_relationship_targets_checked():
    frm = _be("orders", {"columns": {"oid": {"is_key": True}, "product_id": {}}},
              ["oid", "product_id", "_source"])
    to = _be("products", {"columns": {"product_id": {"is_key": True}}}, ["product_id", "_source"])
    bcfg = {"relationships": {"r": {"from": "orders", "to": "products", "foreign_key": "product_id"}}}
    validate_dbms_entities("postgres", bcfg, {"orders": frm, "products": to})
    bad = {"relationships": {"r": {"from": "orders", "to": "products", "foreign_key": "zzz"}}}
    with pytest.raises(MappingError, match="foreign_key"):
        validate_dbms_entities("postgres", bad, {"orders": frm, "products": to})


def _fk_to_email(users_columns):
    """``orders.email -> users.email`` where ``users`` maps ``users_columns``."""
    frm = _be("orders", {"columns": {"oid": {"is_key": True}, "email": {}}},
              ["oid", "email", "_source"])
    to = _be("users", {"columns": users_columns}, ["uid", "email", "_source"])
    rel = {"from": "orders", "to": "users", "foreign_key": "email"}
    return {"relationships": {"r": rel}}, {"orders": frm, "users": to}


@pytest.mark.parametrize("users_columns,actual_key", [
    ({"uid": {"is_key": True}, "email": {}}, "uid"),
    ({"uid": {"is_key": True}, "email": {"is_key": True}}, "uid, email"),  # composite
])
def test_a_postgres_foreign_key_must_reference_the_key_of_the_to_entity(users_columns, actual_key):
    bcfg, bound = _fk_to_email(users_columns)
    with pytest.raises(MappingError) as exc:
        validate_dbms_entities("postgres", bcfg, bound)
    message = str(exc.value)
    for part in ("Relationship 'r'", "references_key 'email'", "entity 'users'",
                 f"(key: {actual_key})"):
        assert part in message


def test_a_postgres_foreign_key_to_the_key_of_the_to_entity_is_valid():
    bcfg, bound = _fk_to_email({"email": {"is_key": True}, "uid": {}})
    validate_dbms_entities("postgres", bcfg, bound)
    # references_key names the target column, which schema_column may rename
    frm = _be("orders", {"columns": {"oid": {"is_key": True}, "user": {}}},
              ["oid", "user", "_source"])
    to = _be("users", {"columns": {"id": {"is_key": True, "schema_column": "uid"}}}, ["id", "_source"])
    rel = {"from": "orders", "to": "users", "foreign_key": "user", "references_key": "uid"}
    validate_dbms_entities("postgres", {"relationships": {"r": rel}}, {"orders": frm, "users": to})


# -- header-level validation shared by the CLI and the GUI ---------------------


def test_validate_headers_rejects_a_foreign_key_to_a_column_that_is_not_the_key():
    cfg = {
        "sources": {"u": "u.csv", "o": "o.csv"},
        "postgres": {
            "entities": {
                "users": {"source": "u", "columns": {"uid": {"is_key": True}, "email": {}}},
                "orders": {"source": "o", "columns": {"oid": {"is_key": True}, "email": {}}},
            },
            "relationships": {
                "r": {"from": "orders", "to": "users", "foreign_key": "email"},
            },
        },
    }
    headers = {"u": ["uid", "email"], "o": ["oid", "email"]}
    with pytest.raises(MappingError, match="not the key of entity 'users'"):
        validate_headers(cfg, headers, (), ["postgres"])


def test_validate_headers_reports_unknown_mapped_column():
    cfg = {"sources": {"s": "s.csv"}, "postgres": {"entities": {"t": {"source": "s", "columns": {"nope": {}}}}}}
    with pytest.raises(MappingError, match="unknown column: nope"):
        validate_headers(cfg, {"s": ["a", "b"]}, (), ["postgres"])


def test_validate_headers_gives_unknown_names_the_combined_header():
    cfg = {"sources": {"e": {"file": "j.csv"}}, "redis": {"entities": {"purchase": {"columns": {"a": {"is_key": True}}}}}}
    validate_headers(cfg, {"e": ["a", "b"]}, ("e",), ["redis"])  # no error


@pytest.mark.parametrize("ename,entity", [
    ("t", {"source": "e"}),
    ("t", {"source": ["stock", "e"]}),
    ("e", {}),  # no source: bound by the entity's own name, here the combined file's
])
def test_validate_headers_rejects_the_declared_name_of_a_combined_file_as_a_source(ename, entity):
    entity = {**entity, "columns": {"a": {"is_key": True}}}
    cfg = {"sources": {"e": {"file": "j.csv"}}, "redis": {"entities": {ename: entity}}}
    with pytest.raises(MappingError) as exc:
        validate_headers(cfg, {"e": ["a", "b"]}, ("e",), ["redis"])
    assert f"Entity '{ename}' (redis): 'e' is the name of a combined CSV" in str(exc.value)
    assert "origin values of that file" in str(exc.value)


def test_validate_headers_accepts_a_declared_plain_source_beside_a_combined_one():
    cfg = {"sources": {"cart": "c.csv", "e": {"file": "j.csv"}}, "redis": {"entities": {
        "c": {"source": "cart", "columns": {"a": {"is_key": True}}},
        "s": {"source": ["stock", "cart"], "columns": {"a": {"is_key": True}}},
    }}}
    validate_headers(cfg, {"cart": ["a"], "e": ["a", "b"]}, ("e",), ["redis"])


def test_validate_headers_without_combined_sources_rejects_unknown_names():
    cfg = {"sources": {"e": "e.csv"}, "redis": {"entities": {"purchase": {"columns": {"a": {"is_key": True}}}}}}
    with pytest.raises(MappingError, match="purchase"):
        validate_headers(cfg, {"e": ["a", "b"]}, (), ["redis"])


def test_validate_headers_unions_every_combined_header_for_unknown_names():
    cfg = {
        "sources": {"A": {"file": "a.csv"}, "B": {"file": "b.csv"}},
        "redis": {"entities": {
            "ea": {"source": "sa", "columns": {"x1": {"is_key": True}}},
            "eb": {"source": "sb", "columns": {"y1": {"is_key": True}}},
        }},
    }
    validate_headers(cfg, {"A": ["x1"], "B": ["y1"]}, ("A", "B"), ["redis"])


def test_validate_headers_expands_auto_mapped_columns_from_the_header():
    cfg = {"sources": {"s": "s.csv"}, "redis": {"entities": {"t": {
        "source": "s", "columns": {"id": {"is_key": True}}, "auto_map": True,
    }}}}
    validate_headers(cfg, {"s": ["id", "name"]}, (), ["redis"])


def test_validate_headers_only_checks_the_requested_dbms():
    cfg = {"sources": {"s": "s.csv"},
           "postgres": {"entities": {"t": {"source": "s", "columns": {"nope": {}}}}},
           "mongodb": {"entities": {"t": {"source": "s", "columns": {"a": {"is_key": True}}}}}}
    validate_headers(cfg, {"s": ["a"]}, (), ["mongodb"])


def test_cassandra_does_not_need_a_key_column():
    cfg = {"columns": {"a": {}}, "cassandra_partition": ["a"]}
    validate_dbms_entities("cassandra", {}, {"t": _be("t", cfg, ["a", "_source"])})


def test_cassandra_entity_needs_a_partition():
    missing = _be("t", {"columns": {"a": {}}}, ["a", "_source"])
    with pytest.raises(MappingError, match="cassandra_partition"):
        validate_dbms_entities("cassandra", {}, {"t": missing})
    empty = _be("t", {"columns": {"a": {}}, "cassandra_partition": []}, ["a", "_source"])
    with pytest.raises(MappingError, match="cassandra_partition"):
        validate_dbms_entities("cassandra", {}, {"t": empty})
    ok = _be("t", {"columns": {"a": {}}, "cassandra_partition": ["a"]}, ["a", "_source"])
    validate_dbms_entities("cassandra", {}, {"t": ok})


def _each(column):
    return [{"column": column, "operator": "each"}]


@pytest.mark.parametrize("end", ["from", "to"])
def test_postgres_relationship_endpoint_cannot_use_each(end):
    frm_cfg = {"columns": {"oid": {"is_key": True}, "product_id": {}}}
    to_cfg = {"columns": {"product_id": {"is_key": True}}}
    (frm_cfg if end == "from" else to_cfg)["filters"] = _each("product_id")
    frm = _be("orders", frm_cfg, ["oid", "product_id", "_source"])
    to = _be("products", to_cfg, ["product_id", "_source"])
    bcfg = {"relationships": {"r": {"from": "orders", "to": "products", "foreign_key": "product_id"}}}
    with pytest.raises(MappingError, match="'each' filter"):
        validate_dbms_entities("postgres", bcfg, {"orders": frm, "products": to})


@pytest.mark.parametrize("end", ["from", "to"])
def test_neo4j_relationship_endpoint_cannot_use_each(end):
    frm_cfg = {"columns": {"user_id": {"is_key": True}, "product_id": {}}}
    to_cfg = {"columns": {"product_id": {"is_key": True}}}
    (frm_cfg if end == "from" else to_cfg)["filters"] = _each("product_id")
    frm = _be("User", frm_cfg, ["user_id", "product_id", "_source"])
    to = _be("Product", to_cfg, ["product_id", "_source"])
    bcfg = {"relationships": {"r": {"from": "User", "to": "Product"}}}
    with pytest.raises(MappingError, match="'each' filter"):
        validate_dbms_entities("neo4j", bcfg, {"User": frm, "Product": to})


def test_neo4j_relationship_needs_both_key_columns_in_the_from_source():
    to = _be("Product", {"columns": {"product_id": {"is_key": True}}}, ["product_id", "_source"])
    bcfg = {"relationships": {"r": {"from": "User", "to": "Product"}}}
    ok = _be("User", {"columns": {"user_id": {"is_key": True}}}, ["user_id", "product_id", "_source"])
    validate_dbms_entities("neo4j", bcfg, {"User": ok, "Product": to})
    no_to_key = _be("User", {"columns": {"user_id": {"is_key": True}}}, ["user_id", "_source"])
    with pytest.raises(MappingError, match="product_id"):
        validate_dbms_entities("neo4j", bcfg, {"User": no_to_key, "Product": to})


def test_neo4j_relationship_resolves_a_csv_column_key_in_the_from_source():
    frm = _be("User", {"columns": {"id": {"is_key": True, "csv_column": "user_id"}}},
              ["user_id", "product_id", "_source"])
    to = _be("Product", {"columns": {"id": {"is_key": True, "csv_column": "product_id"}}},
             ["product_id", "_source"])
    bcfg = {"relationships": {"r": {"from": "User", "to": "Product"}}}
    validate_dbms_entities("neo4j", bcfg, {"User": frm, "Product": to})
    frm_missing = _be("User", {"columns": {"id": {"is_key": True, "csv_column": "user_id"}}},
                      ["user_id", "_source"])
    with pytest.raises(MappingError, match="product_id"):
        validate_dbms_entities("neo4j", bcfg, {"User": frm_missing, "Product": to})


# -- composite keys and key_template ------------------------------------------------


def _one(dbms, name, cfg, columns):
    validate_dbms_entities(dbms, {"entities": {name: cfg}}, {name: _be(name, cfg, columns)})


def test_redis_and_neo4j_accept_composite_key():
    cfg = {"columns": {"rua": {"is_key": True}, "n": {"is_key": True}, "cidade": {}}}
    for dbms in ("redis", "neo4j"):
        _one(dbms, "E", cfg, ["rua", "n", "cidade", "_source"])


def test_redis_and_neo4j_still_need_a_key():
    cfg = {"columns": {"rua": {}}}
    for dbms in ("redis", "neo4j"):
        with pytest.raises(
            MappingError, match=f"Entity 'E' in '{dbms}' must have at least one is_key column"
        ):
            _one(dbms, "E", cfg, ["rua", "_source"])


def test_key_template_only_in_redis():
    cfg = {"key_template": "p:{cpf}", "columns": {"cpf": {"is_key": True}}}
    with pytest.raises(
        MappingError, match="Entity 'P' in 'neo4j': key_template is only valid for Redis entities"
    ):
        _one("neo4j", "P", cfg, ["cpf", "_source"])


def test_key_template_unknown_placeholder():
    cfg = {"key_template": "p:{doc}", "columns": {"doc": {"is_key": True, "schema_column": "cpf"}}}
    with pytest.raises(
        MappingError, match=r"key_template names 'doc', which is not an is_key column \(is_key: cpf\)"
    ):
        _one("redis", "P", cfg, ["doc", "_source"])


def test_key_template_uses_target_name():
    cfg = {"key_template": "p:{cpf}:{cpf}",
           "columns": {"doc": {"is_key": True, "schema_column": "cpf"}}}
    _one("redis", "P", cfg, ["doc", "_source"])


def test_key_template_must_use_every_key():
    cfg = {"key_template": "v:{loja}", "columns": {"loja": {"is_key": True}, "data": {"is_key": True}}}
    with pytest.raises(MappingError, match="key_template must use every is_key column; missing: data"):
        _one("redis", "V", cfg, ["loja", "data", "_source"])


def test_redis_collision_warning(caplog):
    a = {"columns": {"cpf": {"is_key": True}}}
    b = {"columns": {"cpf": {"is_key": True}}}
    cols = ["cpf", "_source"]
    with caplog.at_level(logging.WARNING):
        validate_dbms_entities("redis", {"entities": {"A": a, "B": b}},
                               {"A": _be("A", a, cols), "B": _be("B", b, cols)})
    assert "Redis entities A, B have no key_template" in caplog.text


# -- Redis value_type -----------------------------------------------------------------


def test_value_type_only_in_redis():
    cfg = {"value_type": "hash", "columns": {"cpf": {"is_key": True}, "nome": {}}}
    with pytest.raises(
        MappingError, match="Entity 'P' in 'neo4j': value_type is only valid for Redis entities"
    ):
        _one("neo4j", "P", cfg, ["cpf", "nome", "_source"])


def test_hash_needs_a_non_key_column():
    cfg = {"value_type": "hash", "columns": {"cpf": {"is_key": True}}}
    with pytest.raises(
        MappingError, match="Entity 'P' in 'redis': a hash needs at least one non-key column"
    ):
        _one("redis", "P", cfg, ["cpf", "_source"])


@pytest.mark.parametrize("value_type", ["json", "hash"])
def test_redis_accepts_value_type(value_type):
    cfg = {"value_type": value_type, "columns": {"cpf": {"is_key": True}, "nome": {}}}
    _one("redis", "P", cfg, ["cpf", "nome", "_source"])


def test_json_with_only_key_columns_still_accepted():
    _one("redis", "P", {"value_type": "json", "columns": {"cpf": {"is_key": True}}},
         ["cpf", "_source"])


def test_hash_check_sees_auto_mapped_columns():
    # BoundEntity.cfg holds the expanded columns: auto_map listed only the key.
    from polyglotimportcsv.mapping_resolver import expand_entity_columns
    from polyglotimportcsv.sources import SourceData
    df = pd.DataFrame({"cpf": ["1"], "nome": ["Ana"]})
    src = SourceData(name="p", df=df, kinds={c: "string" for c in df}, file_header=list(df))
    cfg = {"auto_map": True, "value_type": "hash", "columns": {"cpf": {"is_key": True}}}
    cfg = {**cfg, "columns": expand_entity_columns("P", cfg, src)}
    _one("redis", "P", cfg, ["cpf", "nome", "_source"])


def test_no_collision_warning_with_one_entity_or_templates(caplog):
    plain = {"columns": {"cpf": {"is_key": True}}}
    templ = {"key_template": "b:{cpf}", "columns": {"cpf": {"is_key": True}}}
    cols = ["cpf", "_source"]
    with caplog.at_level(logging.WARNING):
        _one("redis", "A", plain, cols)
        validate_dbms_entities("redis", {"entities": {"A": plain, "B": templ}},
                               {"A": _be("A", plain, cols), "B": _be("B", templ, cols)})
    assert "key_template" not in caplog.text


def test_validate_headers_auto_map_with_key_template():
    config = {"sources": {"pessoas": "pessoas.csv"},
              "redis": {"entities": {"pessoa": {
                  "source": "pessoas", "auto_map": True, "key_template": "pessoa:{cpf}",
                  "columns": {"cpf": {"is_key": True}}}}}}
    validate_headers(config, {"pessoas": ["cpf", "nome", "dn", "rua", "n", "cidade"]}, (), ["redis"])


def test_neo4j_relationship_needs_every_part_of_a_composite_key():
    end = _be("Endereco", {"columns": {"rua": {"is_key": True}, "n": {"is_key": True},
                                       "cidade": {"is_key": True}}}, ["rua", "n", "cidade", "_source"])
    pessoa = _be("Pessoa", {"columns": {"cpf": {"is_key": True}}}, ["cpf", "rua", "cidade", "_source"])
    bcfg = {"relationships": {"MORA_EM": {"from": "Pessoa", "to": "Endereco"}}}
    with pytest.raises(MappingError, match="Neo4j relationship 'MORA_EM': key column 'n' of entity "
                                           "'Endereco' not in the source of 'Pessoa'"):
        validate_dbms_entities("neo4j", bcfg, {"Pessoa": pessoa, "Endereco": end})


def test_cassandra_accepts_groups():
    cfg = {"cassandra_partition": ["cpf"],
           "columns": {"cpf": {}, "endereco": {"rua": {}, "n": {}}}}
    validate_dbms_entities("cassandra", {}, {"pessoa": _be("pessoa", cfg, ["cpf", "rua", "n", "_source"])})


@pytest.mark.parametrize("key", ["cassandra_partition", "cassandra_cluster"])
def test_cassandra_key_inside_a_group_is_refused(key):
    cfg = {"cassandra_partition": ["nome"], "columns": {"doc": {"cpf": {}}, "nome": {}}}
    cfg[key] = ["cpf"]
    with pytest.raises(MappingError, match="Cassandra key column 'cpf' of entity 'pessoa' "
                                           "must be a top-level column, not inside a group"):
        validate_dbms_entities("cassandra", {}, {"pessoa": _be("pessoa", cfg, ["cpf", "nome", "_source"])})


@pytest.mark.parametrize("dbms", ["postgres", "redis", "neo4j"])
def test_other_flat_dbms_still_refuse_groups(dbms):
    cfg = {"columns": {"id": {"is_key": True}, "g": {"a": {}}}}
    with pytest.raises(MappingError, match="uses nested columns"):
        validate_dbms_entities(dbms, {}, {"t": _be("t", cfg, ["id", "a", "_source"])})


# -- MongoDB arrays -------------------------------------------------------------------

ARRAY_CFG = {"columns": {"order_number": {"is_key": True}, "user_id": {},
                         "itens": [{"product_id": {}, "quantity": {}}]}}
ARRAY_COLS = ["order_number", "user_id", "product_id", "quantity", "_source"]


def test_mongodb_accepts_an_array():
    _one("mongodb", "O", ARRAY_CFG, ARRAY_COLS)


@pytest.mark.parametrize("dbms", ["postgres", "cassandra", "redis", "neo4j"])
def test_array_refused_outside_mongodb(dbms):
    with pytest.raises(MappingError, match=f"Entity 'O' in '{dbms}' uses an array of "
                       r"subdocuments \('itens'\); only MongoDB supports arrays"):
        _one(dbms, "O", ARRAY_CFG, ARRAY_COLS)


def test_only_one_array_per_entity():
    cfg = {"columns": {**ARRAY_CFG["columns"], "pagamentos": [{"user_id": {}}]}}
    with pytest.raises(MappingError, match=r"more than one array \(itens, pagamentos\)"):
        _one("mongodb", "O", cfg, ARRAY_COLS)


def test_array_must_be_top_level():
    cfg = {"columns": {"order_number": {"is_key": True}, "pedido": {"itens": [{"product_id": {}}]}}}
    with pytest.raises(MappingError, match="array 'pedido.itens' must be a top-level field"):
        _one("mongodb", "O", cfg, ARRAY_COLS)


def test_no_array_inside_items():
    cfg = {"columns": {"order_number": {"is_key": True},
                       "itens": [{"product_id": {}, "sub": [{"quantity": {}}]}]}}
    with pytest.raises(MappingError, match="array 'itens' has an array inside its items"):
        _one("mongodb", "O", cfg, ARRAY_COLS)


def test_key_inside_items_refused():
    cfg = {"columns": {"order_number": {"is_key": True}, "itens": [{"product_id": {"is_key": True}}]}}
    with pytest.raises(MappingError, match="must be at the top level of the document"):
        _one("mongodb", "O", cfg, ARRAY_COLS)


def test_unknown_column_inside_items_refused():
    cfg = {"columns": {"order_number": {"is_key": True}, "itens": [{"nope": {}}]}}
    with pytest.raises(MappingError, match="unknown column: nope"):
        _one("mongodb", "O", cfg, ARRAY_COLS)


def test_parent_field_named_like_the_array_refused():
    cfg = {"columns": {"order_number": {"is_key": True}, "user_id": {"schema_column": "itens"},
                       "itens": [{"product_id": {}}]}}
    with pytest.raises(MappingError, match="field 'user_id' is written as 'itens', the name of "
                       "the array"):
        _one("mongodb", "O", cfg, ARRAY_COLS)
