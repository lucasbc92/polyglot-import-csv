"""Measure the overheads of project 6 (benchmarks/v6).

Experiments, each written to one JSON file in ``--out`` with the raw samples, the
host and the git commit:

- ``--check-runs N``: the DBMS check, TCP only (the old probe) vs TCP + login, with
  the compose containers up (N runs each, in one warm process); N/4 cold checks, each
  in a fresh process (driver loading included, as in every CLI run); then N/4 runs with ``redis`` stopped
  (down) and N/4 with a wrong PostgreSQL and Neo4j password (refused).
- ``--boot``: restart the Cassandra container and poll both checks every second until
  the login check says ``up`` (180 s at most).
- ``--journal-mb M``: build a journal of about M MB of 1000-row before-images (once,
  in ``--journal-dir``), time ``refs()`` 10 times and ``try_lock`` + marker +
  ``release`` 1000 times. With ``--src PATH`` the package is imported from that
  checkout instead (an older one has no ``try_lock``: only ``refs()`` is timed).
- ``--schema-runs N``: one import of ``data/ecommerce`` so its tables exist, then N
  imports that repeat the load; each reports the seconds of its target schema check
  (the ``schema`` phase, PostgreSQL and Cassandra) and of the whole import.

Needs the containers of ``docker-compose.yml`` up for the check and boot experiments;
it stops and restarts single containers and brings them back with
``docker compose up -d --wait <service>``.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))  # DBMS_CONFIG of the live tests


def _total_ram_mb() -> float | None:
    if sys.platform == "win32":
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong)] + [
                (f"_f{i}", ctypes.c_ulonglong) for i in range(6)]

        status = _Status()
        status.dwLength = ctypes.sizeof(_Status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.ullTotalPhys / 2**20
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**20
    except (ValueError, OSError, AttributeError):
        return None


def _commit(src: Path) -> str:
    out = subprocess.run(["git", "-c", "safe.directory=*", "rev-parse", "--short", "HEAD"], cwd=src,
                         capture_output=True, text=True, check=False).stdout.strip()
    dirty = subprocess.run(["git", "-c", "safe.directory=*", "status", "--porcelain",
                            "--untracked-files=no", "--", "src"], cwd=src,
                           capture_output=True, text=True, check=False).stdout.strip()
    return out + ("-dirty" if dirty else "")


def _meta(src: Path) -> Dict[str, Any]:
    return {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "commit": _commit(src),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "total_ram_mb": round(_total_ram_mb() or 0),
    }


def _compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], cwd=REPO, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _summary(values: List[float]) -> Dict[str, float]:
    return {"median": statistics.median(values), "min": min(values), "max": max(values),
            "n": len(values)}


def _check_once(cfg: Dict[str, Any], tcp_only: bool) -> Dict[str, Any]:
    from polyglotimportcsv.dbms_check import check_dbms
    from polyglotimportcsv.validation import DBMS_NAMES

    start = time.perf_counter()
    report = check_dbms(list(DBMS_NAMES), cfg, REPO / "dbms_config.json",
                        login_fn=(lambda d, e, t: None) if tcp_only else None)
    total = time.perf_counter() - start
    return {"total": total,
            "dbms": {s.dbms: {"state": s.state, "seconds": s.seconds} for s in report.statuses}}


def _series(cfg: Dict[str, Any], runs: int, tcp_only: bool) -> Dict[str, Any]:
    samples = [_check_once(cfg, tcp_only) for _ in range(runs)]
    names = list(samples[0]["dbms"])
    return {
        "samples": samples,
        "total": _summary([s["total"] for s in samples]),
        "per_dbms": {d: _summary([s["dbms"][d]["seconds"] for s in samples]) for d in names},
        "states": {d: sorted({s["dbms"][d]["state"] for s in samples}) for d in names},
    }


_COLD_CHILD = """
import json, sys, time
t0 = time.perf_counter()
from polyglotimportcsv.dbms_check import check_dbms
t1 = time.perf_counter()
cfg = json.loads(sys.argv[1])
report = check_dbms(list(cfg), cfg, __import__("pathlib").Path("dbms_config.json"))
t2 = time.perf_counter()
print(json.dumps({"import_module": t1 - t0, "total": t2 - t1,
                  "dbms": {s.dbms: {"state": s.state, "seconds": s.seconds}
                           for s in report.statuses}}))
"""


def _cold_series(cfg: Dict[str, Any], runs: int, src: Path) -> Dict[str, Any]:
    """The first check of a fresh process, as each CLI run does it: it also loads the
    drivers the login uses (Cassandra's lazily, inside ``login``)."""
    targets = {d: cfg[d] for d in ("postgres", "mongodb", "cassandra", "redis", "neo4j")}
    env = {**os.environ, "PYTHONPATH": str(src / "src")}
    samples = []
    for _ in range(runs):
        out = subprocess.run([sys.executable, "-c", _COLD_CHILD, json.dumps(targets)],
                             capture_output=True, text=True, check=True, env=env).stdout
        samples.append(json.loads(out.strip().splitlines()[-1]))
    names = list(samples[0]["dbms"])
    return {
        "samples": samples,
        "import_module": _summary([s["import_module"] for s in samples]),
        "total": _summary([s["total"] for s in samples]),
        "per_dbms": {d: _summary([s["dbms"][d]["seconds"] for s in samples]) for d in names},
        "states": {d: sorted({s["dbms"][d]["state"] for s in samples}) for d in names},
    }


def check_experiment(runs: int, src: Path) -> Dict[str, Any]:
    from test_rollback_live import DBMS_CONFIG

    result: Dict[str, Any] = {
        "cold_process": _cold_series(DBMS_CONFIG, max(1, runs // 4), src),
        "tcp_only": _series(DBMS_CONFIG, runs, True),
        "tcp_login": _series(DBMS_CONFIG, runs, False),
    }
    few = max(1, runs // 4)
    _compose("stop", "redis")
    try:
        result["redis_down"] = _series(DBMS_CONFIG, few, False)
    finally:
        _compose("up", "-d", "--wait", "redis")
    wrong = copy.deepcopy(DBMS_CONFIG)
    for dbms in ("postgres", "neo4j"):
        wrong[dbms]["connection"]["password"] = "pic-wrong-password"
    result["wrong_password"] = _series(wrong, few, False)
    return result


def boot_experiment() -> Dict[str, Any]:
    from polyglotimportcsv.dbms_check import UP, check_dbms, endpoints, probe
    from test_rollback_live import DBMS_CONFIG

    entry = DBMS_CONFIG["cassandra"]
    check_dbms(["cassandra"], DBMS_CONFIG, REPO / "dbms_config.json")  # warm-up
    _compose("restart", "cassandra")
    samples = []
    try:
        start = time.monotonic()
        while time.monotonic() - start < 180:
            t = time.monotonic() - start
            tcp = any(probe(ep) for ep in endpoints("cassandra", entry))
            status = check_dbms(["cassandra"], DBMS_CONFIG, REPO / "dbms_config.json").statuses[0]
            samples.append({"t": round(t, 2), "tcp_up": tcp, "state": status.state,
                            "check_seconds": round(status.seconds, 3), "error": status.error[:200]})
            if status.state == UP:
                break
            time.sleep(1)
    finally:
        _compose("up", "-d", "--wait", "cassandra")
    gap = [s["t"] for s in samples if s["tcp_up"] and s["state"] != UP]
    first_tcp = next((s["t"] for s in samples if s["tcp_up"]), None)
    first_up = next((s["t"] for s in samples if s["state"] == UP), None)
    return {"samples": samples, "first_tcp_up": first_tcp, "first_login_up": first_up,
            "tcp_up_login_not": {"count": len(gap), "first": gap[0] if gap else None,
                                 "last": gap[-1] if gap else None}}


def _build_journal(folder: Path, megabytes: int) -> Path:
    from polyglotimportcsv.undo_journal import (
        BatchImage, BeforeImage, DbmsStarted, JournalHeader, RunJournal)

    run = folder / "measure-journal"
    if (run / "header.json").exists():
        return run
    header = JournalHeader("measure-journal", "2026-12-24T00:00:00", "c", "d", ["postgres"], {})
    journal = RunJournal.create(folder, header)
    journal.append(DbmsStarted("postgres"))
    rows = [{"id": i, "name": f"product {i}", "price": i * 1.5, "stock": i % 97}
            for i in range(1000)]
    while journal.size_bytes < megabytes * 2**20:
        journal.append(BatchImage("postgres", BeforeImage(
            "rows", "products", ("id",), [(i,) for i in range(500)], rows[:500])))
    journal.release()
    return run


def journal_experiment(megabytes: int, folder: Path) -> Dict[str, Any]:
    from polyglotimportcsv.undo_journal import RunJournal

    folder.mkdir(parents=True, exist_ok=True)
    run = _build_journal(folder, megabytes)
    journal = RunJournal.open(run)
    refs_times = []
    for _ in range(10):
        start = time.perf_counter()
        count = len(journal.refs())
        refs_times.append(time.perf_counter() - start)
    result: Dict[str, Any] = {"journal_bytes": journal.size_bytes, "records": count,
                              "refs_seconds": _summary(refs_times), "refs_samples": refs_times}
    if hasattr(journal, "try_lock"):
        lock_times = []
        for _ in range(1000):
            start = time.perf_counter()
            assert journal.try_lock()
            journal.mark_rolling_back()
            journal.release()
            lock_times.append(time.perf_counter() - start)
        (run / "rolling_back").unlink(missing_ok=True)
        result["lock_marker_release_seconds"] = _summary(lock_times)
    return result


def schema_experiment(runs: int) -> Dict[str, Any]:
    from polyglotimportcsv.metrics import SCHEMA_PHASE, MetricsCollector
    from polyglotimportcsv.runner import run_import

    cfg = REPO / "data" / "ecommerce" / "import_config.json"
    dbms = REPO / "data" / "ecommerce" / "dbms_config.json"
    run_import(cfg, dbms_config_path=dbms, show_data=False)  # the tables exist from here on
    schema, total = [], []
    for _ in range(runs):
        collector = MetricsCollector()
        start = time.perf_counter()
        run_import(cfg, dbms_config_path=dbms, show_data=False, collector=collector)
        total.append(time.perf_counter() - start)
        (rec,) = [r for r in collector.to_records() if r["phase"] == SCHEMA_PHASE]
        schema.append(rec["seconds"])
    return {"config": "data/ecommerce/import_config.json", "schema_samples": schema,
            "import_samples": total, "schema": _summary(schema), "import": _summary(total)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check-runs", type=int, default=0)
    parser.add_argument("--boot", action="store_true")
    parser.add_argument("--journal-mb", type=int, default=0)
    parser.add_argument("--schema-runs", type=int, default=0)
    parser.add_argument("--journal-dir", type=Path,
                        default=Path(tempfile.gettempdir()) / "pic-measure-journal")
    parser.add_argument("--src", type=Path, help="import polyglotimportcsv from this checkout")
    parser.add_argument("--label", default="branch", help="suffix of the journal JSON")
    parser.add_argument("--out", type=Path, default=REPO / "benchmarks" / "v6")
    args = parser.parse_args()

    src = (args.src or REPO).resolve()
    sys.path.insert(0, str(src / "src"))
    import polyglotimportcsv

    assert Path(polyglotimportcsv.__file__).resolve().is_relative_to(src), polyglotimportcsv.__file__
    args.out.mkdir(parents=True, exist_ok=True)
    jobs = []
    if args.check_runs:
        jobs.append(("check", lambda: check_experiment(args.check_runs, src)))
    if args.boot:
        jobs.append(("boot", boot_experiment))
    if args.journal_mb:
        jobs.append((f"journal-{args.label}",
                     lambda: journal_experiment(args.journal_mb, args.journal_dir)))
    if args.schema_runs:
        jobs.append(("schema", lambda: schema_experiment(args.schema_runs)))
    for name, job in jobs:
        print(f"{name}...", flush=True)
        data = {"meta": _meta(src), "result": job()}
        path = args.out / f"{name}.json"
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"  wrote {path.relative_to(REPO) if path.is_relative_to(REPO) else path}")


if __name__ == "__main__":
    main()
