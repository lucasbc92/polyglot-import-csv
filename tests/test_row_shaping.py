"""Tests for row shaping from entity config."""

import json
from decimal import Decimal

import pandas as pd
import pytest

from polyglotimportcsv.mapping_resolver import expand_entity_columns
from polyglotimportcsv.row_shaping import (
    flatten_entity_dataframe,
    mongo_item_from_row,
    mongo_documents,
    redis_payloads,
)
from polyglotimportcsv.sources import SourceData


def _one(row: pd.Series) -> pd.DataFrame:
    """A batch of one row, with the cells of ``row`` as they are."""
    return row.to_frame().T


def test_mongo_document_nested_columns():
    row = pd.Series(
        {
            "product_id": "1",
            "category_id": "10",
            "category_name": "Books",
            "quantity_available": "5",
        }
    )
    ecfg = {
        "columns": {
            "product_id": {},
            "category": {"category_id": {}, "category_name": {}},
            "stock": {"quantity_available": {}},
        }
    }
    doc = mongo_documents(_one(row), ecfg)[0]
    assert doc["product_id"] == "1"
    assert doc["category"] == {"category_id": "10", "category_name": "Books"}
    assert doc["stock"] == {"quantity_available": "5"}


def test_mongo_document_deep_nested_and_csv_column():
    row = pd.Series({"cat_id": "10", "name": "Books"})
    ecfg = {
        "columns": {
            "category": {
                "id": {"csv_column": "cat_id", "schema_column": "category_id"},
                "label": {"csv_column": "name", "schema_column": "category_name"},
            }
        }
    }
    doc = mongo_documents(_one(row), ecfg)[0]
    assert doc["category"] == {"category_id": "10", "category_name": "Books"}


def test_flatten_entity_dataframe_rename():
    df = pd.DataFrame([{"timestamp": "2024-01-01", "user_id": "u1"}])
    ecfg = {
        "columns": {
            "timestamp": {"schema_column": "event_time"},
            "user_id": {},
        }
    }
    flat = flatten_entity_dataframe(df, ecfg)
    assert list(flat.columns) == ["event_time", "user_id"]


def test_flatten_entity_dataframe_duplicate_csv_column_mapping():
    df = pd.DataFrame([{"category_id": "1", "category_name": "Books"}])
    ecfg = {
        "columns": {
            "category_id_1": {
                "is_key": True,
                "csv_column": "category_id",
                "schema_column": "category_id_1",
            },
            "category_id_2": {
                "csv_column": "category_id",
                "schema_column": "category_id_2",
            },
            "category_name": {},
        }
    }
    flat = flatten_entity_dataframe(df, ecfg)
    assert list(flat.columns) == ["category_id_1", "category_id_2", "category_name"]
    assert flat.iloc[0]["category_id_1"] == "1"
    assert flat.iloc[0]["category_id_2"] == "1"
    assert flat.iloc[0]["category_name"] == "Books"


# -- Redis keys -----------------------------------------------------------------------

ROW = pd.Series({"cpf": "111", "nome": "Ana", "rua": "X", "n": 10, "cidade": "F"})


def test_redis_single_key_unchanged():
    cfg = {"columns": {"cpf": {"is_key": True}, "nome": {}}}
    assert redis_payloads(_one(ROW), cfg)[0] == ("111", '{"nome": "Ana"}')


def test_redis_composite_key_joined_by_colon():
    cfg = {"columns": {"rua": {"is_key": True}, "n": {"is_key": True},
                       "cidade": {"is_key": True}, "nome": {}}}
    assert redis_payloads(_one(ROW), cfg)[0] == ("X:10:F", '{"nome": "Ana"}')


def test_redis_key_template():
    cfg = {"key_template": "pessoa:{cpf}", "columns": {"cpf": {"is_key": True}, "nome": {}}}
    assert redis_payloads(_one(ROW), cfg)[0][0] == "pessoa:111"


def test_redis_key_template_by_target_name():
    cfg = {"key_template": "p:{doc}", "columns": {"cpf": {"is_key": True, "schema_column": "doc"}}}
    assert redis_payloads(_one(ROW), cfg)[0][0] == "p:111"


def test_redis_falsy_key_part_is_kept():
    row = pd.Series({"a": 0, "b": False, "v": "x"})
    cfg = {"columns": {"a": {"is_key": True}, "b": {"is_key": True}, "v": {}}}
    assert redis_payloads(_one(row), cfg)[0][0] == "0:False"


@pytest.mark.parametrize("empty", [None, "", float("nan")])
def test_redis_one_empty_part_drops_the_row(empty):
    row = pd.Series({"rua": "X", "n": empty, "nome": "Ana"})
    cfg = {"columns": {"rua": {"is_key": True}, "n": {"is_key": True}, "nome": {}}}
    assert redis_payloads(_one(row), cfg) == []


def test_redis_auto_map_spread_with_template():
    df = pd.DataFrame({"cpf": ["111"], "nome": ["Ana"], "dn": ["1990-01-01"],
                       "rua": ["X"], "n": ["10"], "cidade": ["F"]})
    src = SourceData(name="pessoas", df=df, kinds={c: "string" for c in df}, file_header=list(df))
    cfg = {"auto_map": True, "key_template": "pessoa:{cpf}", "columns": {"cpf": {"is_key": True}}}
    cfg = {**cfg, "columns": expand_entity_columns("pessoa", cfg, src)}
    key, value = redis_payloads(_one(df.iloc[0]), cfg)[0]
    assert key == "pessoa:111"
    assert json.loads(value) == {"nome": "Ana", "dn": "1990-01-01", "rua": "X", "n": "10", "cidade": "F"}


# -- Redis hashes ---------------------------------------------------------------------


def test_redis_hash_fields_as_text():
    cfg = {"value_type": "hash", "columns": {"cpf": {"is_key": True}, "nome": {}, "n": {}}}
    assert redis_payloads(_one(ROW), cfg)[0] == ("111", {"nome": "Ana", "n": "10"})


def test_redis_hash_key_built_like_json():
    cfg = {"value_type": "hash", "key_template": "pessoa:{cpf}",
           "columns": {"cpf": {"is_key": True}, "nome": {"schema_column": "name"}}}
    assert redis_payloads(_one(ROW), cfg)[0] == ("pessoa:111", {"name": "Ana"})


@pytest.mark.parametrize("empty", [None, float("nan")])
def test_redis_hash_leaves_null_fields_out(empty):
    row = pd.Series({"cpf": "1", "nome": empty, "rua": ""})
    cfg = {"value_type": "hash", "columns": {"cpf": {"is_key": True}, "nome": {}, "rua": {}}}
    assert redis_payloads(_one(row), cfg)[0] == ("1", {"rua": ""})


def test_redis_hash_empty_key_part_drops_the_row():
    row = pd.Series({"cpf": "", "nome": "Ana"})
    cfg = {"value_type": "hash", "columns": {"cpf": {"is_key": True}, "nome": {}}}
    assert redis_payloads(_one(row), cfg) == []


@pytest.mark.parametrize("value, text", [
    (10, "10"), (1.5, "1.5"), (True, "true"), ("Ana \"A\" ção", "Ana \"A\" ção"),
    (pd.Timestamp("1990-01-02"), "1990-01-02 00:00:00"), (Decimal("2.50"), "2.50"),
])
def test_redis_hash_field_text_matches_json(value, text):
    row = pd.Series({"k": "1", "v": value})
    cfg = {"columns": {"k": {"is_key": True}, "v": {}}}
    assert redis_payloads(_one(row), {**cfg, "value_type": "hash"})[0][1] == {"v": text}
    shown = json.loads(redis_payloads(_one(row), cfg)[0][1])["v"]
    assert text == (shown if isinstance(shown, str) else json.dumps(shown))


# -- MongoDB array items --------------------------------------------------------------

TEMPLATE = {"product_id": {}, "produto": {"nome": {"csv_column": "pname"}}, "qty": {}}


def test_mongo_item_from_row_follows_the_template():
    row = pd.Series({"order_number": 1, "product_id": "p1", "pname": "Lápis", "qty": 2})
    assert mongo_item_from_row(row, TEMPLATE) == {"product_id": "p1", "produto": {"nome": "Lápis"}, "qty": 2}


def test_mongo_item_all_empty_is_none():
    row = pd.Series({"order_number": 1, "product_id": "", "pname": None, "qty": float("nan")})
    assert mongo_item_from_row(row, TEMPLATE) is None


def test_mongo_item_partly_empty_is_kept():
    row = pd.Series({"product_id": "", "pname": None, "qty": 3})
    assert mongo_item_from_row(row, TEMPLATE) == {"product_id": "", "produto": {"nome": None}, "qty": 3}


def test_parent_document_skips_the_array():
    cfg = {"columns": {"order_number": {"is_key": True}, "itens": [TEMPLATE]}}
    assert mongo_documents(_one(pd.Series({"order_number": 1, "product_id": "p1"})), cfg)[0] == {"order_number": 1}


# -- Shaping a whole batch ------------------------------------------------------------


def test_documents_of_a_batch_equal_those_built_row_by_row():
    df = pd.DataFrame({"cat_id": ["10", "11"], "name": ["Books", "Games"], "extra": ["x", "y"]})
    ecfg = {"columns": {
        "name": {},
        "category": {"id": {"csv_column": 1, "schema_column": "category_id"}},
        "missing": {"csv_column": "not_in_the_file"},
        "itens": [TEMPLATE],
    }}
    docs = mongo_documents(df, ecfg)
    assert docs == [mongo_documents(_one(row), ecfg)[0] for _, row in df.iterrows()]
    assert docs[0] == {"name": "Books", "category": {"category_id": "10"}, "missing": None}


def test_redis_payloads_of_a_batch_skip_the_rows_without_a_key():
    df = pd.DataFrame({"id": ["a", None, "c"], "n": [1, 2, 3]})
    ecfg = {"columns": {"id": {"is_key": True}, "n": {"schema_column": "count"}}}
    assert redis_payloads(df, ecfg) == [("a", '{"count": 1}'), ("c", '{"count": 3}')]
    assert redis_payloads(df, ecfg)[0] == redis_payloads(_one(df.iloc[0]), ecfg)[0]


def test_redis_payloads_of_a_batch_follow_value_type_and_key_template():
    df = pd.DataFrame({"rua": ["X", "Y"], "n": [10, None], "nome": ["Ana", "Bia"]})
    ecfg = {"value_type": "hash", "key_template": "end:{rua}-{n}",
            "columns": {"rua": {"is_key": True}, "n": {"is_key": True}, "nome": {}}}
    assert redis_payloads(df, ecfg) == [("end:X-10.0", {"nome": "Ana"})]
    assert redis_payloads(df, ecfg)[0] == redis_payloads(_one(df.iloc[0]), ecfg)[0]
