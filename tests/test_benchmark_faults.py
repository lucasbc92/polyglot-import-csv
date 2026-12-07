"""failing_sink_factories: a fault injected into one DBMS's adapter (no DBMS needed)."""

import pytest

from polyglotimportcsv.benchmark_faults import failing_sink_factories
from polyglotimportcsv.business_exception import ImportExecutionError


class _Recorder:
    """A sink that records every call it receives."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = []

    def write_batch(self, partition_name, binding, batch):
        self.calls.append(("write_batch", partition_name))
        return len(batch)

    def close(self):
        self.calls.append(("close",))

    def snapshot(self, partition_name, binding, batch):
        self.calls.append(("snapshot", partition_name))
        return "image"

    def undo_image(self, image):
        self.calls.append(("undo_image", image))
        return 7

    def write_relationships(self, rname, rspec, from_binding, to_binding, batch):
        self.calls.append(("write_relationships", rname))
        return 3


def _factories(built):
    def make(dbms):
        def build(cfg):
            sink = _Recorder(cfg)
            built.setdefault(dbms, []).append(sink)
            return sink
        return build
    return {"postgres": make("postgres"), "redis": make("redis")}


def test_write_failure_happens_after_the_given_batches():
    built = {}
    factories = failing_sink_factories(_factories(built), dbms="postgres", point="write",
                                       after_batches=2)
    sink = factories["postgres"]({"schema": "s"})
    assert sink.write_batch("a", None, [1]) == 1
    assert sink.write_batch("b", None, [1, 2]) == 2
    with pytest.raises(ImportExecutionError, match="injected failure"):
        sink.write_batch("c", None, [1])
    inner = built["postgres"][0]
    assert inner.cfg == {"schema": "s"}
    assert inner.calls == [("write_batch", "a"), ("write_batch", "b")]
    # The other DBMS are untouched.
    other = factories["redis"]({})
    for _ in range(5):
        other.write_batch("x", None, [1])
    assert len(built["redis"][0].calls) == 5


def test_write_failure_with_no_batch_before_fails_the_first():
    built = {}
    sink = failing_sink_factories(_factories(built), dbms="postgres", point="write",
                                  after_batches=0)["postgres"]({})
    with pytest.raises(ImportExecutionError, match="injected failure"):
        sink.write_batch("a", None, [1])
    assert built["postgres"][0].calls == []


def test_close_failure_raises_before_closing():
    built = {}
    factories = failing_sink_factories(_factories(built), dbms="redis", point="close",
                                       after_batches=0)
    sink = factories["redis"]({})
    for _ in range(3):
        sink.write_batch("x", None, [1])
    with pytest.raises(ImportExecutionError, match="injected failure"):
        sink.close()
    assert ("close",) not in built["redis"][0].calls


def test_everything_else_is_forwarded():
    built = {}
    sink = failing_sink_factories(_factories(built), dbms="postgres", point="close")["postgres"]({})
    assert sink.snapshot("a", None, None) == "image"
    assert sink.undo_image("img") == 7
    assert sink.write_relationships("R", {}, None, None, None) == 3
    with pytest.raises(AttributeError):
        sink.missing_schema  # absent on the inner sink: still absent, for the getattr probes
    assert built["postgres"][0].calls == [
        ("snapshot", "a"), ("undo_image", "img"), ("write_relationships", "R"),
    ]


def test_only_the_first_sink_of_the_dbms_fails():
    """The import builds one sink per DBMS; the rollback builds new ones from the same
    factories, and those must work, or the injected fault would block the rollback."""
    built = {}
    factory = failing_sink_factories(_factories(built), dbms="redis", point="close")["redis"]
    with pytest.raises(ImportExecutionError):
        factory({}).close()
    factory({}).close()
    assert built["redis"][1].calls == [("close",)]


def test_an_unknown_point_or_dbms_is_refused():
    with pytest.raises(ValueError, match="point"):
        failing_sink_factories(_factories({}), dbms="postgres", point="read")
    with pytest.raises(ValueError, match="cassandra"):
        failing_sink_factories(_factories({}), dbms="cassandra", point="write")
