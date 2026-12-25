"""Entity->source binding and effective column mapping expansion."""

import pandas as pd
import pytest

from polyglotimportcsv.business_exception import MappingError
from polyglotimportcsv.mapping_resolver import bind_entity_source, expand_entity_columns
from polyglotimportcsv.sources import SOURCE_COLUMN, SourceData


def _source(name, data, kinds=None):
    df = pd.DataFrame(data)
    header = [c for c in df.columns if c != SOURCE_COLUMN]
    if SOURCE_COLUMN not in df.columns:
        df[SOURCE_COLUMN] = name
    from polyglotimportcsv.csv_reader import infer_column_kinds

    k = kinds or infer_column_kinds(df[header])
    k[SOURCE_COLUMN] = "string"
    return SourceData(name=name, df=df, kinds=k, file_header=header)


@pytest.fixture()
def sources():
    return {
        "stock": _source("stock", {"product_id": ["1", "2"], "price": ["10.5", "20"]}),
        "purchase": _source("purchase", {"order": ["o1"], "product_id": ["1"]}),
    }


def test_binding_by_entity_key_name(sources):
    assert bind_entity_source("stock", {}, sources).name == "stock"


def test_binding_by_explicit_source(sources):
    assert bind_entity_source("inventory", {"source": "stock"}, sources).name == "stock"


def test_binding_unresolvable_raises(sources):
    with pytest.raises(MappingError, match="no source"):
        bind_entity_source("inventory", {}, sources)


def test_binding_unknown_source_raises(sources):
    with pytest.raises(MappingError, match="unknown source"):
        bind_entity_source("x", {"source": "nope"}, sources)


def test_list_source_unions_columns_and_tags_source(sources):
    sd = bind_entity_source("log", {"source": ["stock", "purchase"]}, sources)
    assert sd.file_header == ["product_id", "price", "order"]
    assert len(sd.df) == 3
    assert list(sd.df[SOURCE_COLUMN]) == ["stock", "stock", "purchase"]
    # Missing columns are filled with empty strings.
    assert list(sd.df["order"]) == ["", "", "o1"]


def test_auto_map_infers_types_and_excludes_source_column(sources):
    cols = expand_entity_columns("stock", {}, sources["stock"])
    assert cols == {
        "product_id": {"db_type": "BIGINT"},
        "price": {"db_type": "NUMERIC"},
    }


def test_hybrid_manual_overrides_win(sources):
    ecfg = {"auto_map": True, "columns": {"product_id": {"is_key": True}}}
    cols = expand_entity_columns("stock", ecfg, sources["stock"])
    assert cols["product_id"] == {"is_key": True}
    assert cols["price"] == {"db_type": "NUMERIC"}


def test_csv_columns_restricts_auto_map(sources):
    ecfg = {"csv_columns": ["1"]}
    cols = expand_entity_columns("stock", ecfg, sources["stock"])
    assert list(cols) == ["product_id"]


def test_csv_columns_with_manual_only_raises(sources):
    ecfg = {"columns": {"product_id": {}}, "csv_columns": ["1"]}
    with pytest.raises(MappingError, match="csv_columns"):
        expand_entity_columns("stock", ecfg, sources["stock"])


def test_binding_empty_source_list_raises(sources):
    with pytest.raises(MappingError, match="empty"):
        bind_entity_source("x", {"source": []}, sources)


def test_binding_invalid_source_type_raises(sources):
    with pytest.raises(MappingError, match="invalid"):
        bind_entity_source("x", {"source": 123}, sources)


def test_manual_only_columns_returns_copy_not_original(sources):
    ecfg = {"columns": {"product_id": {"is_key": True}}}
    cols = expand_entity_columns("stock", ecfg, sources["stock"])
    cols["product_id"] = "mutated"
    assert ecfg["columns"]["product_id"] == {"is_key": True}


# -- auto_map with a MongoDB array ----------------------------------------------------


def _orders_source():
    df = pd.DataFrame({"order_number": ["1"], "user_id": ["u"], "order_date": ["d"],
                       "product_id": ["p"], "qty": ["2"]})
    return SourceData(name="s", df=df, kinds={c: "string" for c in df}, file_header=list(df))


def test_auto_map_with_an_array_does_not_repeat_item_columns():
    cfg = {"auto_map": True, "columns": {
        "pedido": {"csv_column": "order_number", "is_key": True},
        "itens": [{"product_id": {}, "quantidade": {"csv_column": "qty"}}]}}
    cols = expand_entity_columns("o", cfg, _orders_source())
    assert set(cols) == {"pedido", "itens", "user_id", "order_date"}
    assert cols["itens"] == cfg["columns"]["itens"]


def test_auto_map_without_an_array_is_unchanged():
    cfg = {"auto_map": True, "columns": {"pedido": {"csv_column": "order_number", "is_key": True}}}
    cols = expand_entity_columns("o", cfg, _orders_source())
    assert set(cols) == {"pedido", "order_number", "user_id", "order_date", "product_id", "qty"}


def test_auto_map_with_an_array_leaves_a_bad_csv_index_to_validation():
    # Validation reports it as a MappingError, as without auto_map; expanding must not crash.
    cfg = {"auto_map": True, "columns": {
        "order_number": {"is_key": True}, "itens": [{"product_id": {"csv_column": 99}}]}}
    cols = expand_entity_columns("o", cfg, _orders_source())
    assert cols["itens"] == cfg["columns"]["itens"]
    assert set(cols) == {"order_number", "itens", "user_id", "order_date", "product_id", "qty"}
