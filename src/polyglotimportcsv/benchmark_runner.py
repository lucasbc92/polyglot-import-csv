"""Benchmark matrix orchestration — dependency-injected so src never imports scripts.

The script layer wires the real ``CLEANERS`` (from scripts/inspect_persisted_data.py),
``run_import``, and ``load_config``; tests inject stubs and run without databases.
"""

from __future__ import annotations

import tracemalloc
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from polyglotimportcsv import benchmark_data
from polyglotimportcsv.benchmark_faults import INJECTED_FAILURE, failing_sink_factories
from polyglotimportcsv.auto_size import AutoChunk, auto_chunk_mb
from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.import_plan import DEFAULT_BATCH_LINES, MAX_BATCH_LINES, MIN_BATCH_LINES
from polyglotimportcsv.metrics import MetricsCollector
from polyglotimportcsv.sinks import default_sink_factories
from polyglotimportcsv.stream_source import DEFAULT_CHUNK_MB, MAX_CHUNK_MB, MIN_CHUNK_MB
from polyglotimportcsv.system_memory import available_mb
from polyglotimportcsv.validation import DBMS_NAMES

_ALL_DBMS = ("postgres", "mongodb", "cassandra", "redis", "neo4j")

_BYTES_PER_MB = 1024 * 1024

SCENARIOS = ("initial", "repeated")
# The injected failures; where each one hits is in ``_failure_plan``.
FAILURES = ("middle", "end")

# mode -> (import config filename, combined source name or None)
_MODE_CONFIG = {
    "multi": ("import_config.json", None),
    "combined": ("import_config_combined.json", "ecommerce"),
}


def _data_rows(path: Path) -> int:
    """Count data rows (lines minus header). The generator never emits embedded
    newlines, so line counting matches the CSV row count."""
    with open(path, "rb") as fh:
        return max(0, sum(1 for _ in fh) - 1)


def _action_counts(path: Path) -> Dict[str, int]:
    """Count rows per ``action`` in the combined file. ``action`` is the first
    column, so the leading field is read without parsing the full row."""
    counts: Dict[str, int] = {}
    with open(path, "rb") as fh:
        next(fh, None)  # header
        for line in fh:
            action = line.split(b",", 1)[0].decode("utf-8", "replace")
            counts[action] = counts.get(action, 0) + 1
    return counts


def _cache_matches(dpath: Path, size: int, seed: int, mode: str) -> bool:
    """Does the dataset cached at ``dpath`` match what ``(size, seed, mode)`` asks for?

    The on-disk cache is keyed only by size, so a directory written under different
    generator semantics (when ``--sizes`` meant products) or a different seed would
    otherwise be reused silently and benchmark the wrong row counts.
    """
    split = benchmark_data._split_rows(size, seed)
    if mode == "combined":
        path = dpath / benchmark_data.JOIN_FILE
        return path.is_file() and _action_counts(path) == split
    return all(
        (dpath / fname).is_file() and _data_rows(dpath / fname) == split[src]
        for src, fname in benchmark_data.SOURCE_FILES.items()
    )


def _ensure_dataset(
    data_dir: Path, size: int, seed: int, mode: str, generate, value_seed: Optional[int] = None
) -> Path:
    """Generate the dataset for ``size`` under ``data_dir/<size>/`` unless a cached
    one already matches ``(size, seed)``.

    The dataset with another ``value_seed`` (same keys, other values) lives in
    ``<size>-v<value_seed>/``: it has the row counts of the base one, so the cache
    check could not tell the two apart inside one directory.
    """
    dpath = data_dir / (str(size) if value_seed is None else f"{size}-v{value_seed}")
    gen_mode = "combined" if mode == "combined" else "multi"
    if not _cache_matches(dpath, size, seed, gen_mode):
        extra = {} if value_seed is None else {"value_seed": value_seed}
        generate(dpath, rows=size, seed=seed, mode=gen_mode, **extra)
    return dpath


def _run_key(run: Dict[str, object]) -> tuple:
    """Identity of a labeled run: which matrix cell, and which repetition of it.

    A run measured before the undo journal has no scenario, rollback or failure
    label: it reads as an initial load, without journal, with no injected failure.
    """
    return (run["size"], run["mode"], run["chunk_mb"], run["batch_lines"], run["repetition"],
            run.get("scenario", "initial"), run.get("rollback", False), run.get("failure"))


def _failure_plan(failure: str, selected: List[str]) -> tuple:
    """``(dbms, point)`` an injected failure hits: ``middle`` is the DBMS at index
    ``len // 2`` of the import order, failing in a write; ``end`` is the last one,
    failing in ``close()``."""
    order = [b for b in DBMS_NAMES if b in selected]
    if failure == "middle":
        return order[len(order) // 2], "write"
    return order[-1], "close"


def _overrides(mode: str, dpath: Path) -> Dict[str, str]:
    if mode == "combined":
        return {"ecommerce": str(dpath / benchmark_data.JOIN_FILE)}
    return {src: str(dpath / fname) for src, fname in benchmark_data.SOURCE_FILES.items()}


def run_matrix(
    *,
    sizes: Iterable[int],
    modes: Iterable[str],
    repetitions: int,
    chunk_sizes: Optional[Iterable[int]] = (DEFAULT_CHUNK_MB,),
    batch_sizes: Iterable[int] = (DEFAULT_BATCH_LINES,),
    dbms_config_path: "Optional[str | Path]",
    config_dir: "str | Path",
    data_dir: "str | Path",
    seed: int,
    only: Optional[Iterable[str]],
    cleaners: Dict[str, Callable[[dict], None]],
    importer: Callable[..., List[str]],
    load_cfg: Callable[..., Dict[str, object]],
    generate: Callable[..., object] = benchmark_data.generate_dataset,
    on_run: Optional[Callable[[List[Dict[str, object]]], None]] = None,
    trace_memory: bool = True,
    completed: Optional[List[Dict[str, object]]] = None,
    auto_chunks: Optional[Dict[str, Dict[str, object]]] = None,
    auto_chunk: Callable[..., AutoChunk] = auto_chunk_mb,
    scenarios: Iterable[str] = ("initial",),
    rollback_modes: Iterable[bool] = (True,),
    failure: Optional[str] = None,
) -> List[Dict[str, object]]:
    """Run repetitions x sizes x modes x chunk sizes x batch sizes, cleaning before each import.

    ``chunk_sizes`` are read-block sizes in MB, each within
    ``[MIN_CHUNK_MB, MAX_CHUNK_MB]``: the block size is what an import trades
    between peak memory and time. ``batch_sizes`` are rows per write batch, each
    within ``[MIN_BATCH_LINES, MAX_BATCH_LINES]``. Every labeled run also records
    ``free_memory_mb``, the free physical memory read just before its cleanup, so a
    campaign can show that its runs started under comparable conditions.

    ``chunk_sizes=None`` is the automatic block: before the first import, every
    (size, mode) cell missing from ``auto_chunks`` (keyed ``"<size>/<mode>"``) is
    resolved once by ``auto_chunk``, the rule the CLI uses, with one reading of the
    free memory shared by all cells, and recorded into ``auto_chunks`` in place as
    ``{"chunk_mb", "reason", "free_memory_mb"}``. Resolving per run instead would let
    the free memory move the block between repetitions, and between the timing and
    the memory campaign. Cells already in ``auto_chunks`` (a resumed matrix) keep
    their saved block.

    One repetition is a full sweep of the (size, mode, chunk size, batch size) matrix,
    not a burst of back-to-back runs of the same cell: warm-up then affects every
    cell's first pass equally instead of concentrating on whichever cell happens to
    run first. Returns labeled runs.

    ``scenarios`` and ``rollback_modes`` are two more axes of the sweep. ``initial``
    is a load into emptied DBMS. ``repeated`` loads the base dataset first, with no
    journal and a discarded collector, then measures a second load of a dataset with
    the same keys and other values (``value_seed = seed + 1``): the load of data the
    DBMS already holds. ``rollback_modes`` runs each cell with the undo journal on
    (``True``) and off (``False``, the ``--no-rollback`` baseline).

    ``failure`` (``"middle"`` or ``"end"``) makes every measured import fail on
    purpose in one DBMS (``_failure_plan``) so that the run measures the rollback:
    the expected ``ImportExecutionError`` is caught, and the run keeps its metrics,
    the ``rollback`` ones included. Every such run builds its own faulty factories,
    since the fault fires only in the first adapter a factory builds. It needs the
    journal on. A run that leaves a journal pending makes the next import raise
    ``PendingRollbackError``, which is not caught.

    ``on_run`` is called with every labeled run collected so far, right after each
    import finishes. A full matrix over large sizes takes a long time and results
    are only consolidated at the end, so this lets the caller checkpoint: a crash
    on run N keeps the N-1 measurements that already succeeded.

    ``completed`` carries labeled runs from an interrupted matrix: those cells are
    not measured again, and the runs are returned (and checkpointed) alongside the
    new ones, so a resumed matrix consolidates into the same result as an
    uninterrupted one.

    ``trace_memory`` toggles the ``tracemalloc`` capture. It is what makes
    ``peak_memory_mb`` available, but it instruments every allocation and so
    inflates the recorded seconds by an amount that depends on how many
    allocations the path makes. Turn it off for timing-only runs, or to measure
    the instrumentation's own cost (scripts/benchmark_tracemalloc_ab.py); runs
    then carry ``peak_memory_mb=None``, which consolidation already tolerates.
    """
    config_dir = Path(config_dir)
    data_dir = Path(data_dir)
    modes = list(modes)
    unknown = [m for m in modes if m not in _MODE_CONFIG]
    if unknown:
        raise ValueError(
            f"unknown mode(s): {', '.join(unknown)}. Valid: {', '.join(_MODE_CONFIG)}"
        )
    scenarios = list(scenarios)
    bad_scenarios = [x for x in scenarios if x not in SCENARIOS]
    if bad_scenarios:
        raise ValueError(
            f"unknown scenario(s): {', '.join(bad_scenarios)}. Valid: {', '.join(SCENARIOS)}"
        )
    rollback_modes = list(rollback_modes)
    if failure is not None:
        if failure not in FAILURES:
            raise ValueError(f"unknown failure: {failure}. Valid: {', '.join(FAILURES)}")
        if not all(rollback_modes):
            raise ValueError("failure runs measure the rollback: they need the journal on")
    # Normalized like the CLI's --only: a name the config does not spell that way
    # would skip its cleaner and break the automatic rule.
    requested = [str(x).strip().lower() for x in only if str(x).strip()] if only else None
    requested = requested or None
    chunk_sizes = None if chunk_sizes is None else list(chunk_sizes)
    out_of_range = [c for c in chunk_sizes or () if not MIN_CHUNK_MB <= c <= MAX_CHUNK_MB]
    if out_of_range:
        raise ValueError(
            f"chunk size(s) out of range: {', '.join(map(str, out_of_range))}. "
            f"Valid: {MIN_CHUNK_MB} to {MAX_CHUNK_MB} MB"
        )
    batch_sizes = list(batch_sizes)
    bad_batches = [b for b in batch_sizes if not MIN_BATCH_LINES <= b <= MAX_BATCH_LINES]
    if bad_batches:
        raise ValueError(
            f"batch size(s) out of range: {', '.join(map(str, bad_batches))}. "
            f"Valid: {MIN_BATCH_LINES} to {MAX_BATCH_LINES} rows"
        )
    # Prepare every (size, mode) cell up front. Generating datasets and loading
    # configs is not part of any measurement, so it stays out of the repetition
    # passes; it also fails fast when a size cannot be prepared, instead of after
    # the earlier sizes have already been measured.
    cells: List[Dict[str, object]] = []
    for size in sizes:
        for mode in modes:
            cfg_name, _ = _MODE_CONFIG[mode]
            config_path = config_dir / cfg_name
            dpath = _ensure_dataset(data_dir, size, seed, mode, generate)
            value_dpath = (
                _ensure_dataset(data_dir, size, seed, mode, generate, value_seed=seed + 1)
                if "repeated" in scenarios else None
            )
            merged = load_cfg(config_path, dbms_config_path)
            cells.append({
                "size": size,
                "mode": mode,
                "config_path": config_path,
                "overrides": _overrides(mode, dpath),
                "value_overrides": None if value_dpath is None else _overrides(mode, value_dpath),
                "merged": merged,
                "selected": requested or [b for b in _ALL_DBMS if b in merged],
            })

    if chunk_sizes is None:
        auto_chunks = auto_chunks if auto_chunks is not None else {}
        missing = [c for c in cells if f"{c['size']}/{c['mode']}" not in auto_chunks]
        free_mb = available_mb() if missing else None
        for cell in missing:
            choice = auto_chunk(
                cell["merged"], cell["config_path"].parent, cell["selected"],
                cell["overrides"], free_mb,
            )
            auto_chunks[f"{cell['size']}/{cell['mode']}"] = {
                "chunk_mb": choice.mb, "reason": choice.reason, "free_memory_mb": free_mb,
            }
        for cell in cells:
            cell["chunk_sizes"] = [auto_chunks[f"{cell['size']}/{cell['mode']}"]["chunk_mb"]]
    else:
        for cell in cells:
            cell["chunk_sizes"] = chunk_sizes

    labeled: List[Dict[str, object]] = list(completed or [])
    already_measured = {_run_key(run) for run in labeled}

    # Repetitions are the OUTERMOST loop: each pass sweeps the whole matrix once.
    # With the repetition innermost, all measurements of the first cell would land
    # in the process/JVM/page-cache warm-up window while every later cell ran warm
    # — a bias aligned with the axes being compared, since the first level of each
    # axis always goes first. Sweeping instead means every cell takes its coldest
    # sample in pass 0, so the median across passes discards it uniformly.
    for rep in range(repetitions):
        for cell in cells:
            merged = cell["merged"]
            selected = cell["selected"]
            axes = [(c, b, sc, rb) for c in cell["chunk_sizes"] for b in batch_sizes
                    for sc in scenarios for rb in rollback_modes]
            for chunk_mb, batch, scenario, rollback in axes:
                key = (cell["size"], cell["mode"], chunk_mb, batch, rep,
                       scenario, rollback, failure)
                if key in already_measured:
                    continue
                free_mb = available_mb()
                for dbms in selected:
                    block = merged.get(dbms)
                    if block is not None and dbms in cleaners:
                        cleaners[dbms](block)
                if scenario == "repeated":
                    # The data the measured import finds already in the DBMS.
                    importer(
                        cell["config_path"],
                        dbms_config_path=dbms_config_path,
                        collector=MetricsCollector(),
                        show_data=False,
                        only=selected,
                        source_overrides=cell["overrides"],
                        chunk_size_mb=chunk_mb,
                        batch_size=batch,
                        rollback=False,
                    )
                overrides = cell["value_overrides"] if scenario == "repeated" else cell["overrides"]
                extra: Dict[str, object] = {}
                if failure is not None:
                    target, point = _failure_plan(failure, selected)
                    extra["sink_factories"] = failing_sink_factories(
                        default_sink_factories(), dbms=target, point=point, after_batches=1
                    )
                    # Injected sinks would turn the schema check off: keep it, as a
                    # real import runs it.
                    extra["schema_factories"] = default_sink_factories()
                collector = MetricsCollector()
                # Measure whole-import peak memory, the figure the chunk size
                # trades against time.
                if trace_memory:
                    tracemalloc.start()
                    tracemalloc.reset_peak()
                failed = False
                try:
                    importer(
                        cell["config_path"],
                        dbms_config_path=dbms_config_path,
                        collector=collector,
                        show_data=False,
                        only=selected,
                        source_overrides=overrides,
                        chunk_size_mb=chunk_mb,
                        batch_size=batch,
                        rollback=rollback,
                        **extra,
                    )
                except ImportExecutionError as exc:
                    if failure is None or INJECTED_FAILURE not in str(exc):
                        raise
                    failed = True
                finally:
                    peak_mb: Optional[float] = None
                    if trace_memory:
                        peak_mb = tracemalloc.get_traced_memory()[1] / _BYTES_PER_MB
                        tracemalloc.stop()
                if failure is not None and not failed:
                    raise RuntimeError(
                        f"The injected failure did not happen ({failure}): size {cell['size']} "
                        "is too small for it, so the run measured no rollback. The failing "
                        "DBMS needs a second write batch (more rows than the batch size, "
                        f"{batch}) for 'middle'; use a larger size."
                    )
                labeled.append({
                    "size": cell["size"], "mode": cell["mode"], "chunk_mb": chunk_mb,
                    "batch_lines": batch, "free_memory_mb": free_mb,
                    "repetition": rep,
                    "scenario": scenario, "rollback": rollback, "failure": failure,
                    "journal_bytes": collector.journal_bytes or 0,
                    "peak_memory_mb": peak_mb,
                    "records": collector.to_records(),
                })
                if on_run is not None:
                    on_run(labeled)
    return labeled
