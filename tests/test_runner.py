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
from polyglotimportcsv import undo_journal as uj
from polyglotimportcsv.business_exception import JournalCorruptError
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

    def abort(self):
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
        ("postgres", "*", "check", 0),
        ("redis", "*", "check", 0),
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


#: Keeps every row, the impossible dates too: a filter column is cast, but only a mapped
#: column that does not convert is a validation error.
_WHEN_FILTER = [{"column": "when", "operator": "!=", "value": "2000-01-01"}]


def _unmapped_cast_fallback(tmp_path):
    """ev.csv with a ``when`` column that is filtered on but not mapped, holding one
    impossible date the datetime cast turns into None: a cast warning in each read that
    casts it, not a validation error."""
    when = [f"2023-01-{1 + i % 28:02d}" for i in range(10)]
    when[4] = "2023-02-30"
    _write_csv(tmp_path / "ev.csv", ["id", "when"], list(zip(range(10), when)))
    return _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}}, "filters": _WHEN_FILTER}}},
    })


def test_an_unmapped_column_is_not_cast(tmp_path, caplog):
    """Nothing reads it, so it costs no cast and its impossible date no warning."""
    when = [f"2023-01-{1 + i % 28:02d}" for i in range(10)]
    when[4] = "2023-02-30"
    _write_csv(tmp_path / "ev.csv", ["id", "when"], list(zip(range(10), when)))
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {"source": "ev", "columns": {"id": {"is_key": True}}}}},
    })
    with caplog.at_level(logging.WARNING, logger=_CAST_LOGGER.name):
        run_import(cfg, sink_factories=_factories())
    assert _cast_messages(caplog) == []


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
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}}, "filters": _WHEN_FILTER}}},
        "redis": {"entities": {"sessions": {
            "source": "ev", "columns": {"id": {"is_key": True}}, "filters": _WHEN_FILTER}}},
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


def test_the_check_prints_starting_and_refused_with_their_hints(tmp_path, monkeypatch, capsys):
    from redis.exceptions import AuthenticationError

    def login(dbms, entry, timeout=5.0):
        if dbms == "redis":
            raise AuthenticationError("invalid password")
        raise OSError("reset")

    monkeypatch.setattr("polyglotimportcsv.dbms_check.login", login)
    with pytest.raises(DbmsUnavailableError, match=r"postgres \(starting\).*redis \(refused\)"):
        run_import(_events(tmp_path), sink_factories=_factories())
    out = capsys.readouterr().out
    assert "starting" in out and "refused" in out
    assert "Not ready yet:" in out and "Fix the connection settings in" in out
    assert "postgres: accepts connections but is not ready yet (reset)" in out


def test_an_import_records_a_check_phase_per_dbms(tmp_path):
    collector = MetricsCollector()
    run_import(_events(tmp_path), sink_factories=_factories(), collector=collector)
    checks = [m for m in collector.entries() if m.phase == "check"]
    assert sorted(m.dbms for m in checks) == ["postgres", "redis"]
    assert all(m.rows == 0 and m.entity == "*" and m.seconds >= 0 for m in checks)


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
        # the rollback holds every journal it undoes: they count as running meanwhile
        order.append(find_journals(journal_root())[1][-1].header.run_id)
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


# --- project 6: the rollback locks its journals; corrupt and unreadable journals ---


def _hold_as_rollback(journal):
    """Another --rollback holding ``journal``: locked, with its marker."""
    other = RunJournal.open(journal.path)
    assert other.try_lock()
    other.mark_rolling_back()
    return other


def _corrupt(journal):
    """Zero the payload of the first record; more records follow, so it is corruption."""
    entries = journal.path / "entries.bin"
    data = bytearray(entries.read_bytes())
    (size,) = uj._LEN.unpack(data[:8])
    data[8:8 + size] = b"\x00" * size
    entries.write_bytes(bytes(data))


def test_run_rollback_refuses_while_another_rollback_holds_a_journal(tmp_path):
    cfg = _events(tmp_path)
    j = _pending(cfg)
    other = _hold_as_rollback(j)
    built = []
    with pytest.raises(ImportExecutionError, match="Another rollback is running"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == []
    other.release()
    assert [r.ok for r in run_rollback(cfg, sink_factories=_factories(built=built))] == [True]
    assert built == ["postgres"] and _journal_is_empty()


def test_an_import_refuses_while_a_rollback_runs_with_the_rollback_wording(tmp_path):
    cfg = _events(tmp_path)
    other = _hold_as_rollback(_pending(cfg))
    built = []
    with pytest.raises(ImportExecutionError, match="Another rollback is running"):
        run_import(cfg, sink_factories=_factories(built=built))
    assert built == []
    other.release()


def test_run_rollback_skips_a_journal_another_rollback_just_finished(tmp_path, monkeypatch):
    import shutil

    cfg = _events(tmp_path)
    old = _pending(cfg, run_id="20261205-101010-aaaaaa")
    _pending(cfg, run_id="20261205-111111-bbbbbb")
    real = RunJournal.try_lock

    def racing(self):
        if self.header.run_id == old.header.run_id:
            shutil.rmtree(self.path)  # the other --rollback finished it and deleted it
            return False
        return real(self)

    monkeypatch.setattr(RunJournal, "try_lock", racing)
    built = []
    results = run_rollback(cfg, sink_factories=_factories(built=built))
    assert [r.ok for r in results] == [True] and built == ["postgres"]
    assert _journal_is_empty()


def _assert_pending_and_unmarked(journal):
    pending, running = find_journals(journal_root())
    assert [j.header.run_id for j in pending] == [journal.header.run_id] and running == []
    assert not (journal.path / uj.ROLLING_BACK).exists()


def test_run_rollback_releases_every_lock_after_success_failure_and_error(tmp_path):
    cfg = _events(tmp_path)
    j = _pending(cfg)
    run_rollback(cfg, sink_factories=_factories())
    assert not j.path.exists()

    j = _pending(cfg)

    def refuse(dbms_cfg):
        raise ConnectionError("refused")

    with pytest.raises(ImportExecutionError, match="Still pending"):
        run_rollback(cfg, sink_factories={"postgres": refuse})
    _assert_pending_and_unmarked(j)

    class _Broken(dict):
        def __getitem__(self, key):
            raise RuntimeError("factories broke")

    with pytest.raises(ImportExecutionError, match="Still pending"):
        run_rollback(cfg, sink_factories=_Broken(postgres=None))
    _assert_pending_and_unmarked(j)

    def explode(*args, **kwargs):
        raise RuntimeError("bug")

    import polyglotimportcsv.runner as runner_module
    real = runner_module.rollback_run
    runner_module.rollback_run = explode
    try:
        with pytest.raises(RuntimeError, match="bug"):
            run_rollback(cfg, sink_factories=_factories())
    finally:
        runner_module.rollback_run = real
    _assert_pending_and_unmarked(j)


@pytest.mark.parametrize("where", ["try_lock", "mark_rolling_back"])
def test_a_journal_that_cannot_be_locked_or_marked_is_a_business_error(tmp_path, monkeypatch, where):
    cfg = _events(tmp_path)
    first = _pending(cfg, run_id="20261205-101010-aaaaaa")
    second = _pending(cfg, run_id="20261205-111111-bbbbbb")
    real = getattr(RunJournal, where)

    def denied(self):
        if self.header.run_id == second.header.run_id:
            raise PermissionError("access denied")
        return real(self)

    monkeypatch.setattr(RunJournal, where, denied)
    built = []
    with pytest.raises(ImportExecutionError, match="access denied") as e:
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert str(second.path) in str(e.value) and "Nothing was rolled back" in str(e.value)
    assert built == []
    monkeypatch.setattr(RunJournal, where, real)
    pending, running = find_journals(journal_root())
    assert len(pending) == 2 and running == []
    assert not (first.path / uj.ROLLING_BACK).exists()


def test_run_rollback_undoes_newer_journals_and_stops_at_the_corrupt_one(tmp_path):
    cfg = _events(tmp_path)
    oldest = _pending(cfg, run_id="20261205-101010-aaaaaa")
    middle = _pending(cfg, run_id="20261205-111111-bbbbbb")
    newest = _pending(cfg, run_id="20261205-121212-cccccc")
    _corrupt(middle)
    before = (middle.path / "entries.bin").read_bytes()
    built = []
    with pytest.raises(ImportExecutionError) as e:
        run_rollback(cfg, sink_factories=_factories(built=built))
    msg = str(e.value)
    assert built == ["postgres"] and not newest.path.exists()
    assert [j.header.run_id for j in find_pending(journal_root())] == [
        oldest.header.run_id, middle.header.run_id]
    assert "corrupt at byte 0" in msg and "run 20261205-111111-bbbbbb cannot be rolled back" in msg
    assert "1 newer run(s) were rolled back" in msg and "1 older run(s) still pending" in msg
    assert "move that folder" in msg and str(middle.path) in msg
    assert (middle.path / "entries.bin").read_bytes() == before
    assert not (middle.path / uj.ROLLING_BACK).exists()


def test_a_corrupt_newest_journal_undoes_nothing(tmp_path):
    cfg = _events(tmp_path)
    _pending(cfg, run_id="20261205-101010-aaaaaa")
    newest = _pending(cfg, run_id="20261205-111111-bbbbbb")
    _corrupt(newest)
    built = []
    with pytest.raises(ImportExecutionError, match="corrupt at byte") as e:
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == [] and len(find_pending(journal_root())) == 2
    assert "newer run(s)" not in str(e.value) and "1 older run(s) still pending" in str(e.value)


def test_moving_the_corrupt_folder_out_unblocks_imports(tmp_path, capsys):
    import shutil

    cfg = _events(tmp_path)
    j = _pending(cfg)
    _corrupt(j)
    with pytest.raises(ImportExecutionError, match="move that folder"):
        run_rollback(cfg, sink_factories=_factories())
    shutil.move(str(j.path), str(tmp_path / "aside"))
    run_import(cfg, sink_factories=_factories())
    capsys.readouterr()
    assert run_rollback(cfg, sink_factories=_factories()) == []
    assert "Nothing to roll back" in capsys.readouterr().out
    assert (tmp_path / "aside" / "entries.bin").exists()


def test_run_rollback_reports_an_unreadable_journal_before_touching_any_dbms(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    j = _pending(cfg)

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(RunJournal, "refs", denied)
    built = []
    with pytest.raises(ImportExecutionError, match="cannot be read: denied"):
        run_rollback(cfg, sink_factories=_factories(built=built))
    assert built == []
    _assert_pending_and_unmarked(j)


def test_an_import_whose_journal_is_corrupt_when_it_rolls_back_says_how_to_go_on(tmp_path, monkeypatch):
    cfg = _events(tmp_path)

    def failing(dbms):
        return lambda dbms_cfg: _FailingSink(dbms, [])

    def corrupt(self):
        raise JournalCorruptError(self.path / "entries.bin", 8)

    monkeypatch.setattr(RunJournal, "refs", corrupt)
    factories = {d: failing(d) for d in ("postgres", "redis")}
    with pytest.raises(ImportExecutionError, match="move that folder") as e:
        run_import(cfg, sink_factories=factories)
    assert "corrupt at byte 8" in str(e.value)
    pending, running = find_journals(journal_root())
    assert len(pending) == 1 and running == []


def _no_space(self):
    raise OSError(28, "No space left on device")


def test_a_done_marker_that_cannot_be_written_still_finishes_the_import(tmp_path, monkeypatch, capsys, caplog):
    cfg = _events(tmp_path)
    monkeypatch.setattr(RunJournal, "mark_done", _no_space)
    sinks = {}
    lines = run_import(cfg, sink_factories=_factories(sinks=sinks))
    assert lines and _journal_is_empty()
    assert all(s.undone == () for group in sinks.values() for s in group)
    out = capsys.readouterr().out
    assert "could not be marked finished" in out + caplog.text
    assert "bytes, removed" in out and "Finished import" in out


def test_a_journal_that_can_be_neither_finalized_nor_removed_is_rolled_back(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    monkeypatch.setattr(RunJournal, "mark_done", _no_space)
    real_delete = RunJournal.delete
    calls = []

    def locked_once(self):
        calls.append(self.path)
        if len(calls) == 1:
            self.release()
            raise OSError("locked")
        real_delete(self)

    monkeypatch.setattr(RunJournal, "delete", locked_once)
    sinks = {}
    with pytest.raises(ImportExecutionError, match="could not be finalized"):
        run_import(cfg, sink_factories=_factories(sinks=sinks))
    assert any(s.undone for group in sinks.values() for s in group)


def _refuse_header_unlink(monkeypatch, times=None):
    """``Path.unlink`` refuses ``header.json`` (``times`` times, or always); returns the refusals."""
    unlink = Path.unlink
    refused = []

    def refuse(self, *a, **k):
        if self.name == "header.json" and (times is None or len(refused) < times):
            refused.append(self)
            raise PermissionError("locked")
        return unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    return refused


def _probe_lock(folder):
    """Whether another handle can take the lock of ``folder`` now (released at once)."""
    probe = RunJournal.open(folder)
    free = probe.try_lock()
    probe.release()
    return free


def test_the_automatic_rollback_runs_with_the_journal_locked(tmp_path, monkeypatch):
    # Neither finalized nor removed: the journal is rolled back by its own import, and
    # no other process may take it for an interrupted one meanwhile.
    cfg = _events(tmp_path)
    monkeypatch.setattr(RunJournal, "mark_done", _no_space)
    refused = _refuse_header_unlink(monkeypatch, times=1)
    real, seen = runner.rollback_run, []

    def spy(journal, *a, **k):
        seen.append(_probe_lock(journal.path))
        return real(journal, *a, **k)

    monkeypatch.setattr(runner, "rollback_run", spy)
    with pytest.raises(ImportExecutionError, match="could not be finalized"):
        run_import(cfg, sink_factories=_factories())
    assert refused and seen == [False]


def test_a_journal_that_cannot_be_removed_after_success_is_released(tmp_path, monkeypatch):
    cfg = _events(tmp_path)
    _refuse_header_unlink(monkeypatch)
    real, seen = runner._print_summary, []

    def probe(*a, **k):
        (folder,) = [p for p in journal_root().iterdir() if p.is_dir()]
        seen.append(_probe_lock(folder))
        return real(*a, **k)

    monkeypatch.setattr(runner, "_print_summary", probe)
    assert run_import(cfg, sink_factories=_factories())
    assert seen == [True]


_ROLLBACK_CHILD = """
import sys
from polyglotimportcsv.undo_journal import RunJournal
journal = RunJournal.open(sys.argv[1])
assert journal.try_lock()
journal.mark_rolling_back()
print("ready", flush=True)
sys.stdin.readline()
"""


def test_rollback_refuses_while_another_process_rolls_back(tmp_path):
    import os
    import subprocess
    import sys
    import time

    cfg = _events(tmp_path)
    j = _pending(cfg)
    src = str(Path(runner.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    child = subprocess.Popen([sys.executable, "-c", _ROLLBACK_CHILD, str(j.path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True)
    built = []
    try:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(ImportExecutionError, match="Wait for it to finish"):
            run_rollback(cfg, sink_factories=_factories(built=built))
        assert built == [] and len(find_journals(journal_root())[1]) == 1
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    deadline = time.monotonic() + 10  # Windows lets go of the lock a little late
    while not _probe_lock(j.path) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert [r.ok for r in run_rollback(cfg, sink_factories=_factories(built=built))] == [True]
    assert built == ["postgres"] and _journal_is_empty()


# --- target schema check before the first write (robustness, project 5) ---

from polyglotimportcsv import reporting  # noqa: E402
from polyglotimportcsv.business_exception import TargetSchemaError  # noqa: E402
from polyglotimportcsv.target_schema import TableDifferences  # noqa: E402


class _SchemaSink(_FakeSink):
    """A fake whose ``schema_differences`` answers from ``diffs`` and records what it was asked."""

    def __init__(self, dbms, diffs=None, asked=None):
        super().__init__(dbms, [])
        self.diffs = diffs or {}
        self.asked = asked if asked is not None else []

    def schema_differences(self, partition_name, binding):
        self.asked.append(partition_name)
        return self.diffs.get(partition_name)


def _raising_factory(dbms_cfg):
    raise AssertionError("the schema sink must not be built")


def test_schema_mismatch_stops_before_the_journal_and_any_write(tmp_path, caplog):
    cfg = _events(tmp_path)
    written = []
    diffs = {"events": TableDifferences(
        "postgres", '"public"."events"', ["column a missing", "column b missing"])}
    with caplog.at_level(logging.ERROR), pytest.raises(TargetSchemaError) as exc:
        run_import(cfg, sink_factories=_factories(written),
                   schema_factories={"postgres": lambda c: _SchemaSink("postgres", diffs)})
    assert str(exc.value) == (
        "Target schema check failed: 2 difference(s) in 1 table(s); nothing was written.")
    assert written == []
    assert find_pending(journal_root()) == []
    assert 'postgres "public"."events": column a missing; column b missing' in caplog.text


def test_schema_check_passes_and_the_import_goes_on(tmp_path, capsys):
    cfg = _events(tmp_path)
    written = []
    run_import(cfg, sink_factories=_factories(written),
               schema_factories={"postgres": lambda c: _SchemaSink("postgres")})
    assert ("postgres", "events", 10) in written
    out = capsys.readouterr().out
    assert out.index("→ Validate data") < out.index("→ Check target schema") < out.index("→ Write")


def test_the_schema_check_is_timed(tmp_path):
    cfg = _events(tmp_path)
    collector = MetricsCollector()
    run_import(cfg, sink_factories=_factories(), collector=collector,
               schema_factories={"postgres": lambda c: _SchemaSink("postgres")})
    (rec,) = [r for r in collector.to_records() if r["phase"] == "schema"]
    assert rec["dbms"] == "(targets)" and rec["rows"] == 0 and rec["seconds"] >= 0


def test_schema_check_covers_every_each_partition(tmp_path):
    region = ["1" if i % 2 else "2" for i in range(10)]
    _write_csv(tmp_path / "ev.csv", ["id", "region"], list(zip(range(10), region)))
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "postgres": {"entities": {"events": {
            "source": "ev", "columns": {"id": {"is_key": True}, "region": {}},
            "filters": [{"column": "region", "operator": "each"}],
        }}},
    })
    asked = []
    diffs = {"events_2": TableDifferences("postgres", '"public"."events_2"', ["column x missing"])}
    with pytest.raises(TargetSchemaError):
        run_import(cfg, sink_factories=_factories(),
                   schema_factories={"postgres": lambda c: _SchemaSink("postgres", diffs, asked)})
    assert sorted(asked) == ["events_1", "events_2"]


def test_schema_check_is_skipped_in_dry_run_and_when_sinks_are_injected(tmp_path, monkeypatch, capsys):
    cfg = _events(tmp_path)
    run_import(cfg, dry_run=True, schema_factories={"postgres": _raising_factory})
    monkeypatch.setattr(runner, "check_target_schema", _must_not_run)
    run_import(cfg, sink_factories=_factories())
    assert "Check target schema" not in capsys.readouterr().out


def test_schema_check_step_is_absent_without_postgres_or_cassandra(tmp_path, capsys):
    _write_csv(tmp_path / "ev.csv", ["id"], [(1,), (2,)])
    cfg = _config_file(tmp_path, {
        "sources": {"ev": "ev.csv"},
        "redis": {"entities": {"sessions": {"source": "ev", "columns": {"id": {"is_key": True}}}}},
    })
    run_import(cfg, sink_factories=_factories(), schema_factories={"redis": _raising_factory})
    assert "Check target schema" not in capsys.readouterr().out


def test_secret_does_not_leak_when_the_import_rolls_back(tmp_path, monkeypatch, capsys):
    secret = "s3cr3t-pic"
    monkeypatch.setenv("PIC_T_SECRET", secret)
    cfg = _events(tmp_path)
    (tmp_path / "dbms_config.json").write_text(json.dumps({"version": 1,
        "postgres": {"connection": {"host": "127.0.0.1", "password": "${PIC_T_SECRET}"}},
        "redis": {"connection": {"host": "127.0.0.1"}}}), encoding="utf-8")
    log = tmp_path / "debug.log"
    monkeypatch.delenv("POLYGLOT_NO_LOG", raising=False)
    monkeypatch.setenv("POLYGLOT_DEBUG_LOG", str(log))
    reporting.setup_reporting(logging.DEBUG)
    seen = {}

    def postgres(dbms_cfg):
        seen["password"] = dbms_cfg["connection"]["password"]
        return _FakeSink("postgres", [])

    journal_bytes = []

    class _PeekingFailingSink(_FailingSink):
        """Reads the journal while it is live, then fails the write."""

        def write_batch(self, partition_name, binding, batch):
            for path in journal_root().rglob("*"):
                try:
                    journal_bytes.append(path.read_bytes())
                except OSError:  # a directory, or the lock file Windows keeps locked
                    pass
            return super().write_batch(partition_name, binding, batch)

    factories = {**_factories(), "postgres": postgres,
                 "redis": lambda c: _PeekingFailingSink("redis", [])}
    with pytest.raises(ImportExecutionError, match="Rolled back"):
        run_import(cfg, sink_factories=factories)
    reporting.reset()
    assert seen["password"] == secret  # the variable did reach the connection
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    assert log.is_file() and secret not in log.read_text(encoding="utf-8")
    journal_bytes.extend(p.read_bytes() for p in journal_root().rglob("*") if p.is_file())
    assert journal_bytes, "the live journal should have been read"
    assert all(secret.encode() not in b for b in journal_bytes)


def test_a_driver_error_during_the_schema_check_is_a_business_error(tmp_path):
    import psycopg2

    def refused(dbms_cfg):
        raise psycopg2.OperationalError('FATAL:  password authentication failed for user "app"')

    cfg = _events(tmp_path)
    written = []
    with pytest.raises(ImportExecutionError, match=(
            r"^Target schema check on postgres failed \(OperationalError: FATAL:  password "
            r'authentication failed for user "app"\); nothing was written\.$')):
        run_import(cfg, sink_factories=_factories(written), schema_factories={"postgres": refused})
    assert written == [] and find_pending(journal_root()) == []
