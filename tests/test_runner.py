"""run_import in three reads: headers, DBMS check, inference, validation, then the write.

Sinks are fakes injected through ``sink_factories``; the DBMS check is up by default
(conftest) and patched where a test needs it down.
"""

import inspect
import json
import logging
import re
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from polyglotimportcsv import runner
from polyglotimportcsv.auto_size import AutoChunk
from polyglotimportcsv.business_exception import (
    ConfigError,
    PendingRollbackError,
    DataValidationError,
    DbmsUnavailableError,
    ImportExecutionError,
    MappingError,
)
from polyglotimportcsv.metrics import MetricsCollector
from polyglotimportcsv.config_parser import load_config
from polyglotimportcsv.runner import run_check, run_import, run_rollback
from polyglotimportcsv.stream_runner import StreamCounts
from polyglotimportcsv.stream_source import chunk_rows
from polyglotimportcsv.undo_journal import (
    BatchImage,
    BeforeImage,
    DbmsStarted,
    JournalHeader,
    RunJournal,
    find_journals,
    find_pending,
    journal_root,
    target_identity,
)

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "data" / "ecommerce" / "import_config.json"

_CONNECTIONS = {
    "postgres": {"connection": {"host": "127.0.0.1"}},
    "mongodb": {"connection": {"uri": "mongodb://127.0.0.1:27017", "database": "t"}},
    "redis": {"connection": {"host": "127.0.0.1"}},
    "neo4j": {"connection": {"uri": "bolt://127.0.0.1:7687", "user": "u", "password": "p"}},
}


def _write_csv(path, header, rows):
    path.write_text(
        ",".join(header) + "\n" + "".join(",".join(str(c) for c in r) + "\n" for r in rows),
        encoding="utf-8",
    )


def _config_file(tmp_path, config):
    """Write ``config`` and a dbms_config.json for its DBMS; return the config path."""
    dbms = {name: conn for name, conn in _CONNECTIONS.items() if name in config}
    (tmp_path / "dbms_config.json").write_text(
        json.dumps({"version": 1, **dbms}), encoding="utf-8"
    )
    path = tmp_path / "import_config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _events(tmp_path, n=10, bad_date_at=None):
    """``n`` events in ev.csv, read by a PostgreSQL entity and a Redis one.

    ``bad_date_at`` puts an impossible date on that row: the column is still a
    datetime (one bad value in ten is under the 15% the inference tolerates), so
    the value does not convert and the validation read reports it.
    """
    when = [f"2023-01-{1 + i % 28:02d}" for i in range(n)]
    if bad_date_at is not None:
        when[bad_date_at] = "2023-02-30"
    _write_csv(tmp_path / "ev.csv", ["id", "when"], list(zip(range(n), when)))
    return _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}, "when": {}},
        }}},
        "redis": {"entities": {"sessions": {
            "source": "ev", "columns": {"id": {"is_key": True}},
        }}},
    })


class _FakeSink:
    def __init__(self, dbms, written):
        self.dbms = dbms
        self.written = written

    def create_schema(self):
        pass

    def ensure_partition(self, partition_name, binding):
        pass

    def write_batch(self, partition_name, binding, batch):
        self.written.append((self.dbms, partition_name, len(batch)))
        return len(batch)

    def close(self):
        pass

    # The rollback contract (see dbms_sink): nothing to create, an empty before-image.
    undone = ()

    def missing_partition(self, partition_name, binding):
        return []

    def snapshot(self, partition_name, binding, batch):
        return BeforeImage("rows", partition_name, ("id",), [], [])

    def undo_image(self, image):
        self.undone = (*self.undone, image)
        return image.rows

    def drop_structure(self, structure):
        pass


def _factories(written=None, built=None, sinks=None):
    """A fake sink factory per DBMS; ``built`` collects every DBMS a sink is built for
    and ``sinks`` (dbms -> list) every sink object."""
    written = [] if written is None else written

    def factory(dbms):
        def build(dbms_cfg):
            if built is not None:
                built.append(dbms)
            sink = _FakeSink(dbms, written)
            if sinks is not None:
                sinks.setdefault(dbms, []).append(sink)
            return sink
        return build

    return {dbms: factory(dbms) for dbms in ("postgres", "mongodb", "cassandra", "redis", "neo4j")}


def _must_not_run(*args, **kwargs):
    raise AssertionError("must not run")


def _probe_answers(value, seen=None):
    def fake(endpoint, timeout=2.0):
        if seen is not None:
            seen.append(endpoint)
        return value
    return fake


def test_run_import_takes_chunk_and_batch_sizes_not_importers_or_execution():
    params = inspect.signature(run_import).parameters
    assert "importers" not in params and "execution" not in params
    assert params["chunk_size_mb"].default is None
    assert params["batch_size"].default is None


def test_a_validation_error_stops_before_any_sink_is_built(tmp_path, capsys):
    cfg = _events(tmp_path, bad_date_at=3)
    built = []
    message = "Data validation failed: 1 problem(s) in 1 group(s); nothing was written."
    with pytest.raises(DataValidationError, match=re.escape(message)):
        run_import(cfg, sink_factories=_factories(built=built))
    assert built == []
    out = capsys.readouterr().out
    assert "Data validation problems" in out
    assert "not_convertible" in out and "2023-02-30" in out


def test_a_foreign_key_to_a_column_that_is_not_the_key_stops_before_any_sink_is_built(tmp_path):
    _write_csv(tmp_path / "u.csv", ["uid", "email"], [(1, "a@x"), (2, "b@x")])
    _write_csv(tmp_path / "o.csv", ["oid", "email"], [(1, "a@x"), (2, "b@x")])
    cfg = _config_file(tmp_path, {
        "sources": {"u": "u.csv", "o": "o.csv"},
        "postgres": {
            "entities": {
                "users": {"source": "u", "columns": {"uid": {"is_key": True}, "email": {}}},
                "orders": {"source": "o", "columns": {"oid": {"is_key": True}, "email": {}}},
            },
            "relationships": {"r": {"from": "orders", "to": "users", "foreign_key": "email"}},
        },
    })
    built = []
    with pytest.raises(MappingError, match="not the key of entity 'users'"):
        run_import(cfg, sink_factories=_factories(built=built))
    assert built == []


@pytest.mark.parametrize("dbms", ["mongodb", "neo4j"])
def test_an_integer_beyond_64_bits_stops_before_any_sink_is_built(tmp_path, dbms):
    _write_csv(tmp_path / "ev.csv", ["id", "n"], [(1, 5), (2, 12345678901234567890)])
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}, "n": {}},
        }}},
        dbms: {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}, "n": {}},
        }}},
    })
    built = []
    with pytest.raises(DataValidationError, match="nothing was written"):
        run_import(cfg, sink_factories=_factories(built=built))
    assert built == []


class _FailingSink(_FakeSink):
    def write_batch(self, partition_name, binding, batch):
        raise RuntimeError("the DBMS went away")


def test_a_write_failure_names_the_failed_dbms_and_those_already_written(tmp_path):
    cfg = _events(tmp_path)
    written = []
    factories = {**_factories(written), "redis": lambda cfg: _FailingSink("redis", written)}
    with pytest.raises(ImportExecutionError) as exc:
        run_import(cfg, sink_factories=factories, rollback=False)
    assert str(exc.value) == (
        "Write to redis failed (RuntimeError: the DBMS went away); already written: postgres; "
        "redis may be partly written."
    )
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert written == [("postgres", "events", 10)]


def test_a_write_failure_of_the_first_dbms_says_nothing_was_written_before(tmp_path):
    cfg = _events(tmp_path)
    factories = {**_factories(), "postgres": lambda cfg: _FailingSink("postgres", [])}
    with pytest.raises(ImportExecutionError, match=r"already written: none;"):
        run_import(cfg, sink_factories=factories)


def test_a_business_error_of_a_sink_is_not_wrapped(tmp_path):
    cfg = _events(tmp_path)

    def refusing(dbms_cfg):
        raise ImportExecutionError("Redis connection failed: refused")

    with pytest.raises(ImportExecutionError) as exc:
        run_import(cfg, sink_factories={**_factories(), "redis": refusing}, rollback=False)
    assert str(exc.value) == "Redis connection failed: refused"


def test_steps_run_in_order(tmp_path, monkeypatch, capsys):
    cfg = _events(tmp_path)
    calls = []

    def spy(label, real):
        def wrapper(*args, **kwargs):
            calls.append((label, kwargs.get("on_batch", "-")))
            return real(*args, **kwargs)
        return wrapper

    for name, label in [
        ("read_source_headers", "headers"), ("validate_headers", "mappings"),
        ("_require_dbms", "dbms"), ("plan_import", "infer"),
        ("validate_data", "validate"), ("run_stream_import", "write"),
    ]:
        monkeypatch.setattr(runner, name, spy(label, getattr(runner, name)))

    run_import(cfg, sink_factories=_factories())

    assert [label for label, _ in calls] == [
        "headers", "mappings", "dbms", "infer", "validate", "write",
    ]
    on_batch = dict(calls)
    assert on_batch["validate"] is None  # the data display hangs off the write only
    assert on_batch["write"] is not None
    out = capsys.readouterr().out
    labels = ["Load config", "Check sources", "Validate mappings", "Check DBMS",
              "Infer types", "Validate data", "Write"]
    positions = [out.index(f"→ {label}") for label in labels]
    assert positions == sorted(positions)
    assert "mode: import" in out and "execution" not in out


def test_header_error_stops_before_the_dbms_check(tmp_path, monkeypatch):
    _write_csv(tmp_path / "ev.csv", ["id"], [(1,)])
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}, "missing": {}},
        }}},
    })
    monkeypatch.setattr(runner, "_require_dbms", _must_not_run)
    monkeypatch.setattr(runner, "plan_import", _must_not_run)
    with pytest.raises(MappingError, match="unknown column: missing"):
        run_import(cfg, sink_factories=_factories())


def test_dry_run_reads_the_data_and_never_checks_the_dbms(tmp_path, monkeypatch):
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _must_not_run)
    monkeypatch.setattr(runner, "_require_dbms", _must_not_run)
    monkeypatch.setattr(runner, "run_stream_import", _must_not_run)

    run_import(CFG, dry_run=True, only=["postgres"])

    cfg = _events(tmp_path, bad_date_at=3)
    with pytest.raises(DataValidationError, match="nothing was written"):
        run_import(cfg, dry_run=True)


def test_dry_run_prints_counts_per_dbms(tmp_path, capsys):
    cfg = _events(tmp_path, n=10)

    lines = run_import(cfg, dry_run=True, sample_size=2)

    assert lines == ["[postgres] events: 10 row(s)", "[redis] sessions: 10 row(s)"]
    out = capsys.readouterr().out
    for line in lines:
        assert line in out
    assert "mode: dry-run" in out
    assert "Finished dry-run — nothing was written" in out
    # The sample is that of the validation read: nothing is written in a dry-run.
    assert "postgres · events: 2 of 10 row(s)" in out


def test_zero_row_entity_warns_and_imports(tmp_path, caplog):
    _write_csv(tmp_path / "ev.csv", ["id", "label"], [(1, "a"), (2, "b")])
    _write_csv(tmp_path / "none.csv", ["id", "label"], [])  # header only
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv", "none": "none.csv"},
        "postgres": {"entities": {
            "events": {"source": "ev", "columns": {"id": {"is_key": True}, "label": {}}},
            "nothing": {"source": "none", "columns": {"id": {"is_key": True}, "label": {}}},
        }},
    })
    written = []

    with caplog.at_level(logging.WARNING, logger="polyglotimportcsv.runner"):
        lines = run_import(cfg, sink_factories=_factories(written=written))

    assert "entity postgres/nothing bound to 0 row(s)" in caplog.text
    assert "events bound to 0" not in caplog.text
    assert lines == ["[postgres] events: 2 row(s)"]
    assert written == [("postgres", "events", 2)]


def test_unused_origin_is_noted(tmp_path, capsys):
    _write_csv(tmp_path / "all.csv", ["action", "id"], [
        ("a", 1), ("b", 2), ("c", 3), ("c", 4),
    ])
    cfg = _config_file(tmp_path, {
        "sources": {"all": {"file": "all.csv", "origin_column": True}},
        "postgres": {"entities": {
            "a": {"columns": {"id": {"is_key": True}}},
            "bs": {"source": "b", "columns": {"id": {"is_key": True}}},
        }},
    })

    run_import(cfg, dry_run=True)

    out = capsys.readouterr().out
    assert "origin 'c' (2 row(s)) feeds no entity" in out
    assert "origin 'a'" not in out and "origin 'b'" not in out


def test_count_mismatch_warns_without_failing(tmp_path, monkeypatch, caplog):
    cfg = _events(tmp_path, n=10)
    real = runner.validate_data

    def one_more(plan, **kwargs):
        report, counts = real(plan, **kwargs)
        counts.written["postgres"]["events"] += 1
        return report, counts

    monkeypatch.setattr(runner, "validate_data", one_more)
    with caplog.at_level(logging.WARNING):
        lines = run_import(cfg, sink_factories=_factories())

    assert lines == ["[postgres] events: 10 row(s)", "[redis] sessions: 10 row(s)"]
    warnings = [r.getMessage() for r in caplog.records if "validation read" in r.getMessage()]
    assert warnings == [
        "postgres · events: 10 row(s) written, but the validation read counted 11",
    ]


def test_metrics_have_infer_validate_and_one_write_per_dbms(tmp_path):
    cfg = _events(tmp_path, n=10)
    collector = MetricsCollector()

    run_import(cfg, sink_factories=_factories(), collector=collector, rollback=False)

    assert [(m.dbms, m.entity, m.phase, m.rows) for m in collector.entries()] == [
        ("(sources)", "*", "infer", 10),
        ("(all)", "*", "validate", 10),
        ("postgres", "*", "write", 10),
        ("redis", "*", "write", 10),
    ]
    assert all(m.seconds >= 0 for m in collector.entries())


def test_chunk_and_batch_sizes_reach_the_plan(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    seen = {}
    real = runner.plan_import

    def spy(*args, **kwargs):
        seen.update(chunk_mb=kwargs["chunk_mb"], batch_size=kwargs["batch_size"])
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "plan_import", spy)
    run_import(cfg, dry_run=True, chunk_size_mb=16, batch_size=2048)
    assert seen == {"chunk_mb": 16, "batch_size": 2048}


_AUTO_REASON = "auto: largest source read whole (95.5 MB); 890 MB free"


def _plan_spy(monkeypatch, seen):
    real = runner.plan_import

    def spy(*args, **kwargs):
        seen.update(chunk_mb=kwargs["chunk_mb"], batch_size=kwargs["batch_size"])
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "plan_import", spy)


def test_auto_sizes_are_resolved_logged_and_reach_the_plan(tmp_path, monkeypatch, capsys):
    cfg = _events(tmp_path)
    seen, calls = {}, []
    _plan_spy(monkeypatch, seen)
    monkeypatch.setattr(runner, "available_mb", lambda: 890.0)

    def fake_auto(config, base_dir, dbms_names, overrides, free_mb):
        calls.append(free_mb)
        return AutoChunk(95, _AUTO_REASON)

    monkeypatch.setattr(runner, "auto_chunk_mb", fake_auto)
    run_import(cfg, dry_run=True)
    out = capsys.readouterr().out
    assert seen == {"chunk_mb": 95, "batch_size": 2048}
    assert calls == [890.0]
    assert f"Read block: 95 MB ({_AUTO_REASON})" in out
    assert "Write batch: 2048 rows (auto)" in out


def test_manual_sizes_skip_the_auto_rule(tmp_path, monkeypatch, capsys):
    cfg = _events(tmp_path)

    def fail(*args, **kwargs):
        raise AssertionError("the auto rule ran for manual sizes")

    monkeypatch.setattr(runner, "auto_chunk_mb", fail)
    run_import(cfg, dry_run=True, chunk_size_mb=64, batch_size=4096)
    out = capsys.readouterr().out
    assert "Read block: 64 MB (--chunk-size)" in out
    assert "Write batch: 4096 rows (--batch-size)" in out


def test_benchmark_metadata_records_the_sizes(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    saved = {}
    monkeypatch.setattr(runner, "available_mb", lambda: 890.0)
    monkeypatch.setattr(
        runner, "auto_chunk_mb", lambda *a: AutoChunk(95, _AUTO_REASON)
    )

    def fake_write(collector, meta, *args, **kwargs):
        saved.update(meta)
        return tmp_path / "b.json", tmp_path / "b.csv"

    monkeypatch.setattr(runner.metrics, "write_benchmark_files", fake_write)
    run_import(cfg, dry_run=True, benchmark=True)
    assert saved["chunk_mb"] == 95
    assert saved["chunk_reason"] == _AUTO_REASON
    assert saved["batch_lines"] == 2048
    assert saved["free_memory_mb"] == 890.0


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_default_display_is_a_sample_of_fifty_rows(tmp_path, capsys, dry_run):
    cfg = _events(tmp_path, n=60)
    run_import(cfg, dry_run=dry_run, sink_factories=_factories())
    out = capsys.readouterr().out
    assert "postgres · events: 50 of 60 row(s)" in out
    assert "[50] " in out and "[51] " not in out


_CAST_LOGGER = logging.getLogger("polyglotimportcsv.casting")
_WHEN_WARNING = "column 'when': 1 value(s) could not be cast to datetime and became None"


def _unmapped_cast_fallback(tmp_path):
    """ev.csv with an unmapped ``when`` column holding one impossible date the datetime
    cast turns into None: a cast warning in each read that casts it, not a validation
    error."""
    when = [f"2023-01-{1 + i % 28:02d}" for i in range(10)]
    when[4] = "2023-02-30"
    _write_csv(tmp_path / "ev.csv", ["id", "when"], list(zip(range(10), when)))
    return _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {"source": "ev", "columns": {"id": {"is_key": True}}}}},
    })


def _cast_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == _CAST_LOGGER.name]


def test_the_write_does_not_repeat_the_cast_warnings_of_the_validation_read(tmp_path, caplog):
    cfg = _unmapped_cast_fallback(tmp_path)

    with caplog.at_level(logging.WARNING, logger=_CAST_LOGGER.name):
        run_import(cfg, sink_factories=_factories())

    assert _cast_messages(caplog) == [_WHEN_WARNING]
    assert _CAST_LOGGER.filters == []


def test_a_cast_warning_is_logged_once_per_source_and_column(tmp_path, monkeypatch, caplog):
    # Two DBMS read ev.csv in several blocks; the impossible dates fall in two of them (one
    # value, then two, so the warnings of the blocks differ in their text). The validation
    # read logs that column of that source once, and the write read none of it again.
    when = [f"2023-01-{1 + i % 28:02d}" for i in range(40)]
    when[2] = "2023-02-30"
    when[23] = when[24] = "2023-02-31"
    _write_csv(tmp_path / "ev.csv", ["id", "when"], list(zip(range(40), when)))
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {"source": "ev", "columns": {"id": {"is_key": True}}}}},
        "redis": {"entities": {"sessions": {"source": "ev", "columns": {"id": {"is_key": True}}}}},
    })
    chunk_mb = 0.0003
    assert chunk_rows("ev", tmp_path / "ev.csv", chunk_mb) <= 5  # blocks of a few rows
    logged = []
    real = runner.run_stream_import

    def spy(*args, **kwargs):
        logged.append(len(_cast_messages(caplog)))  # what the validation read logged
        result = real(*args, **kwargs)
        logged.append(len(_cast_messages(caplog)))  # and after the write read
        return result

    monkeypatch.setattr(runner, "run_stream_import", spy)
    with caplog.at_level(logging.WARNING, logger=_CAST_LOGGER.name):
        run_import(cfg, sink_factories=_factories(), chunk_size_mb=chunk_mb)

    assert logged == [1, 1]
    assert "'when'" in _cast_messages(caplog)[0]


def test_a_cast_warning_only_the_write_emits_still_prints(tmp_path, monkeypatch, caplog):
    cfg = _unmapped_cast_fallback(tmp_path)
    new = "column 'other': 2 value(s) could not be cast to float and stayed text"
    real = runner.run_stream_import

    def write_with_a_new_warning(*args, **kwargs):
        _CAST_LOGGER.warning(new)
        return real(*args, **kwargs)  # casts when again: the repeat is dropped

    monkeypatch.setattr(runner, "run_stream_import", write_with_a_new_warning)
    with caplog.at_level(logging.WARNING, logger=_CAST_LOGGER.name):
        run_import(cfg, sink_factories=_factories())

    assert _cast_messages(caplog) == [_WHEN_WARNING, new]


def test_no_cast_filter_or_handler_is_left_when_a_read_fails(tmp_path, monkeypatch):
    handlers = list(_CAST_LOGGER.handlers)
    (tmp_path / "bad").mkdir()
    with pytest.raises(DataValidationError):  # the validation read logs a cast warning, then fails
        run_import(_events(tmp_path / "bad", bad_date_at=3), sink_factories=_factories())
    assert _CAST_LOGGER.filters == [] and _CAST_LOGGER.handlers == handlers

    def write_fails(*args, **kwargs):
        raise RuntimeError("the DBMS went away")

    monkeypatch.setattr(runner, "run_stream_import", write_fails)
    (tmp_path / "ok").mkdir()
    with pytest.raises(RuntimeError, match="went away"):
        run_import(_unmapped_cast_fallback(tmp_path / "ok"), sink_factories=_factories())
    assert _CAST_LOGGER.filters == [] and _CAST_LOGGER.handlers == handlers


def test_a_real_import_stops_before_reading_data_when_a_dbms_is_down(monkeypatch):
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _probe_answers(False))
    monkeypatch.setattr(runner, "plan_import", _must_not_run)
    monkeypatch.setattr(runner, "validate_data", _must_not_run)
    monkeypatch.setattr(runner, "run_stream_import", _must_not_run)
    with pytest.raises(DbmsUnavailableError, match=r"postgres \(down\)"):
        run_import(CFG, only=["postgres"], sink_factories=_factories())


def test_the_write_passes_a_preview_to_the_orchestrator(monkeypatch, capsys):
    """The data display hangs off the write: run_import wires an on_batch."""
    def fake_stream(plan, *, sink_factories, on_batch=None, collector=None, journal=None):
        assert on_batch is not None
        on_batch("redis", "user_session", pd.DataFrame({"id": range(3)}))
        return StreamCounts(written={"redis": {"user_session": 3}},
                            entity_rows={"redis": {"user_session": 3}})

    monkeypatch.setattr(runner, "run_stream_import", fake_stream)
    run_import(CFG, only=["redis"], sample_size=2)
    out = capsys.readouterr().out
    assert "redis · user_session" in out
    assert "2 of 3 row(s)" in out


def test_run_check_targets_follow_only(monkeypatch):
    seen = []
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _probe_answers(True, seen))
    report = run_check(CFG, only=["redis"])
    assert [s.dbms for s in report.statuses] == ["redis"]
    assert seen == [("127.0.0.1", 6379)]
    assert report.ok


def test_run_check_prints_the_table_and_the_start_command(monkeypatch, capsys):
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _probe_answers(False))
    linux = CFG.with_name("dbms_config_linux.json")
    report = run_check(CFG, dbms_config_path=linux, only=["redis", "neo4j"])
    out = capsys.readouterr().out
    assert not report.ok
    assert "Check DBMS" in out
    assert "127.0.0.1:6379" in out
    assert "To start the DBMS that are down, run in a terminal:" in out
    assert "sudo systemctl start redis-server" in out
    assert "sudo systemctl start neo4j" in out
    assert "administrator terminal or sudo" in out


def test_run_check_raises_when_only_matches_no_declared_dbms(monkeypatch):
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _must_not_run)
    with pytest.raises(ConfigError, match=r"No target DBMS to check"):
        run_check(CFG, only=["postgre"])


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_import_raises_when_only_matches_no_declared_dbms(monkeypatch, dry_run):
    monkeypatch.setattr(runner, "read_source_headers", _must_not_run)
    monkeypatch.setattr(runner, "plan_import", _must_not_run)
    with pytest.raises(ConfigError, match=r"No target DBMS to check.*--only selected postgre\."):
        run_import(CFG, only=["postgre"], dry_run=dry_run, sink_factories=_factories())


def test_start_commands_are_never_wrapped(monkeypatch, capsys):
    """A wrapped command would carry a line break into the terminal it is pasted in."""
    monkeypatch.setattr("polyglotimportcsv.dbms_check.probe", _probe_answers(False))
    run_check(CFG, only=["redis"])  # dbms_config.json: a long docker compose line
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if "docker compose -f" in l)
    assert line.rstrip().endswith("up -d --wait redis")


# --- rollback journal ---------------------------------------------------------------


_CONNECTIONS_PG_REDIS = {k: _CONNECTIONS[k] for k in ("postgres", "redis")}


def _header(cfg, run_id="20261205-101010-abcdef", dbms=("postgres",), host=None,
            dbms_config_path=None):
    known = dbms_config_path if dbms_config_path and Path(dbms_config_path).is_file() else None
    merged = load_config(cfg, known)
    targets = {d: target_identity(d, merged[d]) for d in dbms}
    if host is not None:
        targets["postgres"] = {**targets["postgres"], "host": host}
    started = datetime.strptime(run_id[:15], "%Y%m%d-%H%M%S").isoformat()
    return JournalHeader(
        run_id, started, str(cfg), str(dbms_config_path or cfg.with_name("dbms_config.json")),
        list(dbms), targets,
    )


def _running(cfg, **kw):
    """The journal of a run still going on: this test holds its lock."""
    journal = RunJournal.create(journal_root(), _header(cfg, **kw))
    for d in kw.get("dbms", ("postgres",)):
        journal.append(DbmsStarted(d))
        journal.append(BatchImage(d, BeforeImage("rows", "events", ("id",), [(1,)], [])))
    return journal


def _pending(cfg, **kw):
    """The journal of a run that died: nobody holds it."""
    journal = _running(cfg, **kw)
    journal.release()  # also closes the handle, which would keep Windows from removing the folder
    return journal


def _journal_is_empty():
    return not journal_root().exists() or not any(journal_root().iterdir())


class _Boom(_FakeSink):
    def __init__(self, dbms, exc):
        super().__init__(dbms, [])
        self._exc = exc

    def write_batch(self, partition_name, binding, batch):
        raise self._exc


def test_an_import_refuses_to_start_with_a_pending_journal(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg)
    built = []
    with pytest.raises(PendingRollbackError, match="20261205-101010-abcdef.*--rollback"):
        run_import(cfg, sink_factories=_factories(built=built))
    assert built == []


def test_an_import_refuses_to_start_while_another_one_is_running(tmp_path):
    cfg = _events(tmp_path)
    live = _running(cfg)
    built = []
    with pytest.raises(ImportExecutionError,
                       match=r"Another import is running.*20261205-101010-abcdef") as exc:
        run_import(cfg, sink_factories=_factories(built=built))
    assert "--rollback" not in str(exc.value)
    assert built == [] and live.path.exists()
    live.release()


def test_a_pending_journal_blocks_an_import_without_rollback_too(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg)
    with pytest.raises(PendingRollbackError, match="polyglotimportcsv --config .*--rollback"):
        run_import(cfg, sink_factories=_factories(), rollback=False)


def test_a_dry_run_ignores_a_pending_journal_and_creates_none(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg)
    before = sorted(p.name for p in journal_root().iterdir())
    run_import(cfg, dry_run=True)
    assert sorted(p.name for p in journal_root().iterdir()) == before


def test_a_dry_run_creates_no_journal(tmp_path):
    run_import(_events(tmp_path), dry_run=True)
    assert _journal_is_empty()


def test_a_successful_import_removes_its_journal(tmp_path, capsys):
    run_import(_events(tmp_path), sink_factories=_factories())
    assert find_pending(journal_root()) == [] and not any(journal_root().iterdir())
    out = capsys.readouterr().out
    assert "Rollback journal" in out and "bytes, removed" in out


def test_the_journal_header_records_the_run_and_the_targets(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    seen = {}
    real = RunJournal.create.__func__

    def spy(cls, root, header):
        seen["header"] = header
        return real(cls, root, header)

    monkeypatch.setattr(RunJournal, "create", classmethod(spy))
    run_import(cfg, sink_factories=_factories())
    header = seen["header"]
    merged = load_config(cfg)
    assert header.dbms_order == ["postgres", "redis"]
    assert header.targets == {d: target_identity(d, merged[d]) for d in ("postgres", "redis")}
    assert header.config_path == str(cfg.resolve())
    assert header.dbms_config_path == str((tmp_path / "dbms_config.json").resolve())


def test_a_failed_write_is_rolled_back_and_reported(tmp_path, capsys, caplog):
    cfg = _events(tmp_path)
    sinks = {}
    factories = {**_factories(sinks=sinks),
                 "redis": lambda c: _Boom("redis", RuntimeError("boom"))}
    with pytest.raises(ImportExecutionError, match=r"boom.*Rolled back: .*postgres"):
        run_import(cfg, sink_factories=factories)
    assert any(s.undone for s in sinks["postgres"])
    assert find_pending(journal_root()) == []
    assert "partly written — rolling back" in caplog.text
    out = capsys.readouterr().out
    assert "rollback" in out  # the metrics table carries the rollback rows
    assert re.search(r"Rollback journal: \d+ bytes, removed", out)  # spec §6: path and size


def test_a_business_error_other_than_a_write_failure_is_rolled_back_too(tmp_path):
    cfg = _events(tmp_path)
    sinks = {}
    factories = {**_factories(sinks=sinks),
                 "redis": lambda c: _Boom("redis", MappingError("unknown column 'x'"))}
    with pytest.raises(ImportExecutionError, match=r"(?s)unknown column 'x'.*Rolled back: .*postgres"):
        run_import(cfg, sink_factories=factories)
    assert any(s.undone for s in sinks["postgres"])
    assert find_pending(journal_root()) == []


def test_ctrl_c_right_after_the_journal_is_created_still_rolls_back(tmp_path, monkeypatch):
    cfg = _events(tmp_path)

    seen = []

    def interrupt(label, value):
        if label == "Rollback journal" and not seen:  # the first one: the journal was just created
            seen.append(value)
            raise KeyboardInterrupt

    monkeypatch.setattr(runner, "kv", interrupt)
    with pytest.raises(ImportExecutionError, match="Interrupted"):
        run_import(cfg, sink_factories=_factories())
    assert find_pending(journal_root()) == []


def test_ctrl_c_during_the_write_is_rolled_back(tmp_path):
    cfg = _events(tmp_path)
    sinks = {}
    factories = {**_factories(sinks=sinks),
                 "redis": lambda c: _Boom("redis", KeyboardInterrupt())}
    with pytest.raises(ImportExecutionError, match="Interrupted.*Rolled back"):
        run_import(cfg, sink_factories=factories)
    assert any(s.undone for s in sinks["postgres"])
    assert find_pending(journal_root()) == []


def test_a_failed_rollback_leaves_the_journal_pending_and_says_so(tmp_path, capsys):
    cfg = _events(tmp_path)

    class _CannotUndo(_FakeSink):
        def undo_image(self, image):
            raise RuntimeError("cannot undo")

    factories = {**_factories(),
                 "postgres": lambda c: _CannotUndo("postgres", []),
                 "redis": lambda c: _Boom("redis", RuntimeError("boom"))}
    with pytest.raises(ImportExecutionError, match=r"(?s)boom.*Still pending: postgres.*--rollback"):
        run_import(cfg, sink_factories=factories)
    assert len(find_pending(journal_root())) == 1
    assert re.search(r"Rollback journal: \d+ bytes, kept in", capsys.readouterr().out)


def test_a_keyboard_interrupt_during_the_rollback_propagates_and_keeps_the_journal(tmp_path):
    cfg = _events(tmp_path)

    class _Interrupted(_FakeSink):
        def undo_image(self, image):
            raise KeyboardInterrupt

    factories = {**_factories(),
                 "postgres": lambda c: _Interrupted("postgres", []),
                 "redis": lambda c: _Boom("redis", RuntimeError("boom"))}
    with pytest.raises(KeyboardInterrupt):
        run_import(cfg, sink_factories=factories)
    assert len(find_pending(journal_root())) == 1


def test_a_ctrl_c_right_after_a_successful_write_leaves_no_pending_journal(tmp_path, monkeypatch):
    def interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.StreamDataPreview, "finish", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_import(_events(tmp_path), sink_factories=_factories())
    # the write had finished: --rollback must not be offered an import that succeeded
    assert find_journals(journal_root()) == ([], [])


def test_a_journal_that_cannot_be_created_is_a_clear_error(tmp_path, monkeypatch):
    def refuse(cls, root, header):
        raise PermissionError(13, "Access is denied", str(root))

    monkeypatch.setattr(RunJournal, "create", classmethod(refuse))
    built = []
    with pytest.raises(ImportExecutionError, match="rollback journal") as exc:
        run_import(_events(tmp_path), sink_factories=_factories(built=built))
    assert str(journal_root()) in str(exc.value) and built == []


@pytest.mark.parametrize("command", ["import", "rollback"])
def test_a_journal_folder_that_cannot_be_read_is_a_clear_error(tmp_path, monkeypatch, command):
    def refuse(root):
        raise PermissionError(13, "Access is denied", str(root))

    monkeypatch.setattr(runner, "find_journals", refuse)
    cfg = _events(tmp_path)
    with pytest.raises(ImportExecutionError, match="rollback journal folder") as exc:
        if command == "import":
            run_import(cfg, sink_factories=_factories())
        else:
            run_rollback(cfg, sink_factories=_factories())
    assert str(journal_root()) in str(exc.value)


def test_a_failure_without_a_journal_is_not_rolled_back(tmp_path):
    cfg = _events(tmp_path)
    factories = {**_factories(), "redis": lambda c: _Boom("redis", RuntimeError("boom"))}
    with pytest.raises(ImportExecutionError) as exc:
        run_import(cfg, sink_factories=factories, rollback=False)
    assert "Rolled back" not in str(exc.value)


def test_no_rollback_writes_no_journal_and_warns(tmp_path, caplog):
    run_import(_events(tmp_path), sink_factories=_factories(), rollback=False)
    assert "Rollback is off" in caplog.text
    assert not journal_root().exists()


def test_a_journal_that_cannot_be_removed_is_reported_with_its_folder(tmp_path, monkeypatch, capsys, caplog):
    def refuse(self):
        raise PermissionError("locked")

    monkeypatch.setattr(RunJournal, "delete", refuse)
    run_import(_events(tmp_path), sink_factories=_factories())
    assert "bytes, removed" not in capsys.readouterr().out
    assert "could not be removed" in caplog.text and str(journal_root()) in caplog.text


def test_the_benchmark_records_the_journal_size_and_the_rollback_rows(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    saved, records = {}, []

    def fake_write(collector, meta, *a, **k):
        saved.update(meta)
        records.extend(collector.to_records())
        return tmp_path / "b.json", tmp_path / "b.csv"

    monkeypatch.setattr(runner.metrics, "write_benchmark_files", fake_write)
    run_import(cfg, sink_factories=_factories(), benchmark=True)
    assert saved["journal_bytes"] > 0
    assert any(r["phase"] == "journal" for r in records)

    saved.clear(), records.clear()
    factories = {**_factories(), "redis": lambda c: _Boom("redis", RuntimeError("boom"))}
    with pytest.raises(ImportExecutionError):
        run_import(cfg, sink_factories=factories, benchmark=True)
    assert saved["journal_bytes"] > 0
    assert {"journal", "rollback"} <= {r["phase"] for r in records}


def test_run_rollback_refuses_another_target(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg, host="10.0.0.9")
    built = []
    with pytest.raises(ConfigError, match="not the one the interrupted run wrote to"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert len(find_pending(journal_root())) == 1 and built == []


def test_run_rollback_checks_every_journal_before_touching_any_dbms(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg, run_id="20261205-101010-aaaaaa")
    _pending(cfg, run_id="20261205-111111-bbbbbb", host="10.0.0.9")
    built = []
    with pytest.raises(ConfigError, match="not the one the interrupted run wrote to"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == [] and len(find_pending(journal_root())) == 2


def test_run_rollback_refuses_a_dbms_the_config_does_not_have(tmp_path):
    cfg = _events(tmp_path)
    header = _header(cfg)
    RunJournal.create(journal_root(), JournalHeader(
        header.run_id, header.started_at, header.config_path, header.dbms_config_path,
        ["mongodb"], {"mongodb": {"uri": "mongodb://127.0.0.1:27017", "database": "t"}},
    ))
    built = []
    with pytest.raises(ConfigError, match="not the one the interrupted run wrote to"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == []


def test_run_rollback_never_undoes_a_running_import(tmp_path):
    cfg = _events(tmp_path)
    live = _running(cfg)
    built = []
    with pytest.raises(ImportExecutionError, match=r"running.*20261205-101010-abcdef"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == [] and live.path.exists()
    live.release()
    assert [r.ok for r in run_rollback(cfg, sink_factories=_factories(built=built))] == [True]
    assert built == ["postgres"] and _journal_is_empty()


def test_run_rollback_with_nothing_pending_is_a_no_op(tmp_path, capsys):
    built = []
    assert run_rollback(_events(tmp_path), sink_factories=_factories(built=built)) == []
    assert "Nothing to roll back" in capsys.readouterr().out and built == []


def test_run_rollback_undoes_every_pending_journal_newest_first(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg, run_id="20261205-101010-aaaaaa")
    j2 = _pending(cfg, run_id="20261205-111111-bbbbbb")
    order = []

    def build(dbms_cfg):
        order.append(find_pending(journal_root())[-1].header.run_id)
        return _FakeSink("postgres", [])

    results = run_rollback(cfg, sink_factories={"postgres": build})
    assert [r.ok for r in results] == [True, True]
    assert order == ["20261205-111111-bbbbbb", "20261205-101010-aaaaaa"]
    assert not j2.path.exists() and _journal_is_empty()


def test_run_rollback_fails_when_a_dbms_stays_pending(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg)

    def refuse(dbms_cfg):
        raise ConnectionError("refused")

    with pytest.raises(ImportExecutionError, match=r"(?s)Still pending: postgres.*--rollback"):
        run_rollback(cfg, sink_factories={"postgres": refuse})
    assert len(find_pending(journal_root())) == 1


def test_run_rollback_uses_the_connection_file_of_the_journal(tmp_path):
    cfg = _events(tmp_path)
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps({"version": 1, **_CONNECTIONS_PG_REDIS}), encoding="utf-8")
    (tmp_path / "dbms_config.json").write_text(
        json.dumps({"version": 1, **_CONNECTIONS_PG_REDIS, "postgres": {"connection": {"host": "10.0.0.9"}}}),
        encoding="utf-8",
    )
    _pending(cfg, dbms_config_path=other)
    # the default file points elsewhere, the registered one matches: the registered one wins
    results = run_rollback(cfg, sink_factories=_factories())
    assert [r.ok for r in results] == [True]


def test_run_rollback_falls_back_to_the_default_when_the_registered_file_is_gone(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg, dbms_config_path=tmp_path / "gone.json")
    results = run_rollback(cfg, sink_factories=_factories())
    assert [r.ok for r in results] == [True]


def test_an_explicit_connection_file_beats_the_one_of_the_journal(tmp_path):
    cfg = _events(tmp_path)
    other = tmp_path / "elsewhere.json"
    other.write_text(
        json.dumps({"version": 1, **_CONNECTIONS_PG_REDIS, "postgres": {"connection": {"host": "10.0.0.9"}}}),
        encoding="utf-8")
    _pending(cfg)  # registered: the default file, host 127.0.0.1
    with pytest.raises(ConfigError, match="not the one the interrupted run wrote to"):
        run_rollback(cfg, dbms_config_path=other, sink_factories=_factories())


def test_a_journal_that_cannot_be_removed_after_the_rollback_is_reported(tmp_path, monkeypatch, caplog):
    cfg = _events(tmp_path)
    journal = _pending(cfg)

    def refuse(self):
        raise PermissionError("locked")

    monkeypatch.setattr(RunJournal, "delete", refuse)
    run_rollback(cfg, sink_factories=_factories())
    assert "could not be removed" in caplog.text and str(journal.path) in caplog.text
