"""rollback_run: undo a run journal, DBMS by DBMS, newest write first."""

from pathlib import Path

import pytest

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.metrics import MetricsCollector
from polyglotimportcsv.rollback import rollback_run
from polyglotimportcsv.undo_journal import (
    BatchImage,
    BeforeImage,
    DbmsDone,
    DbmsRolledBack,
    DbmsStarted,
    JournalHeader,
    RunJournal,
    Structure,
    StructureCreated,
    StructureDropped,
)


def make_journal(tmp_path, entries):
    header = JournalHeader("run1", "2026-12-06T10:00:00", "c.json", "d.json", [], {})
    j = RunJournal.create(tmp_path, header)
    for e in entries:
        j.append(e)
    return j


def img(target="t", n=1):
    return BeforeImage("rows", target, ("id",), [(i,) for i in range(n)], [])


class FakeSink:
    log = []  # shared (dbms-tagged) call log

    def __init__(self, dbms, fail_on=None):
        self.dbms, self.fail_on = dbms, fail_on
        self.calls, self.undone, self.dropped, self.restored = [], [], [], []
        self.closed = False

    def _rec(self, s):
        self.calls.append(s)
        FakeSink.log.append((self.dbms, s))

    def undo_image(self, image):
        if self.fail_on == "undo":
            raise RuntimeError("boom")
        self._rec("undo img")
        self.undone.append(image)
        return image.rows

    def drop_structure(self, s):
        self._rec(f"drop {s.name}")
        self.dropped.append(s)

    def restore_structure(self, s):
        self._rec(f"restore {s.name}")
        self.restored.append(s)

    def close(self):
        self._rec("close")
        self.closed = True


def factories(*names, **fail):
    built = {}

    def mk(name):
        def f(cfg):
            if name in fail and fail[name] == "connect":
                raise ConnectionError("refused")
            s = FakeSink(name, fail.get(name))
            built[name] = s
            return s
        return f

    FakeSink.log = []
    return {n: mk(n) for n in names}, built


def cfgs(*names):
    return {n: {} for n in names}


def test_dbms_are_undone_in_reverse_write_order(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()), BatchImage("postgres", img()),
        DbmsStarted("mongodb"), BatchImage("mongodb", img()),
    ])
    f, _ = factories("postgres", "mongodb")
    rollback_run(j, f, cfgs("postgres", "mongodb"))
    firsts = []
    for d, _c in FakeSink.log:
        if d not in firsts:
            firsts.append(d)
    assert firsts == ["mongodb", "postgres"]


def test_images_are_undone_newest_first(tmp_path):
    i1, i2 = img(n=1), img(n=2)
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", i1), BatchImage("postgres", i2),
    ])
    f, built = factories("postgres")
    rollback_run(j, f, cfgs("postgres"))
    assert built["postgres"].undone == [i2, i1]


def test_images_of_structures_created_by_the_run_are_skipped_and_the_structures_dropped(tmp_path):
    t = Structure("table", "t", True)
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), StructureCreated("postgres", t), BatchImage("postgres", img("t")),
    ])
    f, built = factories("postgres")
    rollback_run(j, f, cfgs("postgres"))
    assert built["postgres"].undone == [] and built["postgres"].dropped == [t]


def test_foreign_keys_go_first_and_preexisting_ones_come_back_last(tmp_path):
    fk_a = Structure("foreign_key", "fk_a", parent="t", ddl="ADD a")
    fk_b = Structure("foreign_key", "fk_b", parent="t", ddl="ADD b")
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), StructureDropped("postgres", fk_a),
        BatchImage("postgres", img()),
        StructureCreated("postgres", fk_a), StructureCreated("postgres", fk_b),
        DbmsDone("postgres"),
    ])
    f, built = factories("postgres")
    rollback_run(j, f, cfgs("postgres"))
    assert built["postgres"].calls == [
        "drop fk_a", "drop fk_b", "undo img", "restore fk_a", "close"]


def test_an_unreachable_dbms_stays_pending_and_the_others_are_restored(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()),
        DbmsStarted("mongodb"), BatchImage("mongodb", img()),
        DbmsStarted("cassandra"), BatchImage("cassandra", img()),
    ])
    f, _ = factories("postgres", "mongodb", "cassandra", cassandra="connect")
    res = rollback_run(j, f, cfgs("postgres", "mongodb", "cassandra"))
    assert res.rolled_back == ["mongodb", "postgres"]
    assert res.pending == {"cassandra": "ConnectionError: refused"}
    assert not res.ok and j.path.exists()


def test_a_failing_undo_closes_the_sink_and_keeps_the_dbms_pending(tmp_path):
    j = make_journal(tmp_path, [DbmsStarted("postgres"), BatchImage("postgres", img())])
    f, built = factories("postgres", postgres="undo")
    res = rollback_run(j, f, cfgs("postgres"))
    assert res.pending == {"postgres": "RuntimeError: boom"}
    assert built["postgres"].closed


def test_keyboard_interrupt_propagates_and_leaves_the_journal(tmp_path):
    j = make_journal(tmp_path, [DbmsStarted("postgres"), BatchImage("postgres", img())])

    def factory(cfg):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        rollback_run(j, {"postgres": factory}, cfgs("postgres"))
    assert j.path.exists()


def test_a_dbms_already_rolled_back_is_skipped(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()),
        DbmsStarted("mongodb"), BatchImage("mongodb", img()), DbmsRolledBack("mongodb"),
    ])
    f, built = factories("postgres", "mongodb")
    res = rollback_run(j, f, cfgs("postgres", "mongodb"))
    assert "mongodb" not in built
    assert res.rolled_back == ["postgres"]


def test_second_run_skips_the_dbms_restored_by_the_first(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()),
        DbmsStarted("mongodb"), BatchImage("mongodb", img()),
    ])
    f, _ = factories("postgres", "mongodb", mongodb="connect")
    first = rollback_run(j, f, cfgs("postgres", "mongodb"))
    assert first.pending and first.rolled_back == ["postgres"]
    f2, built2 = factories("postgres", "mongodb")
    second = rollback_run(j, f2, cfgs("postgres", "mongodb"))
    assert "postgres" not in built2
    assert second.ok and second.rolled_back == ["mongodb"]
    assert not j.path.exists()


def test_the_journal_is_deleted_when_everything_is_restored(tmp_path):
    j = make_journal(tmp_path, [DbmsStarted("postgres"), BatchImage("postgres", img())])
    f, _ = factories("postgres")
    res = rollback_run(j, f, cfgs("postgres"))
    assert res.ok and not j.path.exists()


def test_a_rollback_metric_is_recorded_per_dbms(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img(n=3)), BatchImage("postgres", img(n=1)),
        DbmsStarted("mongodb"), BatchImage("mongodb", img(n=1)),
    ])
    f, _ = factories("postgres", "mongodb")
    c = MetricsCollector()
    res = rollback_run(j, f, cfgs("postgres", "mongodb"), collector=c)
    assert [(m.dbms, m.phase, m.rows) for m in c.entries()] == [
        ("mongodb", "rollback", 1), ("postgres", "rollback", 4)]
    assert res.records == 5


def test_summary_names_restored_and_pending_dbms(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), DbmsStarted("mongodb"), DbmsStarted("cassandra"),
        BatchImage("cassandra", img()),
    ])
    f, _ = factories("postgres", "mongodb", "cassandra", cassandra="connect")
    res = rollback_run(j, f, cfgs("postgres", "mongodb", "cassandra"))
    s = res.summary(Path("data/ecommerce/import_config.json"))
    assert "Rolled back: mongodb, postgres." in s
    assert "Still pending: cassandra" in s
    assert "polyglotimportcsv --config data/ecommerce/import_config.json --rollback" in s


def test_a_dbms_with_nothing_to_undo_is_marked_rolled_back_without_connecting(tmp_path):
    # It failed while connecting: only DbmsStarted is in the journal.
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()), DbmsStarted("mongodb"),
    ])
    f, built = factories("postgres", "mongodb", mongodb="connect")
    res = rollback_run(j, f, cfgs("postgres", "mongodb"))
    assert res.ok and res.rolled_back == ["mongodb", "postgres"]
    assert "mongodb" not in built and not j.path.exists()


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


def test_a_failed_rolled_back_mark_does_not_break_the_next_rollback(tmp_path):
    j = make_journal(tmp_path, [
        DbmsStarted("postgres"), BatchImage("postgres", img()),
        DbmsStarted("mongodb"), BatchImage("mongodb", img()),
    ])
    j._fh = _TornOnce(j._fh)  # the DbmsRolledBack of mongodb (undone first) is torn
    f, _ = factories("postgres", "mongodb")
    first = rollback_run(j, f, cfgs("postgres", "mongodb"))
    assert first.rolled_back == ["postgres"] and "mongodb" in first.pending
    j.release()  # the run ends; --rollback opens the journal again
    f2, built2 = factories("postgres", "mongodb")
    second = rollback_run(RunJournal.open(j.path), f2, cfgs("postgres", "mongodb"))
    assert second.ok and second.rolled_back == ["mongodb"] and "postgres" not in built2
    assert not j.path.exists()


def test_rollback_run_uses_the_refs_it_is_given(tmp_path):
    j = make_journal(tmp_path, [DbmsStarted("postgres"), BatchImage("postgres", img())])
    f, built = factories("postgres")
    result = rollback_run(j, f, cfgs("postgres"), refs=[])
    assert built == {} and result.rolled_back == []
    j.release()


def test_rollback_run_turns_an_unreadable_journal_into_a_business_error(tmp_path, monkeypatch):
    j = make_journal(tmp_path, [DbmsStarted("postgres"), BatchImage("postgres", img())])

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(RunJournal, "refs", denied)
    f, built = factories("postgres")
    with pytest.raises(ImportExecutionError, match="cannot be read: denied"):
        rollback_run(j, f, cfgs("postgres"))
    assert built == {}
    j.release()


def test_corrupt_message_with_older_runs_pending_says_to_roll_them_back(tmp_path):
    from polyglotimportcsv.business_exception import JournalCorruptError
    from polyglotimportcsv.rollback import corrupt_journal_message

    j = make_journal(tmp_path, [])
    exc = JournalCorruptError(j.path / "entries.bin", 8)
    with_older = corrupt_journal_message(exc, j, tmp_path, 1, 2)
    assert "imports work again" not in with_older.split("then")[0]
    assert "run --rollback again" in with_older
    alone = corrupt_journal_message(exc, j, tmp_path, 0, 0)
    assert "imports work again" in alone and "--rollback again" not in alone
    j.release()
