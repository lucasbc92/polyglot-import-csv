"""Matrix orchestration is DB-free via dependency injection."""

from pathlib import Path

import pytest

from polyglotimportcsv import benchmark_data as bdata
from polyglotimportcsv import benchmark_runner as brun
from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.benchmark_results import median_results
from polyglotimportcsv.stream_source import DEFAULT_CHUNK_MB


def _write_csv(path: Path, columns, data_rows: int) -> None:
    """Write a header plus ``data_rows`` filler rows — only the count matters here."""
    path.parent.mkdir(parents=True, exist_ok=True)
    filler = ",".join("x" for _ in columns)
    path.write_text(
        ",".join(columns) + "\n" + (filler + "\n") * data_rows, encoding="utf-8"
    )


def _write_join(path: Path, split) -> None:
    """Write a combined file whose ``action`` column follows ``split``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    filler = ",".join("x" for _ in bdata.JOIN_COLUMNS[1:])
    lines = [",".join(bdata.JOIN_COLUMNS)]
    for action, count in split.items():
        lines.extend(f"{action},{filler}" for _ in range(count))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _recording_generate(calls):
    def generate(out_dir, rows, seed, mode):
        calls.append((Path(out_dir), rows, seed, mode))
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        return {}

    return generate


def test_run_matrix_rejects_unknown_mode(tmp_path):
    with pytest.raises(ValueError, match="unknown mode"):
        brun.run_matrix(
            sizes=[10], modes=["both"], repetitions=1,
            dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
            seed=1, only=["postgres"], cleaners={},
            importer=lambda *a, **k: [], load_cfg=lambda c, s: {"postgres": {}},
            generate=lambda out_dir, rows, seed, mode: None,
        )


def test_run_matrix_iterates_and_cleans_before_import(tmp_path):
    events = []

    def make_cleaner(name):
        def _clean(block):
            events.append(("clean", name))
        return _clean

    cleaners = {"postgres": make_cleaner("postgres")}

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        events.append(("import", str(config_path), tuple(sorted(source_overrides))))
        assert chunk_size_mb == DEFAULT_CHUNK_MB
        collector.record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    def fake_load_cfg(config_path, dbms_path):
        return {"postgres": {"schema": "public"}}

    def fake_generate(out_dir, rows, seed, mode):
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        return {}

    labeled = brun.run_matrix(
        sizes=[1000], modes=["multi", "combined"], repetitions=2,
        dbms_config_path="dbms.json", config_dir="data/ecommerce",
        data_dir=tmp_path, seed=42, only=["postgres"],
        cleaners=cleaners, importer=fake_importer, load_cfg=fake_load_cfg,
        generate=fake_generate,
    )

    # 1 size x 2 modes x 2 reps = 4 labeled runs, each with 1 record
    assert len(labeled) == 4
    assert {(r["size"], r["mode"], r["repetition"]) for r in labeled} == {
        (1000, "multi", 0), (1000, "multi", 1),
        (1000, "combined", 0), (1000, "combined", 1),
    }
    assert {r["chunk_mb"] for r in labeled} == {DEFAULT_CHUNK_MB}
    # every import is immediately preceded by a clean
    imp_idx = [i for i, e in enumerate(events) if e[0] == "import"]
    for i in imp_idx:
        assert events[i - 1] == ("clean", "postgres")
    # median aggregation consumes the labeled output
    results = median_results(labeled)
    assert results[0]["rows"] == 100


def test_repetitions_sweep_the_whole_matrix_instead_of_repeating_one_cell(tmp_path):
    """Each repetition is a full pass over the matrix.

    Repeating a single cell three times in a row would give every cell but the
    first only warm measurements (JVM JIT, DB buffers, page cache), so the median
    would compare a cold first cell against warm later ones.
    """
    seen = []

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        seen.append(Path(config_path).name)
        collector.record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    labeled = brun.run_matrix(
        sizes=[1000], modes=["multi", "combined"], repetitions=3,
        chunk_sizes=[16, 64],
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
    )

    one_pass = [
        "import_config.json", "import_config.json",
        "import_config_combined.json", "import_config_combined.json",
    ]
    assert seen == one_pass * 3
    # ...and the repetition label follows the pass, not the position in the cell.
    assert [r["repetition"] for r in labeled] == [0] * 4 + [1] * 4 + [2] * 4


def test_datasets_are_prepared_before_the_first_import(tmp_path):
    """Generation is not a measurement: it must not run between timed imports."""
    events = []

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        events.append("import")
        return []

    def generate(out_dir, rows, seed, mode):
        events.append(f"generate:{rows}")
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        return {}

    brun.run_matrix(
        sizes=[1000, 2000], modes=["multi"], repetitions=2,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=generate,
    )

    assert events == ["generate:1000", "generate:2000"] + ["import"] * 4


def test_on_run_fires_after_each_import_and_survives_a_crash(tmp_path):
    seen: list[int] = []

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        collector.record("postgres", "products", "write", rows=100, seconds=0.1)
        if len(seen) == 2:
            raise RuntimeError("DBMS blew up")
        return []

    with pytest.raises(RuntimeError, match="blew up"):
        brun.run_matrix(
            sizes=[10], modes=["multi"], repetitions=4,
            dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
            seed=1, only=["postgres"], cleaners={},
            importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
            generate=lambda out_dir, rows, seed, mode: None,
            on_run=lambda labeled: seen.append(len(labeled)),
        )

    # Called once per completed import, with the runs accumulated so far, so the
    # two measurements taken before the crash are still recoverable.
    assert seen == [1, 2]


def test_run_matrix_builds_mode_overrides(tmp_path):
    seen = []

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        seen.append((Path(config_path).name, set(source_overrides)))
        return []

    brun.run_matrix(
        sizes=[10], modes=["multi", "combined"], repetitions=1,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
    )
    by_name = dict(seen)
    assert by_name["import_config.json"] == {
        "stock", "purchase", "select_product", "add_to_cart"}
    assert by_name["import_config_combined.json"] == {"ecommerce"}


def test_run_matrix_has_no_strategy_axis(tmp_path):
    kwargs_seen = []

    def fake_importer(config_path, **kwargs):
        kwargs_seen.append(kwargs)
        kwargs["collector"].record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    labeled = brun.run_matrix(
        sizes=[1000], modes=["multi"], repetitions=1,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
    )
    assert "strategy" not in kwargs_seen[0]
    assert "strategy" not in labeled[0]
    with pytest.raises(TypeError):
        brun.run_matrix(
            sizes=[1000], modes=["multi"], repetitions=1, strategies=["optimized"],
            dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
            seed=1, only=["postgres"], cleaners={},
            importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
            generate=lambda out_dir, rows, seed, mode: None,
        )


@pytest.mark.parametrize("chunk_mb", [4, 300])
def test_matrix_rejects_an_out_of_range_chunk_size(tmp_path, chunk_mb):
    with pytest.raises(ValueError, match="chunk size"):
        brun.run_matrix(
            sizes=[10], modes=["multi"], repetitions=1,
            chunk_sizes=(chunk_mb,),  # below MIN_CHUNK_MB or above MAX_CHUNK_MB
            dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
            seed=1, only=["postgres"], cleaners={},
            importer=lambda *a, **k: [], load_cfg=lambda c, s: {"postgres": {}},
            generate=lambda out_dir, rows, seed, mode: None,
        )


def test_matrix_sweeps_chunk_sizes_and_labels_runs(tmp_path):
    seen = []

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        seen.append(chunk_size_mb)
        collector.record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    labeled = brun.run_matrix(
        sizes=[1000], modes=["multi"], repetitions=1,
        chunk_sizes=(16, 64),
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
    )
    assert seen == [16, 64]  # the importer reads each run's chunk size
    assert [r["chunk_mb"] for r in labeled] == [16, 64]
    assert all("execution" not in r for r in labeled)
    res = median_results(labeled)
    assert {r["chunk_mb"] for r in res} == {16, 64}


def test_run_matrix_records_peak_memory(tmp_path):
    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        # Allocate something inside the timed/traced region so peak > 0.
        _ = [0] * 200_000
        collector.record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    labeled = brun.run_matrix(
        sizes=[1000], modes=["multi"], repetitions=1,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
    )
    assert len(labeled) == 1
    peak = labeled[0]["peak_memory_mb"]
    assert isinstance(peak, float) and peak > 0
    # Peak flows through consolidation onto the result row.
    res = median_results(labeled)
    assert res[0]["peak_memory_mb"] == peak


def test_ensure_dataset_reuses_a_cache_matching_the_split(tmp_path):
    split = bdata._split_rows(1000, 42)
    for src, fname in bdata.SOURCE_FILES.items():
        _write_csv(tmp_path / "1000" / fname, bdata.SOURCE_COLUMNS[src], split[src])

    calls = []
    brun._ensure_dataset(tmp_path, 1000, 42, "multi", _recording_generate(calls))

    assert calls == []  # counts agree with the split -> no regeneration


def test_ensure_dataset_regenerates_a_stale_multi_cache(tmp_path):
    # Old semantics: --sizes 1000 meant 1000 products -> 8000 total rows.
    stale = {"stock": 1000, "purchase": 3000, "select_product": 2000, "add_to_cart": 2000}
    for src, fname in bdata.SOURCE_FILES.items():
        _write_csv(tmp_path / "1000" / fname, bdata.SOURCE_COLUMNS[src], stale[src])

    calls = []
    brun._ensure_dataset(tmp_path, 1000, 42, "multi", _recording_generate(calls))

    assert calls == [(tmp_path / "1000", 1000, 42, "multi")]


def test_ensure_dataset_regenerates_a_stale_combined_cache(tmp_path):
    # Old semantics: --sizes 1000 meant 1000 products -> an 8000-row join file.
    stale = {"stock": 1000, "purchase": 3000, "select_product": 2000, "add_to_cart": 2000}
    _write_join(tmp_path / "1000" / bdata.JOIN_FILE, stale)

    calls = []
    brun._ensure_dataset(tmp_path, 1000, 42, "combined", _recording_generate(calls))

    assert calls == [(tmp_path / "1000", 1000, 42, "combined")]


def test_ensure_dataset_reuses_a_combined_cache_matching_the_split(tmp_path):
    _write_join(tmp_path / "1000" / bdata.JOIN_FILE, bdata._split_rows(1000, 42))

    calls = []
    brun._ensure_dataset(tmp_path, 1000, 42, "combined", _recording_generate(calls))

    assert calls == []


def test_ensure_dataset_regenerates_a_combined_cache_with_the_wrong_action_mix(tmp_path):
    # The join total is `size` under every seed, so the total alone cannot tell a
    # seed-42 cache from a seed-7 one — the per-action mix has to be checked too.
    split42 = bdata._split_rows(1000, 42)
    _write_join(tmp_path / "1000" / bdata.JOIN_FILE, split42)

    assert bdata._split_rows(1000, 7) != split42  # guard: the seeds really differ
    calls = []
    brun._ensure_dataset(tmp_path, 1000, 7, "combined", _recording_generate(calls))

    assert calls == [(tmp_path / "1000", 1000, 7, "combined")]


@pytest.mark.parametrize("mode", ["multi", "combined"])
def test_ensure_dataset_accepts_what_the_real_generator_writes(tmp_path, mode):
    # If the freshness check disagreed with the generator, every run would
    # regenerate the dataset instead of reusing the cache.
    calls = []

    def generate(out_dir, rows, seed, mode):
        calls.append(mode)
        return bdata.generate_dataset(out_dir, rows, seed=seed, mode=mode)

    brun._ensure_dataset(tmp_path, 1000, 42, mode, generate)
    brun._ensure_dataset(tmp_path, 1000, 42, mode, generate)

    assert calls == [mode]  # generated once, reused the second time


def test_ensure_dataset_regenerates_when_the_seed_changes_the_split(tmp_path):
    # A cache written with seed 42 must not be reused for a different seed whose
    # split differs, or the run silently benchmarks the wrong per-source shape.
    split42 = bdata._split_rows(1000, 42)
    for src, fname in bdata.SOURCE_FILES.items():
        _write_csv(tmp_path / "1000" / fname, bdata.SOURCE_COLUMNS[src], split42[src])

    assert bdata._split_rows(1000, 7) != split42  # guard: the seeds really differ
    calls = []
    brun._ensure_dataset(tmp_path, 1000, 7, "multi", _recording_generate(calls))

    assert calls == [(tmp_path / "1000", 1000, 7, "multi")]


def _auto_matrix(tmp_path, monkeypatch, *, free, auto_chunks, auto_chunk):
    memory_reads, imports = [], []
    monkeypatch.setattr(brun, "available_mb", lambda: memory_reads.append(1) or free)

    def fake_importer(config_path, *, dbms_config_path, collector, show_data,
                      only, source_overrides, chunk_size_mb, batch_size, rollback):
        imports.append(chunk_size_mb)
        collector.record("postgres", "products", "write", rows=10, seconds=0.1)
        return []

    labeled = brun.run_matrix(
        sizes=[1000, 2000], modes=["multi"], repetitions=2, chunk_sizes=None,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=["postgres"], cleaners={},
        importer=fake_importer, load_cfg=lambda c, s: {"postgres": {}},
        generate=lambda out_dir, rows, seed, mode: None,
        auto_chunks=auto_chunks, auto_chunk=auto_chunk,
    )
    return labeled, memory_reads, imports


def test_auto_mode_resolves_each_cell_once_with_one_memory_reading(tmp_path, monkeypatch):
    from polyglotimportcsv.auto_size import AutoChunk

    calls = []

    def auto_chunk(config, base_dir, dbms_names, overrides, free_mb):
        size = 1000 if "1000" in str(next(iter(overrides.values()))) else 2000
        calls.append((size, free_mb))
        return AutoChunk(40 if size == 1000 else 70, f"auto: test {size}")

    auto_chunks = {}
    labeled, memory_reads, imports = _auto_matrix(
        tmp_path, monkeypatch, free=890.0, auto_chunks=auto_chunks, auto_chunk=auto_chunk
    )
    assert len(labeled) == 4
    assert len(memory_reads) == len(labeled) + 1  # one per run, plus one for the rule
    assert sorted(calls) == [(1000, 890.0), (2000, 890.0)]
    assert {(r["size"], r["chunk_mb"]) for r in labeled} == {(1000, 40), (2000, 70)}
    assert sorted(imports) == [40, 40, 70, 70]
    assert auto_chunks == {
        "1000/multi": {"chunk_mb": 40, "reason": "auto: test 1000", "free_memory_mb": 890.0},
        "2000/multi": {"chunk_mb": 70, "reason": "auto: test 2000", "free_memory_mb": 890.0},
    }


def test_auto_mode_reuses_saved_chunks(tmp_path, monkeypatch):
    def auto_chunk(*args):
        raise AssertionError("a saved cell was resolved again")

    saved = {
        "1000/multi": {"chunk_mb": 40, "reason": "auto: saved", "free_memory_mb": 700.0},
        "2000/multi": {"chunk_mb": 70, "reason": "auto: saved", "free_memory_mb": 700.0},
    }
    labeled, memory_reads, imports = _auto_matrix(
        tmp_path, monkeypatch, free=2000.0, auto_chunks=saved, auto_chunk=auto_chunk
    )
    assert len(memory_reads) == len(labeled)  # no extra reading for the rule
    assert sorted(imports) == [40, 40, 70, 70]


def test_auto_mode_with_unreadable_memory(tmp_path, monkeypatch):
    from polyglotimportcsv.auto_size import AutoChunk

    seen = []

    def auto_chunk(config, base_dir, dbms_names, overrides, free_mb):
        seen.append(free_mb)
        return AutoChunk(16, "auto: test; free memory unknown")

    labeled, _, _ = _auto_matrix(
        tmp_path, monkeypatch, free=None, auto_chunks={}, auto_chunk=auto_chunk
    )
    assert seen == [None, None]
    assert {r["chunk_mb"] for r in labeled} == {16}


def test_only_is_normalized_like_the_cli(tmp_path, monkeypatch):
    """``--only Postgres`` names the same DBMS as the CLI's ``--only postgres``: its
    cleaner runs, and the automatic rule gets the configured name."""
    from polyglotimportcsv.auto_size import AutoChunk

    cleaned, ruled = [], []
    monkeypatch.setattr(brun, "available_mb", lambda: 890.0)

    def auto_chunk(config, base_dir, dbms_names, overrides, free_mb):
        ruled.append(list(dbms_names))
        return AutoChunk(16, "auto: test")

    brun.run_matrix(
        sizes=[1000], modes=["multi"], repetitions=1, chunk_sizes=None,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=1, only=[" Postgres "], cleaners={"postgres": lambda block: cleaned.append(1)},
        importer=lambda *a, **k: [], load_cfg=lambda c, s: {"postgres": {"schema": "x"}},
        generate=lambda out_dir, rows, seed, mode: None,
        auto_chunks={}, auto_chunk=auto_chunk,
    )
    assert ruled == [["postgres"]]
    assert cleaned == [1]


# --- scenarios, rollback modes and injected failure (undo journal campaign) ---

_THREE = {"postgres": {}, "mongodb": {}, "cassandra": {}}


def _matrix(tmp_path, importer, **kw):
    params = dict(
        sizes=[1000], modes=["multi"], repetitions=1,
        dbms_config_path=None, config_dir="data/ecommerce", data_dir=tmp_path,
        seed=42, only=None, cleaners={},
        importer=importer, load_cfg=lambda c, s: _THREE,
        generate=lambda out_dir, rows, seed, mode, value_seed=None: None,
    )
    params.update(kw)
    return brun.run_matrix(**params)


def test_repeated_scenario_preloads_without_journal_and_measures_the_second_import(tmp_path):
    calls, events = [], []

    def importer(config_path, **kw):
        calls.append(kw)
        events.append("import")
        kw["collector"].record("postgres", "products", "write", rows=100, seconds=0.1)
        return []

    labeled = _matrix(tmp_path, importer, scenarios=("repeated",),
                      cleaners={"postgres": lambda block: events.append("clean")})

    base = brun._overrides("multi", tmp_path / "1000")
    changed = brun._overrides("multi", tmp_path / "1000-v43")
    assert events == ["clean", "import", "import"]
    assert calls[0]["rollback"] is False and calls[0]["source_overrides"] == base
    assert calls[1]["rollback"] is True and calls[1]["source_overrides"] == changed
    assert calls[1]["collector"] is not calls[0]["collector"]
    assert len(labeled) == 1 and labeled[0]["scenario"] == "repeated"
    assert len(labeled[0]["records"]) == 1  # only the measured import is recorded


def test_the_value_seed_dataset_is_generated_with_seed_plus_one(tmp_path):
    seen = []

    def generate(out_dir, rows, seed, mode, value_seed=None):
        seen.append((Path(out_dir).name, seed, mode, value_seed))

    _matrix(tmp_path, lambda *a, **k: [], scenarios=("repeated",), generate=generate)
    assert seen == [("1000", 42, "multi", None), ("1000-v43", 42, "multi", 43)]


def test_initial_scenario_generates_no_value_seed_dataset(tmp_path):
    seen = []
    _matrix(tmp_path, lambda *a, **k: [],
            generate=lambda out_dir, rows, seed, mode: seen.append(Path(out_dir).name))
    assert seen == ["1000"]


def test_ensure_dataset_keeps_the_value_seed_dataset_apart(tmp_path):
    calls = []

    def generate(out_dir, rows, seed, mode, value_seed=None):
        calls.append((Path(out_dir).name, value_seed))

    assert brun._ensure_dataset(tmp_path, 1000, 42, "multi", generate, value_seed=43) \
        == tmp_path / "1000-v43"
    assert brun._ensure_dataset(tmp_path, 1000, 42, "multi", generate) == tmp_path / "1000"
    assert calls == [("1000-v43", 43), ("1000", None)]


def test_rollback_modes_are_a_matrix_axis(tmp_path):
    flags = []

    def importer(config_path, **kw):
        flags.append(kw["rollback"])
        return []

    runs = _matrix(tmp_path, importer, rollback_modes=(True, False), repetitions=2)
    assert sorted({(r["scenario"], r["rollback"]) for r in runs}) == [
        ("initial", False), ("initial", True)]
    assert flags == [True, False, True, False]
    assert all(r["failure"] is None for r in runs)


def test_default_matrix_is_one_initial_run_with_the_journal(tmp_path):
    runs = _matrix(tmp_path, lambda *a, **k: [])
    assert [(r["scenario"], r["rollback"], r["failure"]) for r in runs] == [("initial", True, None)]


class _FakeSink:
    def __init__(self, name):
        self.name = name

    def write_batch(self, partition_name, binding, batch):
        return 0

    def close(self):
        pass


def _fake_factories(monkeypatch):
    monkeypatch.setattr(brun, "default_sink_factories",
                        lambda: {n: (lambda cfg, n=n: _FakeSink(n)) for n in _THREE})


def _failing_importer(runs_seen):
    """Drives the sink the injected failure wraps, as the engine would, then reports."""
    def importer(config_path, **kw):
        factories = kw["sink_factories"]
        outcome = {}
        for dbms in _THREE:
            sink = factories[dbms]({})
            try:
                sink.write_batch("p", None, [])
                sink.write_batch("p", None, [])
                sink.close()
            except ImportExecutionError:
                outcome[dbms] = "failed"
        runs_seen.append(outcome)
        if outcome:
            kw["collector"].record(next(iter(outcome)), "*", "rollback", rows=10, seconds=0.2)
            raise ImportExecutionError("injected failure. Rolled back: ...")
        return []
    return importer


def test_failure_runs_inject_into_the_planned_dbms_and_keep_the_rollback_metric(
        tmp_path, monkeypatch):
    _fake_factories(monkeypatch)
    seen = []
    runs = _matrix(tmp_path, _failing_importer(seen), failure="middle")
    assert seen == [{"mongodb": "failed"}]  # index 3 // 2 = 1 in the DBMS order
    assert runs[0]["failure"] == "middle"
    assert any(r["phase"] == "rollback" for r in runs[0]["records"])

    seen.clear()
    runs = _matrix(tmp_path, _failing_importer(seen), failure="end")
    assert seen == [{"cassandra": "failed"}]  # the last DBMS, failing in close()
    assert runs[0]["failure"] == "end"


def test_failure_runs_check_the_target_schema(tmp_path, monkeypatch):
    """The injected failure replaces the sinks, not the schema check a real import runs."""
    _fake_factories(monkeypatch)
    seen, given = [], []
    inner = _failing_importer(seen)

    def importer(config_path, **kw):
        given.append(kw.get("schema_factories"))
        return inner(config_path, **kw)

    _matrix(tmp_path, importer, failure="middle")
    assert given and given[-1] is not None and set(given[-1]) == set(_THREE)


def test_failure_uses_the_dbms_order_not_the_order_of_only(tmp_path, monkeypatch):
    _fake_factories(monkeypatch)
    seen = []
    _matrix(tmp_path, _failing_importer(seen), failure="end", only=["cassandra", "postgres"])
    assert seen == [{"cassandra": "failed"}]


def test_every_injected_run_gets_fresh_factories(tmp_path, monkeypatch):
    _fake_factories(monkeypatch)
    seen, dicts = [], []
    inner = _failing_importer(seen)

    def importer(config_path, **kw):
        dicts.append(kw["sink_factories"])
        return inner(config_path, **kw)

    runs = _matrix(tmp_path, importer, failure="middle", repetitions=3)
    assert seen == [{"mongodb": "failed"}] * 3  # a reused dict would fail only once
    assert len({id(d) for d in dicts}) == 3 and len(runs) == 3


def test_a_failure_run_that_does_not_fail_is_an_error(tmp_path, monkeypatch):
    _fake_factories(monkeypatch)
    with pytest.raises(RuntimeError, match="size 1000 is too small"):
        _matrix(tmp_path, lambda *a, **k: [], failure="middle")


def test_other_errors_in_a_failure_run_surface(tmp_path, monkeypatch):
    _fake_factories(monkeypatch)

    def importer(config_path, **kw):
        raise RuntimeError("PendingRollbackError stand-in")

    with pytest.raises(RuntimeError, match="stand-in"):
        _matrix(tmp_path, importer, failure="middle")


def test_failure_needs_the_journal_and_a_known_point(tmp_path):
    with pytest.raises(ValueError, match="failure"):
        _matrix(tmp_path, lambda *a, **k: [], failure="middle", rollback_modes=(True, False))
    with pytest.raises(ValueError, match="failure"):
        _matrix(tmp_path, lambda *a, **k: [], failure="sometime")
    with pytest.raises(ValueError, match="scenario"):
        _matrix(tmp_path, lambda *a, **k: [], scenarios=("twice",))


def test_run_key_tells_scenario_rollback_and_failure_apart_and_reads_old_runs():
    old = {"size": 1, "mode": "multi", "chunk_mb": 8, "batch_lines": 2, "repetition": 0}
    new = dict(old, scenario="initial", rollback=False, failure=None)
    assert brun._run_key(old) == brun._run_key(new)
    assert brun._run_key(dict(new, rollback=True)) != brun._run_key(new)
    assert brun._run_key(dict(new, scenario="repeated")) != brun._run_key(new)
    assert brun._run_key(dict(new, failure="end")) != brun._run_key(new)


def test_completed_runs_of_another_scenario_are_not_skipped(tmp_path):
    calls = []

    def importer(config_path, **kw):
        calls.append(kw["rollback"])
        return []

    done = _matrix(tmp_path, importer, rollback_modes=(True,))
    calls.clear()
    runs = _matrix(tmp_path, importer, rollback_modes=(True, False), completed=done)
    assert calls == [False] and len(runs) == 2
