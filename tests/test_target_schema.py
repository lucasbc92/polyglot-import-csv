"""Target schema comparison by type family (robustness, project 5)."""

import pytest

from polyglotimportcsv.target_schema import (
    ColumnShape,
    TableShape,
    cassandra_differences,
    postgres_differences,
    type_family,
    types_agree,
)


@pytest.mark.parametrize("existing, written", [
    ("numeric(10,0)", "NUMERIC(14,2)"),
    ("timestamp with time zone", "TIMESTAMPTZ"),
    ("timestamp(3) without time zone", "TIMESTAMP"),
    ("character varying(50)", "TEXT"),
    ("character(5)", "CHAR(5)"),
    ("integer", "BIGINT"),
    ("int", "bigint"),
    ("varchar", "text"),
    ("double precision", "NUMERIC"),
    ("uuid", "UUID"),
    ("jsonb", "JSONB"),
    ("frozen<pessoa_endereco>", 'frozen<"pessoa_endereco">'),
])
def test_types_agree(existing, written):
    assert types_agree(existing, written) is True


@pytest.mark.parametrize("existing, written", [
    ("text", "bigint"),
    ("json", "JSONB"),
    ("boolean", "TEXT"),
    ("date", "bigint"),
    ("frozen<Pessoa_x>", 'frozen<"pessoa_x">'),
])
def test_types_disagree(existing, written):
    assert types_agree(existing, written) is False


def test_type_family_names():
    assert [type_family(t) for t in ("int8", "real", "bpchar", "timestamptz", "bool", "uuid")] == [
        "integer", "decimal", "text", "datetime", "boolean", None]


def _pg(columns, pk=("id",)):
    return TableShape(columns={n: ColumnShape(*c) if isinstance(c, tuple) else ColumnShape(c)
                               for n, c in columns.items()}, primary_key=list(pk))


# --- PostgreSQL ---

def test_postgres_missing_column():
    shape = _pg({"id": "bigint"})
    assert postgres_differences({"id": "BIGINT", "price": "NUMERIC(14,2)"}, ["id"], shape) == [
        "column price missing"]


def test_postgres_type_of_another_family():
    shape = _pg({"id": "bigint", "qty": "text"})
    assert postgres_differences({"id": "BIGINT", "qty": "BIGINT"}, ["id"], shape) == [
        "column qty is text, the import writes bigint"]


def test_postgres_other_primary_key():
    shape = _pg({"id": "bigint", "sku": "text"}, pk=["sku"])
    assert postgres_differences({"id": "BIGINT", "sku": "TEXT"}, ["id"], shape) == [
        "primary key is (sku), the import uses (id)"]


def test_postgres_no_primary_key():
    shape = _pg({"id": "bigint"}, pk=[])
    assert postgres_differences({"id": "BIGINT"}, ["id"], shape) == [
        "has no primary key, the import uses (id)"]


def test_postgres_composite_key_in_another_order_passes():
    shape = _pg({"a": "bigint", "b": "bigint"}, pk=["b", "a"])
    assert postgres_differences({"a": "BIGINT", "b": "BIGINT"}, ["a", "b"], shape) == []


def test_postgres_extra_not_null_column_without_default():
    shape = _pg({"id": "bigint", "note": ("text", True, False)})
    assert postgres_differences({"id": "BIGINT"}, ["id"], shape) == [
        "column note is NOT NULL without a default and the import does not fill it"]


@pytest.mark.parametrize("extra", [("text", False, False), ("text", True, True)])
def test_postgres_extra_columns_that_pass(extra):
    shape = _pg({"id": "bigint", "note": extra})
    assert postgres_differences({"id": "BIGINT"}, ["id"], shape) == []


def test_postgres_absent_table():
    assert postgres_differences({"id": "BIGINT"}, ["id"], None) == []


def test_postgres_entity_without_keys_skips_the_key_check():
    shape = _pg({"id": "bigint"}, pk=[])
    assert postgres_differences({"id": "BIGINT"}, [], shape) == []


def test_postgres_details_are_ordered_keys_missing_types_extra():
    shape = _pg({"sku": "text", "qty": "text", "note": ("text", True, False)}, pk=["sku"])
    assert postgres_differences(
        {"id": "BIGINT", "sku": "TEXT", "qty": "BIGINT"}, ["id"], shape) == [
        "primary key is (sku), the import uses (id)",
        "column id missing",
        "column qty is text, the import writes bigint",
        "column note is NOT NULL without a default and the import does not fill it",
    ]


# --- Cassandra ---

def _cass(columns, partition, clustering=()):
    return TableShape(columns={n: ColumnShape(t) for n, t in columns.items()},
                      partition_key=list(partition), clustering=list(clustering))


def test_cassandra_other_partition_key():
    shape = _cass({"id": "text", "cpf": "text"}, ["id"])
    assert cassandra_differences({"cpf": "text", "id": "text"}, ["cpf"], [], shape) == [
        "partition key is (id), the import uses (cpf)"]


def test_cassandra_other_clustering_columns():
    shape = _cass({"id": "text", "ts": "timestamp"}, ["id"])
    assert cassandra_differences({"id": "text", "ts": "timestamp"}, ["id"], ["ts"], shape) == [
        "clustering columns are (), the import uses (ts)"]


def test_cassandra_name_differing_only_in_case_is_another_column():
    shape = _cass({"id": "text", "price": "decimal"}, ["id"])
    assert cassandra_differences({"id": "text", "Price": "decimal"}, ["id"], [], shape) == [
        "column Price missing"]


def test_cassandra_type_family():
    shape = _cass({"id": "text", "n": "int"}, ["id"])
    assert cassandra_differences({"id": "text", "n": "bigint"}, ["id"], [], shape) == []
    shape = _cass({"id": "text", "n": "text"}, ["id"])
    assert cassandra_differences({"id": "text", "n": "bigint"}, ["id"], [], shape) == [
        "column n is text, the import writes bigint"]


def test_cassandra_extra_columns_pass():
    shape = _cass({"id": "text", "extra": "int"}, ["id"])
    assert cassandra_differences({"id": "text"}, ["id"], [], shape) == []


def test_cassandra_absent_table():
    assert cassandra_differences({"id": "text"}, ["id"], [], None) == []
