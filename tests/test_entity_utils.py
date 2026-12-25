"""Unit tests for column mapping helpers."""

import pytest

from polyglotimportcsv.entity_utils import (
    entity_array,
    entity_has_nested_branches,
    flat_leaf_columns,
    is_column_array,
    is_column_branch,
    is_column_spec,
    iter_leaf_columns,
    resolve_csv_column,
    target_field_name,
)


def test_is_column_spec_vs_branch():
    assert is_column_spec({})
    assert is_column_spec({"schema_column": "event_time"})
    assert not is_column_spec({"category_id": {}})
    assert is_column_branch({"category_id": {}, "category_name": {}})


def test_target_field_name_precedence():
    assert target_field_name("timestamp", {"schema_column": "event_time"}) == "event_time"
    assert target_field_name("timestamp", {}) == "timestamp"


def test_resolve_csv_column_index_and_name():
    cols = ["a", "b", "c"]
    assert resolve_csv_column("x", {"csv_column": 2}, cols) == "b"
    assert resolve_csv_column("x", {"csv_column": "c"}, cols) == "c"
    assert resolve_csv_column("a", {}, cols) == "a"


def test_resolve_csv_column_index_out_of_range():
    with pytest.raises(ValueError):
        resolve_csv_column("x", {"csv_column": 99}, ["a"])


def test_iter_leaf_columns_nested_in_columns():
    ecfg = {
        "columns": {
            "product_id": {},
            "category": {"category_id": {}, "category_name": {}},
        }
    }
    leaves = list(iter_leaf_columns(ecfg))
    assert len(leaves) == 3
    paths = [p for p, _, _ in leaves]
    assert (("category",), "category_id") in [(p, fk) for p, fk, _ in leaves]


def test_entity_has_nested_branches():
    assert entity_has_nested_branches({"columns": {"a": {"b": {}}}})
    assert not entity_has_nested_branches({"columns": {"a": {}, "b": {"schema_column": "c"}}})


# -- arrays (MongoDB) -----------------------------------------------------------------

ORDER_COLUMNS = {"order_number": {"is_key": True}, "user_id": {},
                 "itens": [{"product_id": {}, "produto": {"nome": {"csv_column": "pname"}}}]}


def test_array_leaves_are_walked_with_the_array_in_the_path():
    leaves = [(p, fk) for p, fk, _ in iter_leaf_columns({"columns": ORDER_COLUMNS})]
    assert leaves == [((), "order_number"), ((), "user_id"),
                      (("itens",), "product_id"), (("itens", "produto"), "nome")]


def test_entity_array_returns_the_field_and_template():
    assert entity_array({"columns": ORDER_COLUMNS}) == ("itens", ORDER_COLUMNS["itens"][0])
    assert entity_array({"columns": {"a": {}}}) is None


def test_an_array_counts_as_nesting():
    assert entity_has_nested_branches({"columns": ORDER_COLUMNS})


def test_flat_leaves_skip_the_array():
    assert [fk for fk, _, _ in flat_leaf_columns({"columns": ORDER_COLUMNS})] == ["order_number", "user_id"]


@pytest.mark.parametrize("node, expected", [
    ([{"a": {}}], True), ([], False), ([{"a": {}}, {"b": {}}], False), ([{}], False), ({"a": {}}, False),
])
def test_is_column_array(node, expected):
    assert is_column_array(node) is expected
