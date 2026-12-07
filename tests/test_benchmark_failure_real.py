"""The injected failure against the real engine, and the journal size in the results.

The fake-sink tests of test_benchmark_runner.py drive ``write_batch`` by hand; here
``run_import`` does the batch counting, so the "does the fault fire at this size"
precondition is the engine's own. Sinks are the fakes of test_runner.py.
"""

import csv

import pytest

from polyglotimportcsv import benchmark_runner as brun
from polyglotimportcsv.benchmark_results import median_results, write_consolidated
from polyglotimportcsv.runner import run_import
from polyglotimportcsv.undo_journal import journal_root

from test_runner import _events, _factories  # noqa: E402

_BATCH = 512  # the smallest write batch: 1000 rows are two batches, 500 are one


def _matrix(tmp_path, monkeypatch, rows, **kw):
    cfg = _events(tmp_path, n=rows)  # postgres and redis: 'middle' is redis
    monkeypatch.setattr(brun, "default_sink_factories", _factories)

    def importer(config_path, **kwargs):
        return run_import(
            cfg, sink_factories=kwargs.get("sink_factories") or _factories(), collector=kwargs["collector"],
            batch_size=kwargs["batch_size"], rollback=kwargs["rollback"], show_data=False,
        )

    params = dict(
        sizes=[rows], modes=["multi"], repetitions=1, batch_sizes=[_BATCH],
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path / "data",
        seed=42, only=None, cleaners={}, importer=importer,
        load_cfg=lambda c, s: {"postgres": {}, "redis": {}},
        generate=lambda out_dir, rows, seed, mode, value_seed=None: None,
    )
    params.update(kw)
    return brun.run_matrix(**params)


def _no_pending_journal():
    return not journal_root().exists() or not any(journal_root().iterdir())


def test_the_middle_failure_fires_when_the_dbms_gets_a_second_batch(tmp_path, monkeypatch):
    runs = _matrix(tmp_path, monkeypatch, 1000, failure="middle")
    phases = {(r["dbms"], r["phase"]) for r in runs[0]["records"]}
    assert ("redis", "rollback") in phases
    assert _no_pending_journal()


def test_the_middle_failure_on_a_size_of_one_batch_is_a_clear_error(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match=r"size 500 is too small for it"):
        _matrix(tmp_path, monkeypatch, 500, failure="middle")


def test_the_journal_size_goes_from_the_import_to_the_results_csv(tmp_path, monkeypatch):
    runs = _matrix(tmp_path, monkeypatch, 1000, rollback_modes=(True, False))
    with_journal, without = runs
    assert with_journal["journal_bytes"] > 0 and without["journal_bytes"] == 0
    results = median_results(runs)
    assert {(r["rollback"], r["journal_bytes"] > 0) for r in results} == {(True, True), (False, False)}
    _, csv_path = write_consolidated(results, {"timestamp": "t"}, out_dir=tmp_path / "out")
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    assert {(r["rollback"], float(r["journal_bytes"]) > 0) for r in rows} == {
        ("True", True), ("False", False)}


def test_a_rolled_back_run_reports_the_journal_size_at_rollback_time(tmp_path, monkeypatch):
    (run,) = _matrix(tmp_path, monkeypatch, 1000, failure="middle")
    assert run["journal_bytes"] > 0
    assert _no_pending_journal()
