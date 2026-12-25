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
