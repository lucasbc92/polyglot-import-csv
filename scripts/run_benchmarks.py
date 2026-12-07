#!/usr/bin/env python3
"""CLI: run the import benchmark matrix over live databases (spec §3).

Prerequisite: the databases must already be up (e.g. `docker compose up --wait`
or via run_example.sh). This script cleans each DBMS before every import so
each measurement is a cold load.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# scripts/ is on sys.path[0] when run as `python scripts/run_benchmarks.py`.
from inspect_persisted_data import CLEANERS

from polyglotimportcsv.benchmark_results import (
    check_consolidated_csv, median_results, write_consolidated,
)
from polyglotimportcsv.benchmark_runner import run_matrix
from polyglotimportcsv.config_parser import load_config
from polyglotimportcsv.metrics import environment_metadata
from polyglotimportcsv.reporting import kv, setup_reporting
from polyglotimportcsv.runner import run_import
from polyglotimportcsv.import_plan import DEFAULT_BATCH_LINES, MAX_BATCH_LINES, MIN_BATCH_LINES
from polyglotimportcsv.stream_source import MAX_CHUNK_MB, MIN_CHUNK_MB

_ALL_DBMS = ("postgres", "mongodb", "cassandra", "redis", "neo4j")

CHECKPOINT_NAME = "benchmark_checkpoint.json"

#: Metadata that has to agree for a checkpoint to be resumable. Runs measured
#: under different axes describe a different matrix, and mixing them would
#: silently corrupt the medians.
RESUME_KEYS = ("seed", "sizes", "modes", "chunk_sizes", "batch_sizes", "repetitions",
               "trace_memory", "scenarios", "rollback", "failure")


def resume_runs(path: Path, meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Labeled runs from an interrupted matrix at ``path``, if it matches ``meta``.

    Returns an empty list when there is no checkpoint — asking to resume a matrix
    that never ran just starts it. The automatic blocks the checkpoint saved
    (``auto_chunks``) are copied into ``meta["auto_chunks"]`` so the resumed matrix
    keeps them. When the checkpoint was written at another commit, the commit the
    matrix started on is kept as ``meta["git_commit_started"]``.
    """
    if not Path(path).is_file():
        return []
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    saved = payload.get("metadata") or {}
    differing = [k for k in RESUME_KEYS if saved.get(k) != meta.get(k)]
    if differing:
        details = ", ".join(
            f"{k}: checkpoint={saved.get(k)!r} requested={meta.get(k)!r}"
            for k in differing
        )
        raise ValueError(
            f"{path} was written by a different matrix and cannot be resumed "
            f"({details}). Re-run with matching flags, or delete the checkpoint "
            "to start over."
        )
    started = saved.get("git_commit_started", saved.get("git_commit"))
    if started is not None and started != meta.get("git_commit"):
        # The runs of the checkpoint were measured on another commit: keep the one the
        # matrix started on, next to the commit that finishes it.
        meta["git_commit_started"] = started
        logging.getLogger(__name__).warning(
            "resuming a matrix started on commit %s at commit %s", started, meta.get("git_commit")
        )
    if "auto_chunks" in saved and "auto_chunks" in meta:
        # The automatic block was resolved when the matrix started; re-resolving it
        # now would read another free memory and measure the same cell twice over.
        meta["auto_chunks"].update(saved["auto_chunks"])
    runs = payload.get("runs") or []
    removed = sorted({str(run["strategy"]) for run in runs
                      if run.get("strategy", "optimized") != "optimized"})
    if removed:
        raise ValueError(
            f"{path} holds runs of the removed strategy {', '.join(removed)}, which "
            "this version cannot measure; mixing them in would corrupt the medians. "
            "Delete the checkpoint to start over."
        )
    return runs


def _parse_int_list(raw: str) -> List[int]:
    return [int(x) for x in raw.split(",") if x.strip()]


def _parse_str_list(raw: str) -> List[str]:
    return [x.strip() for x in raw.split(",") if x.strip()]


def _parse_rollback(raw: str) -> List[bool]:
    """``on``, ``off`` or ``on,off`` as the list of journal settings, in the order given."""
    modes = {"on": True, "off": False}
    names = _parse_str_list(raw)
    bad = [n for n in names if n not in modes]
    if bad or not names:
        raise ValueError(f"--rollback takes on, off or on,off; got {raw!r}")
    return [modes[n] for n in dict.fromkeys(names)]


def _checkpoint_writer(out_dir: Path, metadata: Dict[str, Any]):
    """Return an ``on_run`` callback that rewrites the raw-runs checkpoint file."""
    path = out_dir / CHECKPOINT_NAME

    def write(labeled: List[Dict[str, Any]]) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {"metadata": metadata, "complete": False, "runs": labeled}
        path.write_text(
            json.dumps(payload, indent=2, default=str), encoding="utf-8"
        )
        logging.getLogger(__name__).debug(
            "checkpoint: %d run(s) -> %s", len(labeled), path
        )

    return write


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the import benchmark matrix.")
    parser.add_argument("--sizes", default="10000,100000",
                        help="Comma-separated TOTAL row counts across all sources "
                             "(default: 10000,100000). Split ~1:3:2:2 per source.")
    parser.add_argument("--modes", default="multi,combined",
                        help="Comma-separated input modes (default: multi,combined).")
    parser.add_argument("--repetitions", type=int, default=3,
                        help="Runs per (size, mode); the median is reported (default: 3).")
    parser.add_argument("--only", default="",
                        help=f"Comma-separated DBMS (default: all). Choices: {', '.join(_ALL_DBMS)}.")
    parser.add_argument("--chunk-sizes", default="auto",
                        help=f"Comma-separated read-block sizes in MB, each from {MIN_CHUNK_MB} to "
                             f"{MAX_CHUNK_MB}, or 'auto' (default): the block the CLI would "
                             "choose, resolved once per (size, mode) when the matrix starts and "
                             "saved in the metadata. Use '16,64,256' to compare peak_memory_mb "
                             "and time across block sizes.")
    parser.add_argument("--batch-sizes", default=str(DEFAULT_BATCH_LINES),
                        help=f"Comma-separated write-batch sizes in rows, each from {MIN_BATCH_LINES} "
                             f"to {MAX_BATCH_LINES} (default: {DEFAULT_BATCH_LINES}). Crossed with "
                             "--chunk-sizes: every pair is another cell of the matrix.")
    parser.add_argument("--auto-chunks-from", type=Path, default=None,
                        help="Campaign JSON (benchmark_run_*.json or a checkpoint) whose "
                             "automatic blocks (metadata 'auto_chunks') this matrix reuses "
                             "instead of resolving them again: the memory campaign then "
                             "measures the blocks the timing campaign measured. Needs "
                             "--chunk-sizes auto.")
    parser.add_argument("--scenarios", default="initial",
                        help="Comma-separated load scenarios (default: initial). 'initial' loads "
                             "into emptied DBMS; 'repeated' loads the data once, then measures a "
                             "second load of the same keys with other values (--seed + 1 draws "
                             "them).")
    parser.add_argument("--rollback", default="on",
                        help="Undo journal: 'on' (default), 'off' (the --no-rollback baseline) or "
                             "'on,off' to measure both.")
    parser.add_argument("--failure", default="none", choices=("none", "middle", "end"),
                        help="Make every import fail on purpose, to measure the rollback "
                             "(default: none): 'middle' fails the DBMS in the middle of the "
                             "import order in a write, 'end' the last one when it closes. Needs "
                             "--rollback on.")
    parser.add_argument("--seed", type=int, default=42, help="Generator seed (default: 42).")
    parser.add_argument("--no-trace-memory", dest="trace_memory", action="store_false",
                        help="Do not run imports under tracemalloc. peak_memory_mb is then "
                             "not reported, but the timings stop carrying the tracer's cost "
                             "(it inflates the allocation-heavy phases, infer and validate, "
                             "far more than write, which waits on the databases -- so it "
                             "distorts the phases against each other, not by one factor). Use "
                             "a traced run for memory and an untraced one for time.")
    parser.add_argument("--dbms-config", type=Path, default=Path("data/ecommerce/dbms_config.json"))
    parser.add_argument("--config-dir", type=Path, default=Path("data/ecommerce"),
                        help="Directory holding import_config.json / import_config_combined.json.")
    parser.add_argument("--data-dir", type=Path, default=Path("data/benchmark/generated"),
                        help="Where generated size datasets live (default: data/benchmark/generated).")
    parser.add_argument("--out", type=Path, default=Path("benchmarks"),
                        help="Output directory for consolidated results (default: benchmarks). "
                             "The benchmark_results.csv already in benchmarks/ has the old "
                             "header (an execution column, no chunk_mb), so a run into that "
                             "folder is refused: pass another folder, or move the old file aside.")
    parser.add_argument("--log-level", default="INFO",
                        help="Terminal log level (default: INFO). The session log file is always DEBUG.")
    parser.add_argument("--resume", action="store_true",
                        help=f"Continue an interrupted matrix from {CHECKPOINT_NAME} in "
                             "--out, re-measuring only the cells it is missing. The axis "
                             "flags must match the interrupted run.")
    args = parser.parse_args(argv)

    log_path = setup_reporting(getattr(logging, args.log_level.upper()))
    if log_path is not None:
        kv("Log file", log_path)

    sizes = _parse_int_list(args.sizes)
    modes = _parse_str_list(args.modes)
    only = _parse_str_list(args.only) or None
    chunk_sizes = None if args.chunk_sizes.strip() == "auto" else _parse_int_list(args.chunk_sizes)
    batch_sizes = _parse_int_list(args.batch_sizes)
    scenarios = _parse_str_list(args.scenarios)
    try:
        rollback_modes = _parse_rollback(args.rollback)
    except ValueError as e:
        logging.getLogger(__name__).error("%s", e)
        return 2
    failure = None if args.failure == "none" else args.failure
    if failure is not None and not all(rollback_modes):
        logging.getLogger(__name__).error("--failure needs --rollback on: it measures the rollback.")
        return 2

    meta = environment_metadata(args.config_dir, {})
    meta.update({"seed": args.seed, "sizes": sizes, "modes": modes,
                 "trace_memory": args.trace_memory,
                 "repetitions": args.repetitions,
                 "chunk_sizes": "auto" if chunk_sizes is None else chunk_sizes,
                 "batch_sizes": batch_sizes,
                 "scenarios": scenarios, "rollback": rollback_modes, "failure": failure})
    if chunk_sizes is None:
        meta["auto_chunks"] = {}
    if args.auto_chunks_from is not None:
        if chunk_sizes is None:
            saved = json.loads(args.auto_chunks_from.read_text(encoding="utf-8"))
            meta["auto_chunks"].update((saved.get("metadata") or {}).get("auto_chunks") or {})
            meta["auto_chunks_from"] = str(args.auto_chunks_from)
        else:
            logging.getLogger(__name__).error(
                "--auto-chunks-from reuses automatic blocks; it needs --chunk-sizes auto."
            )
            return 2

    # The results CSV is only appended after the whole matrix ran: refuse an
    # old one now, not hours from now.
    try:
        check_consolidated_csv(args.out)
    except ValueError as e:
        logging.getLogger(__name__).error(
            "%s Or pass --out <another folder> to write the new results there.", e
        )
        return 2

    completed: List[Dict[str, Any]] = []
    if args.resume:
        try:
            completed = resume_runs(args.out / CHECKPOINT_NAME, meta)
        except ValueError as e:
            logging.getLogger(__name__).error("%s", e)
            return 2
        kv("Resuming", f"{len(completed)} run(s) already measured")

    try:
        labeled = run_matrix(
            sizes=sizes, modes=modes, repetitions=args.repetitions,
            chunk_sizes=chunk_sizes, batch_sizes=batch_sizes,
            dbms_config_path=args.dbms_config, config_dir=args.config_dir,
            data_dir=args.data_dir, seed=args.seed, only=only,
            cleaners=CLEANERS, importer=run_import, load_cfg=load_config,
            on_run=_checkpoint_writer(args.out, meta),
            completed=completed,
            trace_memory=args.trace_memory,
            auto_chunks=meta.get("auto_chunks"),
            scenarios=scenarios, rollback_modes=rollback_modes, failure=failure,
        )
    except Exception:
        # A matrix over large sizes runs for tens of minutes: the failure that
        # ends it is the most important thing in the session, so it belongs in
        # the log file next to the runs that led to it. An escaping exception
        # only ever reaches stderr, which the log never sees.
        logging.getLogger(__name__).exception(
            "benchmark matrix aborted; measured runs are kept in %s (re-run with --resume)",
            args.out / CHECKPOINT_NAME,
        )
        return 1

    results = median_results(labeled)
    json_path, csv_path = write_consolidated(results, meta, out_dir=args.out)
    # The matrix completed and is consolidated; the partial copy is now noise.
    (args.out / CHECKPOINT_NAME).unlink(missing_ok=True)
    print(f"benchmark JSON: {json_path}")
    print(f"benchmark CSV:  {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
