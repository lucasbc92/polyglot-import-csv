"""The DBMS check against the compose containers: TCP, then a real login.

Needs the DBMS up (``docker compose up -d --wait``) and ``PIC_LIVE_DBMS=1``; skipped
otherwise. Two tests stop or restart one container and bring it back with
``docker compose up -d --wait <service>``. Only PostgreSQL and Neo4j have
authentication on in ``docker-compose.yml``, so only they can refuse a login here.
"""

from __future__ import annotations

import copy
import os
import subprocess
import time
from pathlib import Path

import pytest

from polyglotimportcsv.dbms_check import DOWN, REFUSED, STARTING, UP, check_dbms, endpoints, probe
from polyglotimportcsv.validation import DBMS_NAMES
from test_rollback_live import DBMS_CONFIG

pytestmark = [
    pytest.mark.dbms,
    pytest.mark.skipif(
        os.environ.get("PIC_LIVE_DBMS") != "1",
        reason="needs the DBMS up (docker compose up -d) and PIC_LIVE_DBMS=1",
    ),
]

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def _dbms_always_up():
    """Overrides the conftest stub: these tests use the real probe and login."""
    yield


def _compose(*args):
    subprocess.run(["docker", "compose", *args], cwd=REPO, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _states(cfg, targets=DBMS_NAMES):
    report = check_dbms(list(targets), cfg, REPO / "dbms_config.json")
    return report, {s.dbms: s for s in report.statuses}


def test_every_compose_dbms_is_up():
    report, statuses = _states(DBMS_CONFIG)
    assert {d: s.state for d, s in statuses.items()} == {d: UP for d in DBMS_NAMES}, [
        (s.dbms, s.error) for s in report.statuses]
    assert report.ok


@pytest.mark.parametrize("dbms", ["postgres", "neo4j"])
def test_a_wrong_password_is_refused(dbms):
    cfg = copy.deepcopy(DBMS_CONFIG)
    cfg[dbms]["connection"]["password"] = "pic-wrong-password"
    report, statuses = _states(cfg, [dbms])
    assert statuses[dbms].state == REFUSED, statuses[dbms].error
    assert "pic-wrong-password" not in statuses[dbms].error
    assert report.fixes[0].startswith(f"{dbms}: login refused (")


def test_a_missing_postgres_database_is_refused():
    cfg = copy.deepcopy(DBMS_CONFIG)
    cfg["postgres"]["connection"]["database"] = "pic_no_such_db"
    _, statuses = _states(cfg, ["postgres"])
    assert statuses["postgres"].state == REFUSED, statuses["postgres"].error


def test_a_stopped_container_is_down():
    _compose("stop", "redis")
    try:
        _, statuses = _states(DBMS_CONFIG, ["redis"])
        assert statuses["redis"].state == DOWN
    finally:
        _compose("up", "-d", "--wait", "redis")


def test_a_booting_cassandra_is_starting_until_it_accepts_the_login(capsys):
    entry = DBMS_CONFIG["cassandra"]
    _compose("restart", "cassandra")
    try:
        start = time.monotonic()
        gap = []  # seconds at which TCP said up and the login said starting
        state = None
        while time.monotonic() - start < 180:
            tcp = any(probe(ep) for ep in endpoints("cassandra", entry))
            _, statuses = _states(DBMS_CONFIG, ["cassandra"])
            state = statuses["cassandra"].state
            if tcp and state == STARTING:
                gap.append(round(time.monotonic() - start, 1))
            if state == UP:
                break
            time.sleep(1)
        with capsys.disabled():
            print(f"\ncassandra up after {time.monotonic() - start:.1f} s; "
                  f"TCP up while the login said starting at {gap or 'no sample'}")
        assert state == UP
    finally:
        _compose("up", "-d", "--wait", "cassandra")
