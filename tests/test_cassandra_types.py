"""CQL type resolution for Cassandra DDL: explicit db_type vs. inferred kind fallback."""

from polyglotimportcsv.importers.cassandra_importer import _cassandra_type_for


def test_explicit_db_type_wins_over_kind():
    assert _cassandra_type_for({"db_type": "TIMESTAMPTZ"}, "string") == "timestamp"
    assert _cassandra_type_for({"db_type": "BIGINT"}, "string") == "bigint"


def test_missing_db_type_falls_back_to_inferred_kind():
    assert _cassandra_type_for({}, "integer") == "bigint"
    assert _cassandra_type_for({}, "float") == "double"
    assert _cassandra_type_for({}, "datetime") == "timestamp"
    assert _cassandra_type_for({}, "boolean") == "boolean"
    assert _cassandra_type_for({}, "string") == "text"


def test_manual_spec_without_db_type_falls_back_to_kind():
    assert _cassandra_type_for({"schema_column": "event_time"}, "datetime") == "timestamp"


# --- configurable replication (robustness, project 5) ---

from polyglotimportcsv.importers.cassandra_importer import (  # noqa: E402
    _cassandra_keyspace_ddl,
    replication_matches,
)


def test_keyspace_ddl_without_replication_is_unchanged():
    assert _cassandra_keyspace_ddl("k") == (
        'CREATE KEYSPACE IF NOT EXISTS "k" WITH replication = '
        "{'class': 'SimpleStrategy', 'replication_factor': 1};")


def test_keyspace_ddl_renders_the_configured_replication():
    ddl = _cassandra_keyspace_ddl("k", {"class": "NetworkTopologyStrategy", "dc1": 3, "dc2": 2})
    assert ddl.endswith(
        "WITH replication = {'class': 'NetworkTopologyStrategy', 'dc1': 3, 'dc2': 2};")


def test_replication_matches_short_and_qualified_class_and_text_factor():
    wanted = {"class": "SimpleStrategy", "replication_factor": 3}
    found = {"class": "org.apache.cassandra.locator.SimpleStrategy", "replication_factor": "3"}
    assert replication_matches(found, wanted) is True
    assert replication_matches(dict(found, replication_factor="1"), wanted) is False


def test_replication_matches_needs_the_same_data_centers():
    found = {"class": "org.apache.cassandra.locator.NetworkTopologyStrategy", "dc1": "3"}
    assert replication_matches(found, {"class": "NetworkTopologyStrategy", "dc1": 3}) is True
    assert replication_matches(found, {"class": "NetworkTopologyStrategy", "dc1": 3, "dc2": 2}) is False


def test_batch_values_equal_row_values_with_groups_and_a_missing_column():
    """The duplicate-key check reads ``_row_values`` and the INSERT sends
    ``_batch_values``: both must give the same parameters, with the same types."""
    import numpy as np
    import pandas as pd

    from polyglotimportcsv.importers.cassandra_importer import (
        GroupRef, _batch_values, _row_values,
    )
    from polyglotimportcsv.row_view import iter_rows

    inner = GroupRef(column="geo", udt="geo_t", members=("lat",), fields=("lat",), cql=("double",))
    group = GroupRef(
        column="endereco", udt="endereco_t", members=("rua", "n", inner),
        fields=("rua", "n", "geo"), cql=("text", "bigint", "frozen<geo_t>"),
    )
    batch = pd.DataFrame({
        "cpf": ["001", "002", "003"],
        "codigo": [1, 2, 3],                      # cast to int, stored as text
        "idade": pd.array([30, None, 7], dtype="Int64"),
        "rua": ["X", "", ""],
        "n": [10, np.nan, np.nan],
        "lat": [-27.5, np.nan, 1.0],
    })
    ordered_src = ["cpf", "codigo", "idade", group, "nao_existe"]
    cql_by_src = {"cpf": "text", "codigo": "text", "idade": "bigint", "nao_existe": "text"}

    by_row = [_row_values(row, ordered_src, cql_by_src) for row in iter_rows(batch)]
    by_batch = _batch_values(batch, ordered_src, cql_by_src)

    def typed(rows):
        return [[(type(v).__name__, v) for v in r] for r in rows]

    assert typed(by_batch) == typed(by_row)
    assert [r[1] for r in by_batch] == ["1", "2", "3"]
    assert by_batch[1][3] is None                 # an all-empty group is None
    assert by_batch[2][3] == ("", None, (1.0,))   # a partly empty one keeps ""
    assert [r[4] for r in by_batch] == [None, None, None]
