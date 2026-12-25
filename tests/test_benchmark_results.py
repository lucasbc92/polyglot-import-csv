"""Median aggregation + consolidated benchmark output (spec §3.2, §3.4)."""

import csv
import json

import pytest

from polyglotimportcsv import benchmark_results as br


def _run(size, mode, rep, seconds, peak=12.5):
    return {
        "size": size, "mode": mode,
        "chunk_mb": 8, "batch_lines": 2048, "peak_memory_mb": peak, "repetition": rep,
        "records": [{
            "dbms": "postgres", "entity": "products", "phase": "write",
            "rows": 100, "seconds": seconds, "rows_per_second": 100 / seconds,
        }],
    }


def test_median_across_repetitions():
    runs = [_run(1000, "multi", 0, 0.2), _run(1000, "multi", 1, 0.4), _run(1000, "multi", 2, 0.3)]
    results = br.median_results(runs)
    assert len(results) == 1
    r = results[0]
    assert r["size"] == 1000 and r["mode"] == "multi"
    assert r["dbms"] == "postgres" and r["entity"] == "products" and r["phase"] == "write"
    assert r["rows"] == 100
    assert r["median_seconds"] == 0.3
    assert abs(r["rows_per_second"] - 100 / 0.3) < 1e-9
    assert r["chunk_mb"] == 8


def test_chunk_mb_and_peak_memory_flow_to_results_and_csv(tmp_path):
    # Same key across reps with differing peaks -> median peak; chunk size kept.
    runs = [_run(1000, "multi", 0, 0.2, peak=10.0),
            _run(1000, "multi", 1, 0.2, peak=20.0),
            _run(1000, "multi", 2, 0.2, peak=15.0)]
    results = br.median_results(runs)
    assert len(results) == 1
    assert results[0]["chunk_mb"] == 8
    assert results[0]["peak_memory_mb"] == 15.0

    meta = {"timestamp": "t"}
    _, csv_path = br.write_consolidated(results, meta, out_dir=tmp_path)
    with open(csv_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["chunk_mb"] == "8"
    assert rows[0]["peak_memory_mb"] == "15.0"


def test_distinct_chunk_mb_kept_separate():
    a = _run(1000, "multi", 0, 0.2)
    b = _run(1000, "multi", 0, 0.2)
    b["chunk_mb"] = 64
    results = br.median_results([a, b])
    assert {r["chunk_mb"] for r in results} == {8, 64}


def test_distinct_size_mode_kept_separate():
    runs = [_run(1000, "multi", 0, 0.2), _run(1000, "combined", 0, 0.5)]
    results = br.median_results(runs)
    keys = {(r["size"], r["mode"]) for r in results}
    assert keys == {(1000, "multi"), (1000, "combined")}


def test_write_consolidated(tmp_path):
    results = br.median_results([_run(1000, "multi", 0, 0.25)])
    meta = {"timestamp": "2026-07-19T10:00:00", "python": "3.11.0"}
    json_path, csv_path = br.write_consolidated(results, meta, out_dir=tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["metadata"]["python"] == "3.11.0"
    assert data["results"][0]["phase"] == "write"
    with open(csv_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["size"] == "1000"
    assert rows[0]["mode"] == "multi"
    assert rows[0]["timestamp"] == "2026-07-19T10:00:00"


def test_csv_appends(tmp_path):
    results = br.median_results([_run(1000, "multi", 0, 0.25)])
    meta = {"timestamp": "t"}
    br.write_consolidated(results, meta, out_dir=tmp_path)
    _, csv_path = br.write_consolidated(results, meta, out_dir=tmp_path)
    lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3  # header + two runs


def test_group_order_preserved():
    # Deliberate non-alphabetical order: redis before postgres, orders before
    # products, write before read. median_results must preserve first-seen
    # group order (via the `order` list), not fall back to dict/set iteration.
    run = {
        "size": 1000, "mode": "multi",
        "chunk_mb": 8, "batch_lines": 2048, "peak_memory_mb": 8.0, "repetition": 0,
        "records": [
            {"dbms": "redis", "entity": "orders", "phase": "write",
             "rows": 50, "seconds": 0.1, "rows_per_second": 500.0},
            {"dbms": "postgres", "entity": "products", "phase": "write",
             "rows": 100, "seconds": 0.2, "rows_per_second": 500.0},
            {"dbms": "redis", "entity": "customers", "phase": "read",
             "rows": 20, "seconds": 0.05, "rows_per_second": 400.0},
        ],
    }
    results = br.median_results([run])
    order = [(r["dbms"], r["entity"], r["phase"]) for r in results]
    assert order == [
        ("redis", "orders", "write"),
        ("postgres", "products", "write"),
        ("redis", "customers", "read"),
    ]


def test_result_fields_have_no_strategy_column():
    assert "strategy" not in br._RESULT_FIELDS


@pytest.mark.parametrize("header", [
    # before the strategy column was removed
    "timestamp,size,mode,strategy,execution,dbms,entity,phase,rows,"
    "median_seconds,rows_per_second,peak_memory_mb",
    # before the execution column became chunk_mb
    "timestamp,size,mode,execution,dbms,entity,phase,rows,"
    "median_seconds,rows_per_second,peak_memory_mb",
])
def test_appending_to_a_csv_with_the_old_header_is_refused_and_leaves_it_intact(
        tmp_path, header):
    old = tmp_path / "benchmark_results.csv"
    content = header + "\n2026-08-01,1000,multi,stream,(stream),*,write,10,1.0,10.0,5.0\n"
    old.write_text(content, encoding="utf-8")
    results = br.median_results([_run(1000, "multi", 0, 0.2)])

    with pytest.raises(ValueError, match="header mismatch"):
        br.write_consolidated(results, {"timestamp": "t"}, out_dir=tmp_path)
    assert old.read_text(encoding="utf-8") == content


def test_runs_that_differ_only_in_batch_are_separate_rows_with_median_free_memory(tmp_path):
    runs = []
    for batch, frees in ((512, (800.0, 700.0, 900.0)), (4096, (600.0, None, 650.0))):
        for rep, free in enumerate(frees):
            run = _run(1000, "multi", rep, 0.2)
            run.update(batch_lines=batch, free_memory_mb=free)
            runs.append(run)
    results = br.median_results(runs)
    assert [(r["batch_lines"], r["free_memory_mb"]) for r in results] == [(512, 800.0), (4096, 625.0)]
    _, csv_path = br.write_consolidated(results, {"timestamp": "t"}, out_dir=tmp_path)
    header = csv_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert header[3:5] == ["chunk_mb", "batch_lines"] and header[-1] == "free_memory_mb"


def _labeled(scenario, rollback, failure, seconds):
    run = _run(1000, "multi", 0, seconds)
    run.update(scenario=scenario, rollback=rollback, failure=failure)
    return run


def test_results_group_by_scenario_rollback_and_failure(tmp_path):
    runs = [_labeled("initial", True, None, 0.2), _labeled("initial", False, None, 0.1),
            _labeled("repeated", True, None, 0.3), _labeled("initial", True, "middle", 0.4)]
    results = br.median_results(runs)
    assert [(r["scenario"], r["rollback"], r["failure"], r["median_seconds"]) for r in results] == [
        ("initial", True, None, 0.2), ("initial", False, None, 0.1),
        ("repeated", True, None, 0.3), ("initial", True, "middle", 0.4),
    ]
    _, csv_path = br.write_consolidated(results, {"timestamp": "t"}, out_dir=tmp_path)
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    assert [(r["scenario"], r["rollback"], r["failure"]) for r in rows][-1] == ("initial", "True", "middle")


def test_runs_without_the_new_labels_read_as_initial_without_journal():
    old = br.median_results([_run(1000, "multi", 0, 0.2)])[0]
    assert (old["scenario"], old["rollback"], old["failure"]) == ("initial", False, None)


def test_journal_and_rollback_phases_are_kept_in_the_results():
    run = _run(1000, "multi", 0, 0.2)
    run["records"] += [
        {"dbms": "postgres", "entity": "*", "phase": "journal", "rows": 100, "seconds": 0.05,
         "rows_per_second": 2000.0},
        {"dbms": "postgres", "entity": "*", "phase": "rollback", "rows": 100, "seconds": 0.07,
         "rows_per_second": 1400.0},
    ]
    assert [r["phase"] for r in br.median_results([run])] == ["write", "journal", "rollback"]


def test_journal_bytes_is_the_median_per_cell_and_old_runs_read_as_zero():
    runs = []
    for rep, size in enumerate((100, 300, 200)):
        run = _run(1000, "multi", rep, 0.2)
        run["journal_bytes"] = size
        runs.append(run)
    assert br.median_results(runs)[0]["journal_bytes"] == 200
    assert br.median_results([_run(1000, "multi", 0, 0.2)])[0]["journal_bytes"] == 0
    assert "journal_bytes" in br._RESULT_FIELDS


def test_median_results_leave_the_dbms_check_out():
    """The check is measured on its own (benchmarks/v6): import totals stay comparable with v5."""
    run = _run(1000, "multi", 0, 0.2)
    run["records"].append({"dbms": "postgres", "entity": "*", "phase": "check",
                           "rows": 0, "seconds": 4.0, "rows_per_second": None})
    results = br.median_results([run])
    assert [r["phase"] for r in results] == ["write"]


def test_pre_write_phases_stay_out_of_the_medians():
    """The DBMS check and the schema check come before the write: measured on their own."""
    run = _run(1000, "multi", 0, 0.2)
    for phase in ("check", "schema"):
        run["records"].append({"dbms": "postgres", "entity": "*", "phase": phase,
                               "rows": 0, "seconds": 4.0, "rows_per_second": None})
    assert [r["phase"] for r in br.median_results([run])] == ["write"]
