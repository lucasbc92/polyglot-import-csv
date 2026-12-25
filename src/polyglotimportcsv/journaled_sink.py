"""A sink that writes the before-image of every batch to the run journal first.

``JournaledSink`` wraps a ``DbmsSink`` that implements the rollback contract
(``missing_partition``, ``snapshot``, ``undo_image``, ``drop_structure``; see
``dbms_sink``). Before each write it reads what the batch is about to overwrite
(``snapshot``), appends it to the journal (``RunJournal.append`` returns after
fsync), and only then lets the inner sink write. If the append fails the batch is
not written and the error propagates.

Structures the run creates or drops are journaled before the command that does it,
because afterwards their absence can no longer be observed.
"""

from __future__ import annotations

import time
from typing import Any, List

import pandas as pd

from polyglotimportcsv.undo_journal import (
    BatchImage,
    DbmsDone,
    RunJournal,
    Structure,
    StructureCreated,
    StructureDropped,
)


class JournaledSink:
    """Implements ``DbmsSink`` over ``sink``, journaling for ``dbms``.

    ``seconds`` is the time spent on snapshots and journal appends (never the inner
    write); ``rows`` sums ``BeforeImage.rows`` over the images journaled.
    ``write_relationships`` exists only when the inner sink has it (a sink that writes
    relationships without ``snapshot_relationships`` fails loudly on the first write),
    because the engine probes for it with ``getattr``. ``abort`` aborts the inner sink
    and journals nothing more: the DBMS stays unfinished, for the rollback to undo.
    """

    def __init__(self, dbms: str, sink: Any, journal: RunJournal) -> None:
        self.dbms = dbms
        self._sink = sink
        self._journal = journal
        self._empty: set = set()  # partitions created by this run: nothing to snapshot
        self.seconds = 0.0
        self.rows = 0

    def __getattr__(self, name: str) -> Any:
        if name == "write_relationships":
            inner = getattr(self._sink, "write_relationships", None)
            if inner is None:
                raise AttributeError(name)
            return self._write_relationships
        raise AttributeError(name)

    def _append(self, entry: object) -> None:
        start = time.perf_counter()
        try:
            self._journal.append(entry)
        finally:
            self.seconds += time.perf_counter() - start

    def _append_structures(self, entry_type: type, structures: List[Structure]) -> None:
        for structure in structures:
            self._append(entry_type(self.dbms, structure))

    def _optional(self, name: str) -> List[Structure]:
        hook = getattr(self._sink, name, None)
        return list(hook()) if hook is not None else []

    def create_schema(self) -> None:
        self._append_structures(StructureDropped, self._optional("dropped_by_schema"))
        self._append_structures(StructureCreated, self._optional("missing_schema"))
        self._sink.create_schema()

    def ensure_partition(self, partition_name: str, binding: Any) -> None:
        missing = self._sink.missing_partition(partition_name, binding)
        self._append_structures(StructureCreated, missing)
        if any(s.implies_empty for s in missing):
            self._empty.add(partition_name)
        self._sink.ensure_partition(partition_name, binding)

    def _journal_image(self, image: Any) -> None:
        self._append(BatchImage(self.dbms, image))
        self.rows += image.rows

    def write_batch(self, partition_name: str, binding: Any, batch: pd.DataFrame) -> int:
        if partition_name not in self._empty:
            start = time.perf_counter()
            image = self._sink.snapshot(partition_name, binding, batch)
            self.seconds += time.perf_counter() - start
            self._journal_image(image)
        return self._sink.write_batch(partition_name, binding, batch)

    def _write_relationships(
        self, rname: str, rspec: Any, from_binding: Any, to_binding: Any, batch: pd.DataFrame
    ) -> int:
        snapshot = getattr(self._sink, "snapshot_relationships", None)
        if snapshot is None:
            raise NotImplementedError(
                f"{self.dbms} writes relationships but cannot snapshot them: "
                "the write could not be undone"
            )
        start = time.perf_counter()
        image = snapshot(rname, rspec, from_binding, to_binding, batch)
        self.seconds += time.perf_counter() - start
        self._journal_image(image)
        return self._sink.write_relationships(rname, rspec, from_binding, to_binding, batch)

    def close(self) -> None:
        self._append_structures(StructureCreated, self._optional("missing_on_close"))
        self._sink.close()
        self._append(DbmsDone(self.dbms))

    def abort(self) -> None:
        self._sink.abort()
