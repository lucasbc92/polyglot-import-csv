"""undo_journal: the run journal, its record format and the target identity."""

import json
import logging
import os
import pickle
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from polyglotimportcsv import undo_journal as uj
from polyglotimportcsv.config_parser import load_dbms_config
from polyglotimportcsv.undo_journal import (
    BatchImage,
    BeforeImage,
    DbmsDone,
    DbmsRolledBack,
    DbmsStarted,
    JournalCorruptError,
    JournalHeader,
    RunJournal,
    find_journals,
    find_pending,
    journal_root,
    target_identity,
)

ECOMMERCE = Path(__file__).resolve().parents[1] / "data" / "ecommerce"


def _header(run_id="run-1"):
    return JournalHeader(run_id, "2026-12-05T10:00:00", "c.json", "d.json", ["postgres"], {"postgres": {"host": "h"}})


def _image(present=None):
    return BeforeImage("rows", "t", ("id",), [(1,), (2,)], present or [{"id": 3, "v": "x"}])


def test_appended_entries_come_back_in_order(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.append(BatchImage("postgres", _image()))
    assert [(r.kind, r.dbms) for r in j.refs()] == [("DbmsStarted", "postgres"), ("BatchImage", "postgres")]
    assert j.load(j.refs()[1]).image == _image()


def test_reopened_journal_reads_the_same_entries(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.append(BatchImage("postgres", _image()))
    again = RunJournal.open(j.path)
    assert again.header == j.header
    assert again.refs() == j.refs()
    assert again.load(again.refs()[0]) == DbmsStarted("postgres")
    assert again.size_bytes == j.size_bytes > 0


def test_truncated_last_record_is_ignored(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.append(BatchImage("postgres", _image()))
    j._close()
    entries = j.path / "entries.bin"
    entries.write_bytes(entries.read_bytes()[:-5])
    assert [r.kind for r in RunJournal.open(j.path).refs()] == ["DbmsStarted"]


@pytest.mark.parametrize("cut", [5, -1])
def test_journal_stays_usable_after_a_truncated_tail(tmp_path, cut):
    # cut=5: inside the second record's payload; cut=-1: inside its 8-byte length header
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    first_end = j.size_bytes
    j.append(BatchImage("postgres", _image()))
    j._close()
    entries = j.path / "entries.bin"
    data = entries.read_bytes()
    entries.write_bytes(data[:-cut] if cut > 0 else data[: first_end + 3])
    again = RunJournal.open(j.path)
    again.append(DbmsRolledBack("postgres"))
    reread = RunJournal.open(j.path)
    assert [r.kind for r in reread.refs()] == ["DbmsStarted", "DbmsRolledBack"]
    assert reread.load(reread.refs()[1]) == DbmsRolledBack("postgres")


class _TornOnce:
    """A journal handle whose next write stops short of its last bytes and fails, as on a
    full disk; later writes go through."""

    def __init__(self, fh):
        self._fh, self._armed = fh, True

    def write(self, data):
        if self._armed:
            self._armed = False
            self._fh.write(data[:-3])
            self._fh.flush()
            raise OSError(28, "No space left on device")
        return self._fh.write(data)

    def __getattr__(self, name):
        return getattr(self._fh, name)


def test_a_failed_append_leaves_no_torn_tail_for_the_next_one(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j._fh = _TornOnce(j._fh)
    with pytest.raises(OSError):
        j.append(BatchImage("postgres", _image()))
    j.append(DbmsRolledBack("postgres"))
    assert [r.kind for r in j.refs()] == ["DbmsStarted", "DbmsRolledBack"]
    assert j.load(j.refs()[1]) == DbmsRolledBack("postgres")
    j.release()


def test_a_garbage_size_field_ends_the_journal_without_allocating_it(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j._close()
    with open(j.path / "entries.bin", "ab") as f:
        f.write(b"\xff" * 8 + b"junk")
    assert [r.kind for r in RunJournal.open(j.path).refs()] == ["DbmsStarted"]
    j.release()


@pytest.mark.parametrize("payload", [b"not a pickle at all", pickle.dumps({"no": "dbms"})])
def test_a_record_that_is_not_an_entry_ends_the_journal_and_is_cut_off(tmp_path, payload):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j._close()
    with open(j.path / "entries.bin", "ab") as f:
        f.write(uj._LEN.pack(len(payload)) + payload)
    again = RunJournal.open(j.path)
    assert [r.kind for r in again.refs()] == ["DbmsStarted"]
    again.append(DbmsRolledBack("postgres"))
    again._close()
    assert [r.kind for r in RunJournal.open(j.path).refs()] == ["DbmsStarted", "DbmsRolledBack"]
    j.release()


def _journal_with_a_corrupt_middle_record(tmp_path):
    """Three records; the payload of the second is zeroed (same size, framing intact)."""
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.append(BatchImage("postgres", _image()))
    j.append(DbmsDone("postgres"))
    refs = j.refs()
    j.release()
    entries = j.path / "entries.bin"
    data = bytearray(entries.read_bytes())
    start = refs[1].offset
    (size,) = uj._LEN.unpack(data[start:start + 8])
    data[start + 8:start + 8 + size] = b"\x00" * size
    entries.write_bytes(bytes(data))
    return j, start


def test_a_corrupt_record_followed_by_others_is_corruption_not_a_tail(tmp_path):
    j, offset = _journal_with_a_corrupt_middle_record(tmp_path)
    with pytest.raises(JournalCorruptError) as e:
        RunJournal.open(j.path).refs()
    assert e.value.offset == offset
    assert e.value.path == j.path / "entries.bin"
    assert f"corrupt at byte {offset}" in str(e.value)


def test_append_never_truncates_a_corrupt_journal(tmp_path):
    j, _ = _journal_with_a_corrupt_middle_record(tmp_path)
    before = (j.path / "entries.bin").read_bytes()
    again = RunJournal.open(j.path)
    with pytest.raises(JournalCorruptError):
        again.append(DbmsRolledBack("postgres"))
    again.release()
    assert (j.path / "entries.bin").read_bytes() == before


@pytest.mark.parametrize("tail", [
    b"\x00" * 64,  # the file grew, the data never reached the disk (NTFS, XFS)
    uj._LEN.pack(40) + b"\x00" * 40 + b"\x00" * 64,  # size written, payload and more zero-filled
])
def test_a_zero_filled_tail_after_a_crash_is_a_torn_tail_not_corruption(tmp_path, tail):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.release()
    with open(j.path / "entries.bin", "ab") as f:
        f.write(tail)
    again = RunJournal.open(j.path)
    assert [r.kind for r in again.refs()] == ["DbmsStarted"]
    again.append(DbmsRolledBack("postgres"))
    again.release()
    assert [r.kind for r in RunJournal.open(j.path).refs()] == ["DbmsStarted", "DbmsRolledBack"]


def test_a_bad_record_followed_by_zeros_and_then_data_is_still_corruption(tmp_path):
    j, offset = _journal_with_a_corrupt_middle_record(tmp_path)
    with pytest.raises(JournalCorruptError):
        RunJournal.open(j.path).refs()


def test_try_lock_takes_a_pending_journal_and_makes_it_running(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.release()
    again = RunJournal.open(j.path)
    assert again.try_lock()
    assert again.try_lock()  # already held by this object
    pending, running = find_journals(tmp_path)
    assert pending == [] and [r.header.run_id for r in running] == ["run-1"]
    again.release()
    assert [p.header.run_id for p in find_journals(tmp_path)[0]] == ["run-1"]


def test_try_lock_fails_while_another_handle_holds_it(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.release()
    a = RunJournal.open(j.path)
    assert a.try_lock()
    assert RunJournal.open(j.path).try_lock() is False
    a.release()


def test_try_lock_on_a_folder_whose_header_is_gone_is_false_and_holds_nothing(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.release()
    (j.path / "header.json").unlink()
    assert not RunJournal(j.path, j.header).try_lock()
    assert not RunJournal(j.path, j.header).try_lock()
    assert not uj._is_locked(j.path)


def test_try_lock_on_a_folder_that_is_gone_is_false(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.delete()
    assert RunJournal(j.path, j.header).try_lock() is False


def test_rolling_back_marker(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    assert not j.is_rolling_back()
    j.mark_rolling_back()
    assert j.is_rolling_back()
    assert (j.path / uj.ROLLING_BACK).exists()
    j.delete()
    assert not j.path.exists()


def test_a_journal_held_by_a_live_run_is_running_not_pending(tmp_path):
    live = RunJournal.create(tmp_path, _header("live"))
    pending, running = find_journals(tmp_path)
    assert pending == [] and [j.header.run_id for j in running] == ["live"]
    assert find_pending(tmp_path) == []
    live.release()
    pending, running = find_journals(tmp_path)
    assert [j.header.run_id for j in pending] == ["live"] and running == []


def test_a_finished_run_still_held_by_its_owner_is_neither_pending_nor_running(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.mark_done()
    assert find_journals(tmp_path) == ([], [])
    j.delete()
    assert not j.path.exists()


_CHILD = """
import sys
from polyglotimportcsv.undo_journal import JournalHeader, RunJournal
journal = RunJournal.create(sys.argv[1], JournalHeader("child", "2026-12-05T10:00:00", "c", "d", [], {}))
print("ready", flush=True)
sys.stdin.readline()
import os
os._exit(3)
"""


def test_a_run_killed_by_the_os_leaves_a_pending_journal(tmp_path):
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        pending, running = find_journals(tmp_path)
        assert pending == [] and [j.header.run_id for j in running] == ["child"]
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    assert child.returncode == 3
    # Windows releases a dead process's locks after a delay that depends on load.
    deadline = time.monotonic() + 10
    while not find_pending(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert [j.header.run_id for j in find_pending(tmp_path)] == ["child"]


_ROLLBACK_CHILD = """
import sys
from polyglotimportcsv.undo_journal import RunJournal
journal = RunJournal.open(sys.argv[1])
assert journal.try_lock()
journal.mark_rolling_back()
print("ready", flush=True)
sys.stdin.readline()
"""


def test_a_journal_locked_by_another_process_cannot_be_locked(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.release()
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    child = subprocess.Popen(
        [sys.executable, "-c", _ROLLBACK_CHILD, str(j.path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        mine = RunJournal.open(j.path)
        assert mine.try_lock() is False
        assert mine.is_rolling_back()
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    deadline = time.monotonic() + 10
    while not mine.try_lock() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert mine._lock_fh is not None
    mine.release()


def test_a_torn_header_is_skipped_with_a_warning_naming_the_folder(tmp_path, caplog):
    good = RunJournal.create(tmp_path, _header("good"))
    good.release()
    torn = tmp_path / "torn"
    torn.mkdir()
    (torn / "header.json").write_text('{"run_id": "torn", "sta', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert [j.header.run_id for j in find_pending(tmp_path)] == ["good"]
    assert str(torn) in caplog.text


def test_the_header_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(uj.os, "replace", refuse)
    with pytest.raises(OSError):
        RunJournal.create(tmp_path, _header())
    monkeypatch.undo()
    assert not (tmp_path / "run-1" / "header.json").exists()
    assert find_journals(tmp_path) == ([], [])


def test_append_forces_the_record_to_disk(tmp_path, monkeypatch):
    j = RunJournal.create(tmp_path, _header())
    sizes = []
    monkeypatch.setattr(uj.os, "fsync", lambda fd: sizes.append(os.fstat(fd).st_size))
    j.append(DbmsStarted("postgres"))
    assert len(sizes) == 1
    assert sizes[0] == j.size_bytes > 0  # the record was already written and flushed


def test_native_values_round_trip(tmp_path):
    present = [{
        "a": Decimal("1.10"), "b": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "c": date(2026, 1, 2),
        "d": UUID("12345678-1234-5678-1234-567812345678"), "e": None, "f": b"\x00\xff",
    }]
    original = _image(present)
    j = RunJournal.create(tmp_path, _header())
    j.append(BatchImage("postgres", original))
    loaded = j.load(j.refs()[0])
    assert loaded.image.present == original.present
    assert loaded.image.rows == 3


def test_find_pending_skips_and_removes_finished_runs(tmp_path):
    a = RunJournal.create(tmp_path, _header("a"))
    a.release()  # as after a crash: nothing holds the run any more
    b = RunJournal.create(tmp_path, _header("b"))
    b.mark_done()
    b.release()
    assert [p.header.run_id for p in find_pending(tmp_path)] == ["a"] and not b.path.exists()
    assert a.path.exists()


def test_find_pending_ignores_folders_without_header_and_missing_root(tmp_path):
    (tmp_path / "stray").mkdir()
    assert find_pending(tmp_path) == []
    assert find_pending(tmp_path / "nope") == []


def test_delete_removes_the_run_folder(tmp_path):
    j = RunJournal.create(tmp_path, _header())
    j.append(DbmsStarted("postgres"))
    j.delete()
    assert not j.path.exists()


def test_delete_removes_the_header_first(tmp_path, monkeypatch):
    j = RunJournal.create(tmp_path, _header())
    seen = {}

    def spy(path, *a, **k):
        seen["header_left"] = (Path(path) / "header.json").exists()

    monkeypatch.setattr(uj.shutil, "rmtree", spy)
    j.delete()
    assert seen == {"header_left": False}
    assert find_pending(tmp_path) == []  # what is left of the folder is not a pending run


def test_delete_releases_the_lock_only_after_the_header_is_gone(tmp_path, monkeypatch):
    # Otherwise another process could see an unlocked run with a header and no
    # done marker between the two steps, and take it for a pending one.
    j = RunJournal.create(tmp_path, _header())
    seen = {}
    release = RunJournal.release

    def spy(self):
        seen.setdefault("header_left", (self.path / "header.json").exists())
        release(self)

    monkeypatch.setattr(RunJournal, "release", spy)
    j.delete()
    assert seen == {"header_left": False}


def test_delete_keeps_the_lock_when_the_header_cannot_be_removed(tmp_path, monkeypatch):
    # The journal is still there: released, it would be pending to every other
    # process while its owner (an import about to roll back) still uses it.
    j = RunJournal.create(tmp_path, _header())
    unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name == "header.json":
            raise PermissionError("locked")
        return unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(OSError):
        j.delete()
    monkeypatch.undo()
    assert j._lock_fh is not None
    assert RunJournal.open(j.path).try_lock() is False
    j.release()
    pending, running = find_journals(tmp_path)
    assert running == [] and [p.header.run_id for p in pending] == ["run-1"]


def test_delete_does_not_hide_a_header_that_cannot_be_removed(tmp_path, monkeypatch):
    j = RunJournal.create(tmp_path, _header())

    def refuse(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(PermissionError):
        j.delete()
    monkeypatch.undo()
    assert (j.path / "header.json").exists()


def test_find_pending_survives_a_finished_run_it_cannot_delete(tmp_path, monkeypatch):
    b = RunJournal.create(tmp_path, _header("b"))
    b.mark_done()
    b.release()

    def refuse(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(RunJournal, "delete", refuse)
    assert find_pending(tmp_path) == []


def test_journal_root_honours_the_environment_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYGLOTIMPORTCSV_JOURNAL_DIR", str(tmp_path / "j"))
    assert journal_root() == tmp_path / "j"


def test_new_run_id_is_unique_and_sortable():
    a, b = uj.new_run_id(), uj.new_run_id()
    assert a != b and len(a.split("-")) == 3


@pytest.mark.parametrize("dbms,expected_keys", [
    ("postgres", {"host", "port", "database", "schema"}), ("mongodb", {"uri", "database"}),
    ("cassandra", {"hosts", "port", "keyspace"}), ("redis", {"host", "port", "db"}),
    ("neo4j", {"uri", "database"}),
])
def test_target_identity_never_carries_secrets(dbms, expected_keys):
    cfg = load_dbms_config(ECOMMERCE / "dbms_config.json")[dbms]
    ident = target_identity(dbms, cfg)
    assert set(ident) == expected_keys and "password" not in json.dumps(ident)
    if "uri" in expected_keys:
        # the query string can carry TLS or auth secrets too
        uri = "scheme://u:pw@h:1/db?tlsCertificateKeyFilePassword=s3cret&authMechanismProperties=TOKEN:t0k"
        ident = target_identity(dbms, {**cfg, "connection": {**cfg["connection"], "uri": uri}})
        text = json.dumps(ident)
        assert ident["uri"] == "scheme://h:1/db"
        assert not any(secret in text for secret in ("pw", "s3cret", "t0k"))


def test_target_identity_strips_credentials_from_a_mongodb_uri():
    ident = target_identity("mongodb", {"connection": {"uri": "mongodb://u:secret@h:27017/?x=1", "database": "d"}})
    assert ident["uri"] == "mongodb://h:27017/"


def test_target_identity_fills_the_sinks_defaults():
    assert target_identity("redis", {"connection": {}}) == {"host": "127.0.0.1", "port": 6379, "db": 0}
