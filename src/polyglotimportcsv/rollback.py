"""Undo a run journal, newest write first, one DBMS at a time.

For each DBMS the journal says what the run did: structures it dropped
(``StructureDropped``), structures it created (``StructureCreated``) and the
before-image of every batch (``BatchImage``). Rolling back reverses that:
foreign keys go first (so no constraint blocks the restore), then the images
newest first, then the structures the run created, then the ones it dropped
come back. A DBMS that fails stays pending; the journal is deleted only when
every DBMS is restored.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from polyglotimportcsv.business_exception import ImportExecutionError, JournalCorruptError
from polyglotimportcsv.dbms_sink import SinkFactory
from polyglotimportcsv.metrics import MetricsCollector
from polyglotimportcsv.reporting import note, warn
from polyglotimportcsv.undo_journal import (
    DbmsRolledBack,
    EntryRef,
    RunJournal,
    Structure,
)


@dataclass
class RollbackResult:
    rolled_back: List[str] = field(default_factory=list)
    pending: Dict[str, str] = field(default_factory=dict)  # dbms -> "<ErrorType>: <message>"
    records: int = 0
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.pending

    def summary(self, config_path: Path) -> str:
        lines = []
        if self.rolled_back:
            lines.append(f"Rolled back: {', '.join(self.rolled_back)}.")
        if self.pending:
            items = ", ".join(f"{d} ({e})" for d, e in self.pending.items())
            lines.append(f"Still pending: {items}.")
            lines.append(
                "Fix the cause and run: "
                f"polyglotimportcsv --config {Path(config_path).as_posix()} --rollback"
            )
        return "\n".join(lines)


def remove_journal(journal: RunJournal) -> bool:
    """Delete the journal folder; warn with its path when that fails. True when removed."""
    try:
        journal.delete()
    except OSError as exc:
        warn(
            f"The rollback journal could not be removed: {journal.path} ({exc}). "
            "Delete that folder by hand."
        )
        return False
    return True


def corrupt_journal_message(
    exc: JournalCorruptError, journal: RunJournal, root: Path, newer_done: int, older_pending: int
) -> str:
    """What to tell the user when ``journal`` cannot be rolled back because it is corrupt."""
    counts = ""
    if newer_done:
        counts += f"; {newer_done} newer run(s) were rolled back"
    if older_pending:
        counts += f"; {older_pending} older run(s) still pending"
    if older_pending:
        after = (", then run --rollback again for the older run(s); imports work again after "
                 "that. Its before-images stay in the moved folder for inspection.")
    else:
        after = ": imports work again, and its before-images stay in the moved folder for inspection."
    return (
        f"{exc}, so run {journal.header.run_id} cannot be rolled back{counts}. To go on without "
        f"it, move that folder ({journal.path}) out of {root}{after}"
    )


def read_refs(journal: RunJournal) -> List[EntryRef]:
    """``journal.refs()``; a file that cannot be read is a business error naming it.

    ``JournalCorruptError`` passes through as it is.
    """
    try:
        return journal.refs()
    except OSError as exc:
        raise ImportExecutionError(
            f"The rollback journal {journal.path} cannot be read: {exc}"
        ) from exc


# The entry kinds that record a change to undo.
_UNDOABLE = frozenset({"StructureCreated", "StructureDropped", "BatchImage"})


def _group_refs(refs: List[EntryRef]) -> Dict[str, Dict[str, List[EntryRef]]]:
    """dbms -> entry kind -> refs, in journal order; keys follow the DbmsStarted order."""
    groups: Dict[str, Dict[str, List[EntryRef]]] = {}
    for ref in refs:
        if ref.kind == "DbmsStarted":
            groups.setdefault(ref.dbms, {})
        if ref.dbms in groups:
            groups[ref.dbms].setdefault(ref.kind, []).append(ref)
    return groups


def _structures(journal: RunJournal, refs: List[EntryRef]) -> List[Structure]:
    return [journal.load(r).structure for r in refs]


def _undo_dbms(
    journal: RunJournal, dbms: str, sink: Any, kinds: Dict[str, List[EntryRef]]
) -> int:
    created = _structures(journal, kinds.get("StructureCreated", []))
    dropped = _structures(journal, kinds.get("StructureDropped", []))

    fks: Dict[str, Structure] = {}
    for s in dropped + created:
        if s.kind == "foreign_key":
            fks.setdefault(s.name, s)
    for s in fks.values():
        sink.drop_structure(s)

    empties = {s.name for s in created if s.implies_empty}
    records = 0
    for ref in reversed(kinds.get("BatchImage", [])):
        image = journal.load(ref).image
        if image.target not in empties:
            records += sink.undo_image(image)

    for s in reversed([s for s in created if s.kind != "foreign_key"]):
        sink.drop_structure(s)
    if dropped:
        restore = getattr(sink, "restore_structure")
        for s in dropped:
            restore(s)
    return records


def rollback_run(
    journal: RunJournal,
    sink_factories: Dict[str, SinkFactory],
    dbms_cfgs: Dict[str, Dict[str, Any]],
    *,
    collector: Optional[MetricsCollector] = None,
    refs: Optional[List[EntryRef]] = None,
) -> RollbackResult:
    """Undo ``journal``; ``refs`` are its records when the caller already read them."""
    groups = _group_refs(read_refs(journal) if refs is None else refs)
    done = {dbms for dbms, k in groups.items() if "DbmsRolledBack" in k}
    result = RollbackResult()
    total_start = time.perf_counter()

    for dbms in reversed(list(groups)):
        if dbms in done:
            continue
        start = time.perf_counter()
        sink = None
        try:
            if _UNDOABLE.isdisjoint(groups[dbms]):
                # It failed before changing anything (e.g. while connecting): no
                # connection is needed to call it rolled back.
                records = 0
            else:
                sink = sink_factories[dbms](dbms_cfgs[dbms])
                records = _undo_dbms(journal, dbms, sink, groups[dbms])
                sink.close()
                sink = None
            journal.append(DbmsRolledBack(dbms))
        except Exception as exc:
            if sink is not None:
                try:
                    sink.close()
                except Exception:
                    pass  # keep the original error
            result.pending[dbms] = f"{type(exc).__name__}: {exc}"
            warn(f"Rollback of {dbms} failed and stays pending: {result.pending[dbms]}")
            continue
        seconds = time.perf_counter() - start
        result.rolled_back.append(dbms)
        result.records += records
        note(f"Rolled back {dbms}: {records} records restored.")
        if collector is not None:
            collector.record(dbms, "*", "rollback", rows=records, seconds=seconds)

    result.seconds = time.perf_counter() - total_start
    if result.ok:
        remove_journal(journal)
    return result
