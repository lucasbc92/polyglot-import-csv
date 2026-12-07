"""Continuation of real_failure.py once Cassandra answers: the pending journal blocks imports and --rollback restores all five."""
import hashlib, json, subprocess, sys, time
from pathlib import Path

REPO = Path(r"D:\UFSC\TCC1\polyglot-import-csv")
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from live_state import _DUMPS  # noqa: E402
from polyglotimportcsv.undo_journal import find_pending, journal_root  # noqa: E402

PY = str(REPO / ".venv/Scripts/python.exe")
CFG = "data/ecommerce/import_config.json"
DBMS_CFG = json.loads((REPO / "data/ecommerce/dbms_config.json").read_text(encoding="utf-8"))


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def cli(*args, **kw):
    return subprocess.run([PY, "-m", "polyglotimportcsv", "--config", CFG, *args],
                          cwd=REPO, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", **kw)


def sources(size):
    d = f"data/benchmark/generated/{size}"
    return [x for n in ("stock", "purchase", "select_product", "add_to_cart")
            for x in ("--source", f"{n}={d}/ecommerce_{n}.csv")]


def digest(dbms):
    return hashlib.sha256(repr(_DUMPS[dbms](DBMS_CFG)).encode()).hexdigest()[:16]


def wait_up(timeout=600):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cli("--check-dbms").returncode == 0:
            return time.time() - t0
        time.sleep(10)
    raise SystemExit("DBMS not up")


ALL = ["postgres", "mongodb", "cassandra", "redis", "neo4j"]
BEFORE = {'postgres': 'ecd39cbcbd9bd402', 'mongodb': '423b1b46b2287511', 'cassandra': '005c27b1b1509c59',
          'redis': 'c8f8045caac980b5', 'neo4j': 'bb2539a11d935be0'}
log(f"--check-dbms exit={cli('--check-dbms').returncode}")
log(f"pending journals: {len(find_pending(journal_root()))}")
r = cli(*sources(16384), "--no-data")
log(f"new import while pending (all up): exit={r.returncode}; tail: {r.stdout.strip().splitlines()[-4:]}")
r = cli("--rollback")
log(f"--rollback exit={r.returncode}; tail: {r.stdout.strip().splitlines()[-4:]}")
log(f"--check-dbms exit={cli('--check-dbms').returncode}")
after = {d: digest(d) for d in ALL}
log(f"all five equal to before: { {d: after[d] == BEFORE[d] for d in ALL} }")
log(f"pending journals: {len(find_pending(journal_root()))}")
r = cli(*sources(16384), "--no-data")
log(f"new import after rollback: exit={r.returncode}")
