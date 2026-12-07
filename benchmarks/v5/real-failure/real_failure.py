"""Real failure: the Cassandra container is stopped while an import writes to it."""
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
assert not find_pending(journal_root()), "a journal is already pending"

log("clean all targets")
r = subprocess.run([PY, "scripts/inspect_persisted_data.py", "clean", "--config", CFG],
                   cwd=REPO, capture_output=True, text=True)
log(f"clean exit={r.returncode}")
log("seed: import 16384 rows")
r = cli(*sources(16384), "--no-data")
log(f"seed exit={r.returncode}")
assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
before = {d: digest(d) for d in ALL}
log(f"before: {before}")

log("import 32768 rows (journal on), stop cassandra mid-write")
out = open(REPO / "benchmarks/v5/real-failure/failed-import.txt", "w", encoding="utf-8")
proc = subprocess.Popen([PY, "-m", "polyglotimportcsv", "--config", CFG, *sources(32768), "--no-data"],
                        cwd=REPO, stdout=out, stderr=subprocess.STDOUT)
stopped = False
while proc.poll() is None:
    pend = find_pending(journal_root())
    refs = pend[0].refs() if pend else []
    cass = [x for x in refs if x.dbms == "cassandra" and x.kind == "BatchImage"]
    if not stopped and len(cass) >= 3:
        log(f"cassandra batches journaled: {len(cass)}; done so far: "
            f"{sorted({x.dbms for x in refs if x.kind == 'DbmsDone'})}")
        subprocess.run(["docker", "compose", "stop", "cassandra"], cwd=REPO, capture_output=True)
        log("docker compose stop cassandra")
        stopped = True
    time.sleep(1)
out.close()
log(f"import exit={proc.returncode} (stopped={stopped})")
assert stopped and proc.returncode != 0

pend = find_pending(journal_root())
log(f"pending journals: {len(pend)}")
if pend:
    refs = pend[0].refs()
    log(f"rolled back: {sorted({x.dbms for x in refs if x.kind == 'DbmsRolledBack'})}")
mid = {d: digest(d) for d in ALL if d != "cassandra"}
log(f"others restored while cassandra down: "
    f"{ {d: mid[d] == before[d] for d in mid} }")

r = cli(*sources(16384), "--no-data")
log(f"new import while pending: exit={r.returncode}; tail: {r.stdout.strip().splitlines()[-3:]}")

subprocess.run(["docker", "compose", "start", "cassandra"], cwd=REPO, capture_output=True)
log(f"docker compose start cassandra; up after {wait_up():.0f}s")
r = cli("--rollback")
log(f"--rollback exit={r.returncode}; tail: {r.stdout.strip().splitlines()[-4:]}")
r = cli("--check-dbms")
log(f"--check-dbms exit={r.returncode}")
after = {d: digest(d) for d in ALL}
log(f"all five equal to before: { {d: after[d] == before[d] for d in ALL} }")
log(f"pending journals: {len(find_pending(journal_root()))}")
r = cli(*sources(16384), "--no-data")
log(f"new import after rollback: exit={r.returncode}")
