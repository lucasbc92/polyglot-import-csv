"""Consolidate benchmark runs: median across repetitions + JSON/CSV output (spec §3.4)."""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Dict, List, Tuple

from polyglotimportcsv.benchmark_io import check_csv_header, write_json_and_csv
from polyglotimportcsv.metrics import PRE_WRITE_PHASES

_RESULT_FIELDS = (
    "timestamp", "size", "mode", "chunk_mb", "batch_lines", "scenario", "rollback",
    "failure", "dbms", "entity",
    "phase", "rows", "median_seconds", "rows_per_second", "peak_memory_mb",
    "journal_bytes", "free_memory_mb",
)
_RESULTS_CSV = "benchmark_results.csv"


def median_results(labeled_runs: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """Median ``seconds`` per ``(size, mode, chunk_mb, batch_lines, scenario, rollback,
    failure, dbms, entity, phase)``.

    A run without ``scenario``/``rollback``/``failure`` (measured before the undo
    journal) reads as ``"initial"``, ``False`` and ``None``.

    ``rows`` is constant across repetitions (same dataset); ``rows_per_second``
    is recomputed from the median. ``peak_memory_mb`` is a per-import (whole
    process) measurement carried on the labeled run, so each repetition
    contributes one value to the group; the median across repetitions is
    reported (``None`` if no run supplied a peak). ``free_memory_mb`` is the median
    of the free memory the repetitions started with, the same way.
    """
    groups: Dict[Tuple, Dict[str, object]] = {}
    order: List[Tuple] = []
    for run in labeled_runs:
        for rec in run["records"]:
            if rec["phase"] in PRE_WRITE_PHASES:
                continue  # measured on their own (benchmarks/v6): totals stay comparable with v5
            key = (run["size"], run["mode"], run["chunk_mb"], run["batch_lines"],
                   run.get("scenario", "initial"), run.get("rollback", False),
                   run.get("failure"), rec["dbms"], rec["entity"], rec["phase"])
            if key not in groups:
                groups[key] = {"rows": rec["rows"], "seconds": [], "peak": [], "free": [],
                                "journal": []}
                order.append(key)
            groups[key]["seconds"].append(rec["seconds"])
            groups[key]["peak"].append(run.get("peak_memory_mb"))
            groups[key]["free"].append(run.get("free_memory_mb"))
            groups[key]["journal"].append(run.get("journal_bytes", 0))

    results: List[Dict[str, object]] = []
    for key in order:
        size, mode, chunk_mb, batch_lines, scenario, rollback, failure, dbms, entity, phase = key
        g = groups[key]
        med = statistics.median(g["seconds"])
        rps = (g["rows"] / med) if med > 0 else None
        peaks = [p for p in g["peak"] if p is not None]
        peak = statistics.median(peaks) if peaks else None
        frees = [f for f in g["free"] if f is not None]
        free = statistics.median(frees) if frees else None
        journal_bytes = statistics.median(g["journal"])
        results.append({
            "size": size, "mode": mode, "chunk_mb": chunk_mb, "batch_lines": batch_lines,
            "scenario": scenario, "rollback": rollback, "failure": failure,
            "dbms": dbms, "entity": entity, "phase": phase,
            "rows": g["rows"], "median_seconds": med, "rows_per_second": rps,
            "peak_memory_mb": peak, "journal_bytes": journal_bytes, "free_memory_mb": free,
        })
    return results


def write_consolidated(
    results: List[Dict[str, object]],
    metadata: Dict[str, object],
    out_dir: "str | Path" = "benchmarks",
) -> Tuple[Path, Path]:
    """Write ``benchmark_run_<timestamp>.json`` and append ``benchmark_results.csv``."""
    return write_json_and_csv(
        out_dir, metadata, results,
        json_prefix="benchmark_run", csv_name=_RESULTS_CSV,
        csv_fields=_RESULT_FIELDS, payload_key="results",
    )


def check_consolidated_csv(out_dir: "str | Path" = "benchmarks") -> None:
    """Raise ``ValueError`` if ``write_consolidated`` would refuse ``out_dir``'s CSV."""
    check_csv_header(Path(out_dir) / _RESULTS_CSV, _RESULT_FIELDS)
