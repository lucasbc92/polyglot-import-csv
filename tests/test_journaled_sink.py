"""JournaledSink: the before-image reaches the journal before the batch is written."""

import pandas as pd
import pytest

from polyglotimportcsv.journaled_sink import JournaledSink
from polyglotimportcsv.undo_journal import BeforeImage, JournalHeader, RunJournal, Structure


def _journal(tmp_path):
    header = JournalHeader("r1", "2026-12-05T10:00:00", "c.json", "d.json", ["x"], {})
    return RunJournal.create(tmp_path, header)


def _image(n=3):
    return BeforeImage("rows", "t", ("id",), [(i,) for i in range(n)], [])


class _Inner:
    def __init__(self, journal=None, missing=(), schema_missing=None, schema_dropped=None,
                 on_close=None):
        self.journal = journal
        self.calls = []
        self.missing = list(missing)
        self.seen_at_write = None
        if schema_missing is not None:
            self.missing_schema = lambda: schema_missing
        if schema_dropped is not None:
            self.dropped_by_schema = lambda: schema_dropped
        if on_close is not None:
            self.missing_on_close = lambda: on_close

    def create_schema(self):
        self.calls.append("create_schema")

    def missing_partition(self, partition, binding):
        self.calls.append("missing_partition")
        return self.missing

    def ensure_partition(self, partition, binding):
        self.calls.append("ensure_partition")

    def snapshot(self, partition, binding, batch):
        self.calls.append("snapshot")
        return _image(len(batch))

    def write_batch(self, partition, binding, batch):
        self.calls.append("write_batch")
        if self.journal is not None:
            self.seen_at_write = self.journal.refs()[-1].kind
        return len(batch)

    def close(self):
        self.calls.append("close")


class _Neo(_Inner):
    def snapshot_relationships(self, rname, rspec, fb, tb, batch):
        self.calls.append("snapshot_relationships")
        return _image(len(batch))

    def write_relationships(self, rname, rspec, fb, tb, batch):
        self.calls.append("write_relationships")
        return len(batch)


DF = pd.DataFrame({"id": [1, 2, 3]})


def test_before_image_is_on_disk_before_the_batch_is_written(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(j)
    js = JournaledSink("postgres", inner, j)
    js.ensure_partition("t", None)
    assert js.write_batch("t", None, DF) == 3
    assert inner.seen_at_write == "BatchImage"
    assert inner.calls == ["missing_partition", "ensure_partition", "snapshot", "write_batch"]


def test_a_partition_created_now_skips_the_snapshot(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(j, missing=[Structure("table", "t", implies_empty=True)])
    js = JournaledSink("postgres", inner, j)
    js.ensure_partition("t", None)
    js.write_batch("t", None, DF)
    assert "snapshot" not in inner.calls
    assert "write_batch" in inner.calls
    assert [r.kind for r in j.refs()] == ["StructureCreated"]
    assert js.rows == 0


def test_a_journal_failure_stops_the_batch(tmp_path, monkeypatch):
    j = _journal(tmp_path)
    inner = _Inner(j)
    js = JournaledSink("postgres", inner, j)
    js.ensure_partition("t", None)

    def boom(entry):
        raise OSError("disk full")

    monkeypatch.setattr(j, "append", boom)
    with pytest.raises(OSError):
        js.write_batch("t", None, DF)
    assert "write_batch" not in inner.calls


def test_schema_changes_are_journaled_before_create_schema(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(
        j,
        schema_dropped=[Structure("foreign_key", "fk", parent="t", ddl="x")],
        schema_missing=[Structure("keyspace", "ks")],
    )
    JournaledSink("postgres", inner, j).create_schema()
    assert [r.kind for r in j.refs()] == ["StructureDropped", "StructureCreated"]
    assert inner.calls[-1] == "create_schema"


def test_close_journals_what_close_adds_then_marks_the_dbms_done(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(j, on_close=[Structure("index", "i", parent="t")])
    JournaledSink("postgres", inner, j).close()
    assert [r.kind for r in j.refs()][-2:] == ["StructureCreated", "DbmsDone"]
    assert inner.calls == ["close"]


def test_a_failed_close_does_not_mark_the_dbms_done(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(j)

    def bad():
        raise RuntimeError("x")

    inner.close = bad
    with pytest.raises(RuntimeError):
        JournaledSink("postgres", inner, j).close()
    assert [r.kind for r in j.refs()] == []


def test_relationships_are_snapshotted_only_when_the_sink_writes_them(tmp_path):
    j = _journal(tmp_path)
    neo = _Neo(j)
    js = JournaledSink("neo4j", neo, j)
    assert hasattr(js, "write_relationships")
    assert not hasattr(JournaledSink("redis", _Inner(j), j), "write_relationships")
    assert js.write_relationships("R", {}, None, None, DF) == 3
    assert neo.calls == ["snapshot_relationships", "write_relationships"]
    assert [r.kind for r in j.refs()] == ["BatchImage"]


def test_abort_reaches_the_inner_sink_and_does_not_mark_the_dbms_done(tmp_path):
    j = _journal(tmp_path)
    inner = _Inner(j)
    inner.abort = lambda: inner.calls.append("abort")
    JournaledSink("postgres", inner, j).abort()
    assert inner.calls == ["abort"]
    assert [r.kind for r in j.refs()] == []


def test_inspect_hooks_are_not_forwarded(tmp_path):
    # Rows are inspected through a RowInspector, never through the writing sink.
    j = _journal(tmp_path)
    inner = _Inner(j)
    inner.inspect_rows = lambda *a: "seen"
    assert not hasattr(JournaledSink("postgres", inner, j), "inspect_rows")


def test_rows_and_seconds_count_the_journal_work(tmp_path):
    j = _journal(tmp_path)
    js = JournaledSink("postgres", _Inner(j), j)
    js.ensure_partition("t", None)
    js.write_batch("t", None, DF)
    assert js.rows == 3 and js.seconds > 0


def test_relationships_without_a_snapshot_hook_fail_before_writing(tmp_path):
    j = _journal(tmp_path)

    class NoSnap(_Inner):
        def write_relationships(self, *a):
            self.calls.append("write_relationships")
            return 1

    inner = NoSnap(j)
    js = JournaledSink("neo4j", inner, j)
    assert hasattr(js, "write_relationships")
    with pytest.raises(NotImplementedError):
        js.write_relationships("R", {}, None, None, DF)
    assert "write_relationships" not in inner.calls
    assert j.refs() == []
