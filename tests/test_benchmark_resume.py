"""Resuming an interrupted matrix from its checkpoint.

A full matrix runs for tens of minutes; a crash on run N used to mean re-measuring
the N-1 runs that already succeeded.
"""

import json
import sys
from pathlib import Path

import pytest

from polyglotimportcsv import benchmark_runner as brun

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_benchmarks as rb  # noqa: E402


def _labeled(size, mode, chunk_mb, repetition, *, seconds=1.0):
    return {
        "size": size, "mode": mode,
        "chunk_mb": chunk_mb, "batch_lines": 2048, "repetition": repetition,
        "scenario": "initial", "rollback": True, "failure": None,
        "peak_memory_mb": 1.0,
        "records": [{"dbms": "postgres", "entity": "products",
                     "phase": "write", "rows": 10, "seconds": seconds}],
    }


def _matrix(tmp_path, seen, **kwargs):
    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        seen.append(config_path)
        collector.record("postgres", "products", "write", rows=10, seconds=0.1)
        return []

    return brun.run_matrix(
        sizes=[1000], modes=["multi"], repetitions=2,
        chunk_sizes=[16, 64],
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
        **kwargs,
    )


def test_completed_runs_are_not_measured_again(tmp_path):
    already = [
        _labeled(1000, "multi", 16, 0),
        _labeled(1000, "multi", 64, 0),
    ]
    seen = []

    labeled = _matrix(tmp_path, seen, completed=already)

    # Pass 0 was already done; only pass 1's two cells still run.
    assert len(seen) == 2
    assert [(r["chunk_mb"], r["repetition"]) for r in labeled[2:]] == [
        (16, 1), (64, 1),
    ]


def test_completed_runs_are_carried_into_the_result(tmp_path):
    already = [_labeled(1000, "multi", 16, 0, seconds=42.0)]
    seen = []

    labeled = _matrix(tmp_path, seen, completed=already)

    assert len(labeled) == 4  # 2 chunk sizes x 2 repetitions, nothing lost
    carried = [r for r in labeled if r["records"][0]["seconds"] == 42.0]
    assert len(carried) == 1  # the resumed measurement, not re-run


def test_checkpoints_written_during_a_resume_include_the_earlier_runs(tmp_path):
    already = [_labeled(1000, "multi", 16, 0)]
    sizes_seen = []
    seen = []

    _matrix(tmp_path, seen, completed=already,
            on_run=lambda labeled: sizes_seen.append(len(labeled)))

    # A second crash must not discard what the first run had already banked.
    assert sizes_seen[0] == 2  # 1 carried + 1 just measured
    assert sizes_seen == [2, 3, 4]


def test_resume_reads_runs_whose_axes_match(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    runs = [_labeled(1000, "multi", 16, 0)]
    path.write_text(json.dumps({"metadata": meta, "runs": runs}), encoding="utf-8")

    assert rb.resume_runs(path, dict(meta)) == runs


def test_resume_without_a_checkpoint_starts_fresh(tmp_path):
    assert rb.resume_runs(tmp_path / rb.CHECKPOINT_NAME, {"seed": 1}) == []


def test_resume_refuses_a_checkpoint_from_a_different_matrix(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(
        json.dumps({"metadata": meta, "runs": [_labeled(1000, "multi", 16, 0)]}),
        encoding="utf-8",
    )

    # Silently mixing runs from two different matrices would corrupt the medians.
    with pytest.raises(ValueError, match="seed"):
        rb.resume_runs(path, dict(meta, seed=7))


def test_resume_refuses_a_checkpoint_with_other_chunk_sizes(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(
        json.dumps({"metadata": meta, "runs": [_labeled(1000, "multi", 16, 0)]}),
        encoding="utf-8",
    )

    # Runs at one chunk size say nothing about another: they would fill its cells.
    with pytest.raises(ValueError, match="chunk_sizes"):
        rb.resume_runs(path, dict(meta, chunk_sizes=[16, 64]))


def test_resume_refuses_a_checkpoint_from_before_the_chunk_axis(tmp_path):
    # A checkpoint of the execution axis has no chunk_sizes, and its runs carry
    # no chunk_mb: continuing it would crash the matrix on the first labeled run.
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "executions": ["stream"], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": meta, "runs": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="chunk_sizes"):
        rb.resume_runs(path, dict(meta, chunk_sizes=[16]))


def test_resume_names_every_axis_that_differs(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": meta, "runs": []}), encoding="utf-8")

    with pytest.raises(ValueError) as excinfo:
        rb.resume_runs(path, dict(meta, sizes=[1000, 10000], chunk_sizes=[64]))

    msg = str(excinfo.value)
    assert "sizes" in msg and "chunk_sizes" in msg


def test_a_crashing_matrix_is_recorded_in_the_session_log(tmp_path, monkeypatch):
    # The crash that ends a tens-of-minutes matrix used to reach stderr only, so
    # the session log stopped mid-run with no trace of why.
    from polyglotimportcsv import reporting

    log_dir = tmp_path / "logs"
    # This test is about the session log file, so opt out of conftest's no-log
    # default -- writing under tmp_path, never the repo's logs/.
    monkeypatch.delenv("POLYGLOT_NO_LOG", raising=False)
    monkeypatch.setattr(
        rb, "setup_reporting",
        lambda level: reporting.setup_reporting(level, log_dir=log_dir),
    )

    def boom(**kwargs):
        raise RuntimeError("kaboom-in-the-matrix")

    monkeypatch.setattr(rb, "run_matrix", boom)

    try:
        code = rb.main(["--sizes", "1000", "--only", "postgres",
                        "--out", str(tmp_path / "out")])
    finally:
        reporting.reset()

    assert code == 1
    logged = "\n".join(p.read_text(encoding="utf-8") for p in log_dir.glob("*.log"))
    assert "kaboom-in-the-matrix" in logged
    assert "Traceback" in logged


def test_resume_refuses_a_checkpoint_with_naive_runs(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    naive_run = dict(_labeled(1000, "multi", 16, 0), strategy="naive")
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": meta, "runs": [naive_run]}), encoding="utf-8")

    # Mixing row-at-a-time timings into the batch medians would corrupt them.
    with pytest.raises(ValueError, match="naive"):
        rb.resume_runs(path, dict(meta))


def test_resume_accepts_runs_labeled_optimized_by_older_versions(tmp_path):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"],
            "chunk_sizes": [16], "repetitions": 3}
    run = dict(_labeled(1000, "multi", 16, 0), strategy="optimized")
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": meta, "runs": [run]}), encoding="utf-8")

    assert rb.resume_runs(path, dict(meta)) == [run]


def test_an_old_results_csv_is_refused_before_the_matrix_runs(tmp_path, monkeypatch):
    # The header mismatch used to surface only after the whole matrix (hours at
    # 100k), when the results were consolidated.
    out = tmp_path / "out"
    out.mkdir()
    old = out / "benchmark_results.csv"
    content = ("timestamp,size,mode,strategy,execution,dbms,entity,phase,rows,"
               "median_seconds,rows_per_second,peak_memory_mb\n")
    old.write_text(content, encoding="utf-8")

    def must_not_run(**kwargs):
        raise AssertionError("run_matrix must not run")

    monkeypatch.setattr(rb, "run_matrix", must_not_run)

    code = rb.main(["--sizes", "1000", "--only", "postgres", "--out", str(out)])

    assert code == 2
    assert old.read_text(encoding="utf-8") == content
    assert list(out.glob("benchmark_run_*.json")) == []


def test_resume_refuses_a_checkpoint_from_before_the_batch_axis(tmp_path):
    # A checkpoint written before --batch-sizes existed has no batch_sizes and its runs
    # carry no batch_lines: resuming it would mix batches silently.
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"], "trace_memory": True,
            "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": meta, "runs": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="batch_sizes"):
        rb.resume_runs(path, dict(meta, batch_sizes=[2048]))


def test_resume_restores_the_auto_chunks(tmp_path):
    saved_auto = {"131072/multi": {"chunk_mb": 95, "reason": "auto: x", "free_memory_mb": 890.0}}
    meta = {"seed": 42, "sizes": [131072], "modes": ["multi"], "trace_memory": False,
            "chunk_sizes": "auto", "batch_sizes": [2048], "repetitions": 3}
    path = tmp_path / "benchmark_checkpoint.json"
    path.write_text(json.dumps({
        "metadata": dict(meta, auto_chunks=saved_auto), "complete": False,
        "runs": [_labeled(131072, "multi", 95, 0)],
    }), encoding="utf-8")
    requested = dict(meta, auto_chunks={})
    runs = rb.resume_runs(path, requested)
    assert len(runs) == 1
    assert requested["auto_chunks"] == saved_auto


def test_resume_keeps_the_commit_the_matrix_started_on(tmp_path):
    meta = {"seed": 42, "sizes": [131072], "modes": ["multi"], "trace_memory": False,
            "chunk_sizes": [128], "batch_sizes": [2048], "repetitions": 3}
    path = tmp_path / "benchmark_checkpoint.json"
    path.write_text(json.dumps({
        "metadata": dict(meta, git_commit="a" * 40), "complete": False,
        "runs": [_labeled(131072, "multi", 128, 0)],
    }), encoding="utf-8")
    requested = dict(meta, git_commit="b" * 40)
    rb.resume_runs(path, requested)
    assert requested["git_commit"] == "b" * 40
    assert requested["git_commit_started"] == "a" * 40
    # A second resume keeps the first commit, not the one in between.
    path.write_text(json.dumps({
        "metadata": requested, "complete": False, "runs": [],
    }), encoding="utf-8")
    again = dict(meta, git_commit="c" * 40)
    rb.resume_runs(path, again)
    assert again["git_commit_started"] == "a" * 40
