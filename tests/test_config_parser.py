"""Config loading and JSON Schema validation (split import / DBMS configs)."""

import json
from pathlib import Path

import pytest

from polyglotimportcsv.business_exception import BusinessException, ConfigError
from polyglotimportcsv.config_parser import (
    expand_env,
    load_config,
    load_dbms_config,
    merge_configs,
    resolve_dbms_config_path,
    validate_import_config_schema,
    validate_dbms_config,
)


def test_import_schema_rejects_unknown_top_level_key():
    data = {"sources": {"s": "s.csv"}, "not_a_dbms": {}}
    with pytest.raises(BusinessException):
        validate_import_config_schema(data)


def test_import_schema_rejects_connection_block():
    # Connection settings belong in the DBMS config, not the import config.
    data = {
        "sources": {"s": "s.csv"},
        "mongodb": {
            "connection": {"uri": "mongodb://localhost", "database": "db"},
            "entities": {"doc": {"columns": {"a": {}}}},
        },
    }
    with pytest.raises(BusinessException):
        validate_import_config_schema(data)


def _redis_entity(**extra):
    return {"sources": {"s": "s.csv"},
            "redis": {"entities": {"x": {"columns": {"k": {"is_key": True}, "v": {}}, **extra}}}}


def test_import_schema_accepts_value_type_hash():
    validate_import_config_schema(_redis_entity(value_type="hash"))


def test_import_schema_rejects_unknown_value_type():
    with pytest.raises(BusinessException):
        validate_import_config_schema(_redis_entity(value_type="xml"))


def _mongo_entity(columns):
    return {"sources": {"s": "s.csv"}, "mongodb": {"entities": {"o": {"columns": columns}}}}


def test_import_schema_accepts_an_array_of_one_template():
    validate_import_config_schema(_mongo_entity({"k": {"is_key": True}, "itens": [{"p": {}}]}))


@pytest.mark.parametrize("bad", [[], [{"p": {}}, {"q": {}}], [{}], ["p"]])
def test_import_schema_rejects_other_lists(bad):
    with pytest.raises(BusinessException):
        validate_import_config_schema(_mongo_entity({"k": {"is_key": True}, "itens": bad}))


def test_import_schema_rejects_invalid_csv_column_type():
    data = {
        "sources": {"s": "s.csv"},
        "redis": {
            "entities": {
                "x": {
                    "columns": {"k": {"csv_column": -1, "is_key": True}},
                    "filters": [],
                }
            }
        },
    }
    with pytest.raises(BusinessException):
        validate_import_config_schema(data)


def test_import_schema_accepts_nested_columns_mongodb():
    data = {
        "sources": {"s": "s.csv"},
        "mongodb": {
            "entities": {
                "doc": {
                    "columns": {
                        "a": {},
                        "sub": {"b": {}},
                    },
                    "filters": [],
                }
            },
        },
    }
    validate_import_config_schema(data)


def _postgres_column(spec):
    return {
        "sources": {"s": "s.csv"},
        "postgres": {"entities": {"t": {"source": "s", "columns": {"id": spec}}}},
    }


def test_schema_error_points_at_the_wrong_field_of_a_column():
    # A column is either a leaf spec or a MongoDB subdocument (oneOf). A bad
    # is_key must be reported on is_key, not on a sibling the subdocument
    # reading happens to reject too.
    data = _postgres_column({"is_key": "sim", "db_type": "BIGINT"})
    with pytest.raises(ConfigError) as caught:
        validate_import_config_schema(data)
    message = str(caught.value)
    assert "$.postgres.entities.t.columns.id.is_key" in message
    assert "'sim' is not of type 'boolean'" in message


def test_schema_error_points_at_an_unknown_column_key():
    data = _postgres_column({"is_kye": True, "db_type": "BIGINT"})
    with pytest.raises(ConfigError) as caught:
        validate_import_config_schema(data)
    message = str(caught.value)
    assert "$.postgres.entities.t.columns.id" in message
    assert "'is_kye' was unexpected" in message


def test_schema_error_inside_a_mongodb_subdocument_keeps_its_path():
    data = {
        "sources": {"s": "s.csv"},
        "mongodb": {
            "entities": {
                "doc": {
                    "source": "s",
                    "columns": {"sub": {"b": {"is_key": "sim"}, "c": {}}},
                }
            }
        },
    }
    with pytest.raises(ConfigError) as caught:
        validate_import_config_schema(data)
    message = str(caught.value)
    assert "$.mongodb.entities.doc.columns.sub.b.is_key" in message
    assert "'sim' is not of type 'boolean'" in message


def test_schema_error_keeps_the_oneof_message_when_no_form_stands_out():
    # A source is a path or an object; a number is neither, and saying only
    # "not of type 'string'" would hide the object form (Figura 15 do relatório).
    data = {"sources": {"stock": 12345}}
    with pytest.raises(ConfigError) as caught:
        validate_import_config_schema(data)
    message = str(caught.value)
    assert "$.sources.stock" in message
    assert "12345 is not valid under any of the given schemas" in message


def test_dbms_schema_rejects_entities_block():
    # Mapping (entities) belongs in the import config, not the DBMS config.
    data = {
        "postgres": {"connection": {"host": "x"}, "entities": {}},
    }
    with pytest.raises(BusinessException):
        validate_dbms_config(data)


def test_merge_requires_dbms_in_dbms_config():
    import_cfg = {
        "sources": {"s": "s.csv"},
        "redis": {"entities": {"x": {"columns": {"k": {}}}}},
    }
    dbms_cfg = {"sources": {"s": "s.csv"}, "postgres": {"connection": {}}}
    with pytest.raises(BusinessException, match="not declared in the DBMS config"):
        merge_configs(import_cfg, dbms_cfg)


def test_load_config_rejects_missing_file():
    missing = Path(__file__).resolve().parents[1] / "data" / "nonexistent_config.json"
    with pytest.raises(BusinessException):
        load_config(missing)


def test_load_dbms_config_hints_at_the_1_1_0_rename(tmp_path):
    (tmp_path / "sgbd_config.json").write_text("{}", encoding="utf-8")
    missing = tmp_path / "dbms_config.json"
    with pytest.raises(ConfigError, match=r"sgbd_config\.json was renamed to dbms_config\.json in 1\.1\.0"):
        load_dbms_config(missing)


def test_load_dbms_config_missing_without_legacy_file_has_no_hint(tmp_path):
    missing = tmp_path / "dbms_config.json"
    with pytest.raises(ConfigError, match="not found") as excinfo:
        load_dbms_config(missing)
    assert "sgbd_config.json" not in str(excinfo.value)


def test_import_schema_rejects_version_field():
    data = {"sources": {"s": "s.csv"}}
    validate_import_config_schema(data)  # baseline OK
    with pytest.raises(BusinessException):
        validate_import_config_schema({"version": 1, "sources": {"s": "s.csv"}})


def test_import_schema_requires_sources():
    with pytest.raises(BusinessException):
        validate_import_config_schema({"redis": {"entities": {"x": {}}}})


def test_merge_injects_connection_and_schema_and_sources():
    import_cfg = {
        "sources": {"t": "t.csv"},
        "postgres": {"entities": {"t": {"columns": {"id": {"is_key": True}}}}},
    }
    dbms_cfg = {"postgres": {"connection": {"host": "db"}, "schema": "shop"}}
    merged = merge_configs(import_cfg, dbms_cfg)
    assert merged["sources"] == {"t": "t.csv"}
    assert "version" not in merged
    assert merged["postgres"]["connection"] == {"host": "db"}
    assert merged["postgres"]["schema"] == "shop"


def test_load_config_accepts_ecommerce_fixture():
    root = Path(__file__).resolve().parents[1]
    cfg = root / "data" / "ecommerce" / "import_config.json"
    data = load_config(cfg)
    assert "sources" in data and "version" not in data
    assert "postgres" in data
    assert data["postgres"]["connection"]["database"] == "ecommerce"


ECOMMERCE = Path(__file__).resolve().parents[1] / "data" / "ecommerce"
DBMS_NAMES = ("postgres", "mongodb", "cassandra", "redis", "neo4j")


def _postgres_with(start):
    return {"version": 1, "postgres": {"connection": {"host": "h"}, "start": start}}


@pytest.mark.parametrize("start", [
    {"command": "net start postgresql-x64-16"},
    {"compose": {"file": "../../docker-compose.yml", "service": "postgres"}},
])
def test_dbms_schema_accepts_each_start_form(start):
    validate_dbms_config(_postgres_with(start))


@pytest.mark.parametrize("start", [
    {"command": "x", "compose": {"file": "f", "service": "s"}},  # both forms
    {"command": ""},
    {"command": "x", "sudo": True},
    {"compose": {"file": "f"}},
    {"compose": {"file": "f", "service": "s", "profile": "p"}},
    {},
])
def test_dbms_schema_rejects_a_malformed_start(start):
    with pytest.raises(BusinessException):
        validate_dbms_config(_postgres_with(start))


@pytest.mark.parametrize("name", [
    "dbms_config.json", "dbms_config_windows.json", "dbms_config_linux.json",
])
def test_example_dbms_configs_are_valid_and_declare_start_everywhere(name):
    cfg = load_dbms_config(ECOMMERCE / name)
    for dbms in DBMS_NAMES:
        assert "start" in cfg[dbms], (name, dbms)


def test_example_dbms_configs_share_the_same_connections():
    base = load_dbms_config(ECOMMERCE / "dbms_config.json")
    for name in ("dbms_config_windows.json", "dbms_config_linux.json"):
        other = load_dbms_config(ECOMMERCE / name)
        for dbms in DBMS_NAMES:
            assert other[dbms]["connection"] == base[dbms]["connection"], (name, dbms)
        assert other["postgres"]["schema"] == base["postgres"]["schema"]


def test_example_compose_references_point_at_the_repository_compose_file():
    for name in ("dbms_config.json", "dbms_config_windows.json"):
        cfg = load_dbms_config(ECOMMERCE / name)
        for dbms in DBMS_NAMES:
            compose = cfg[dbms]["start"].get("compose")
            if compose:
                assert (ECOMMERCE / compose["file"]).resolve().is_file(), (name, dbms)


def test_merge_does_not_carry_start_into_the_import_structure():
    import_cfg = {"sources": {"s": "s.csv"}, "postgres": {"entities": {}}}
    dbms_cfg = {"version": 1, "postgres": {"connection": {"host": "h"},
                                           "start": {"command": "x"}}}
    merged = merge_configs(import_cfg, dbms_cfg)
    assert "start" not in merged["postgres"]
    assert merged["postgres"]["connection"] == {"host": "h"}


def test_resolve_dbms_config_path_defaults_next_to_the_import_config(tmp_path):
    cfg = tmp_path / "import_config.json"
    assert resolve_dbms_config_path(cfg) == tmp_path / "dbms_config.json"
    assert resolve_dbms_config_path(cfg, "other.json") == Path("other.json")


_ALL_DBMS = ["postgres", "mongodb", "cassandra", "redis", "neo4j"]


@pytest.mark.parametrize("dbms", _ALL_DBMS)
def test_dbms_schema_requires_connection(dbms):
    # A declared DBMS must say how to reach it; an empty block used to pass and
    # fall back to silent defaults (e.g. MongoDB database "test").
    with pytest.raises(ConfigError):
        validate_dbms_config({"version": 1, dbms: {}})


@pytest.mark.parametrize("dbms", _ALL_DBMS)
def test_dbms_schema_start_alone_is_not_enough(dbms):
    with pytest.raises(ConfigError):
        validate_dbms_config({"version": 1, dbms: {"start": {"command": "x"}}})


@pytest.mark.parametrize("dbms", ["postgres", "redis"])
def test_dbms_schema_accepts_empty_connection_when_every_field_has_a_default(dbms):
    validate_dbms_config({"version": 1, dbms: {"connection": {}}})


def _each_config(suffix):
    return {
        "sources": {"s": "s.csv"},
        "mongodb": {"entities": {"orders": {
            "columns": {"a": {}},
            "filters": [{"column": "state", "operator": "each", "target_suffix": suffix}],
        }}},
    }


@pytest.mark.parametrize("suffix", ["r", "r_{value}_{value}", "", "state-{value}", "{VALUE}"])
def test_import_schema_rejects_a_target_suffix_that_is_not_a_template(suffix):
    with pytest.raises(BusinessException):
        validate_import_config_schema(_each_config(suffix))


@pytest.mark.parametrize("suffix", ["{value}", "state_{value}", "r_{value}_x"])
def test_import_schema_accepts_a_target_suffix_template(suffix):
    validate_import_config_schema(_each_config(suffix))


def test_import_schema_error_names_the_field_it_refuses():
    with pytest.raises(BusinessException) as err:
        validate_import_config_schema(_each_config("r"))
    assert "$.mongodb.entities.orders.filters[0].target_suffix" in str(err.value)


def test_dbms_schema_error_names_the_field_it_refuses():
    with pytest.raises(BusinessException) as err:
        validate_dbms_config({"version": 1, "postgres": {"connection": {"port": "x"}}})
    assert "$.postgres.connection.port" in str(err.value)


def _redis_with_template(template):
    return {
        "sources": {"pessoas": "pessoas.csv"},
        "redis": {"entities": {"pessoa": {
            "source": "pessoas", "key_template": template,
            "columns": {"cpf": {"is_key": True}},
        }}},
    }


def test_import_schema_accepts_key_template():
    validate_import_config_schema(_redis_with_template("pessoa:{cpf}"))


@pytest.mark.parametrize("template", ["p:{c-f}", "p:{", "p:}", ""])
def test_import_schema_rejects_malformed_key_template(template):
    with pytest.raises(BusinessException):
        validate_import_config_schema(_redis_with_template(template))


# --- ${VAR} in the DBMS config (robustness, project 5) ---

def test_expand_env_replaces_a_reference_anywhere_in_a_value():
    data = {"mongodb": {"connection": {"uri": "mongodb://app:${MP}@h:27017"}}}
    assert expand_env(data, {"MP": "s3"}) == {"mongodb": {"connection": {"uri": "mongodb://app:s3@h:27017"}}}


def test_expand_env_reaches_list_items_and_leaves_numbers_and_keys():
    data = {"cassandra": {"connection": {"hosts": ["${H}"], "port": 9042}}, "${K}": "x"}
    assert expand_env(data, {"H": "10.0.0.1", "K": "no"}) == {
        "cassandra": {"connection": {"hosts": ["10.0.0.1"], "port": 9042}}, "${K}": "x"}


def test_expand_env_double_dollar_writes_a_literal_reference():
    assert expand_env({"p": "a$${X}b$c"}, {}) == {"p": "a${X}b$c"}


def test_expand_env_empty_value_is_a_value():
    assert expand_env({"p": "${E}"}, {"E": ""}) == {"p": ""}


def test_expand_env_unset_variable_names_it_and_where():
    with pytest.raises(ConfigError, match=r"^Environment variable PG_PASSWORD is not set "
                       r"\(used in postgres\.connection\.password\)\.$"):
        expand_env({"postgres": {"connection": {"password": "${PG_PASSWORD}"}}}, {})


def test_expand_env_names_list_items_by_index():
    with pytest.raises(ConfigError, match=r"used in cassandra\.connection\.hosts\[1\]"):
        expand_env({"cassandra": {"connection": {"hosts": ["a", "${H}"]}}}, {})


@pytest.mark.parametrize("text", ["${PG PASSWORD}", "${1X}", "${X", "${}"])
def test_expand_env_malformed_reference_is_refused(text):
    with pytest.raises(ConfigError, match=r"postgres\.connection\.password") as e:
        expand_env({"postgres": {"connection": {"password": text}}}, {"X": "secret-value"})
    assert "secret-value" not in str(e.value)


def test_load_dbms_config_expands_before_the_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("PIC_T_PW", "pw1")
    p = tmp_path / "dbms_config.json"
    p.write_text(json.dumps({"version": 1, "postgres": {"connection": {"password": "${PIC_T_PW}"}}}))
    assert load_dbms_config(p)["postgres"]["connection"]["password"] == "pw1"


@pytest.mark.parametrize("conn, missing", [({"user": "u"}, "password"), ({"password": "p"}, "user")])
def test_cassandra_needs_user_and_password_together(tmp_path, conn, missing):
    p = tmp_path / "dbms_config.json"
    p.write_text(json.dumps({"version": 1, "cassandra": {"connection": {
        "hosts": ["127.0.0.1"], "keyspace": "k", **conn}}}))
    with pytest.raises(ConfigError, match=f"cassandra.connection.{missing}"):
        load_dbms_config(p)


# --- Cassandra replication block ---

def _cass_with_replication(replication):
    return {"version": 1, "cassandra": {
        "connection": {"hosts": ["127.0.0.1"], "keyspace": "k"}, "replication": replication}}


@pytest.mark.parametrize("replication", [
    {"class": "SimpleStrategy", "replication_factor": 3},
    {"class": "NetworkTopologyStrategy", "dc1": 3},
])
def test_replication_accepted(replication):
    validate_dbms_config(_cass_with_replication(replication))


@pytest.mark.parametrize("replication", [
    {"replication_factor": 3},
    {"class": "SimpleStrategy"},
    {"class": "SimpleStrategy", "replication_factor": 0},
    {"class": "SimpleStrategy", "replication_factor": 1, "dc1": 3},
    {"class": "NetworkTopologyStrategy"},
    {"class": "NetworkTopologyStrategy", "dc1": "3"},
    {"class": "Other", "replication_factor": 1},
])
def test_replication_refused(replication):
    with pytest.raises(ConfigError):
        validate_dbms_config(_cass_with_replication(replication))


def test_merge_configs_carries_the_cassandra_replication():
    replication = {"class": "SimpleStrategy", "replication_factor": 3}
    merged = merge_configs(
        {"sources": {"s": "s.csv"}, "cassandra": {"entities": {}}},
        {"version": 1, "cassandra": {"connection": {"hosts": ["h"], "keyspace": "k"},
                                     "replication": replication}},
    )
    assert merged["cassandra"]["replication"] == replication


def test_start_hints_keep_their_variable_references(tmp_path, monkeypatch):
    # A start hint is printed when the DBMS is down: expanding it would print the secret,
    # and the literal reference is the shell-ready form anyway.
    monkeypatch.setenv("PIC_T_PW", "s3cr3t")
    command = "docker run -e POSTGRES_PASSWORD=${PIC_T_PW} postgres"
    p = tmp_path / "dbms_config.json"
    p.write_text(json.dumps({"version": 1, "postgres": {
        "connection": {"password": "${PIC_T_PW}"}, "start": {"command": command}}}))
    loaded = load_dbms_config(p)
    assert loaded["postgres"]["start"]["command"] == command
    assert loaded["postgres"]["connection"]["password"] == "s3cr3t"
