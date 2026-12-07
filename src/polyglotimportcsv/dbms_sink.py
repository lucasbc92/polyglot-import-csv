"""Write port of the import: one adapter per DBMS.

``DbmsSink`` is the boundary between the DBMS-agnostic orchestrator
(``stream_runner.run_stream_import``) and each DBMS's product-specific
adapter (``PostgresSink``, ``MongoSink``, ``CassandraSink``, ``RedisSink``,
``Neo4jSink``). The orchestrator never speaks SQL/Cypher and never
deduplicates rows: both are the sink's responsibility. Row-shaping for the
target DBMS happens inside ``write_batch``.

Rollback contract
-----------------
To let a failed write be undone, each adapter also provides (``Structure`` and
``BeforeImage`` live in ``undo_journal``)::

    missing_partition(partition_name, binding) -> List[Structure]
        what ``ensure_partition`` is about to create
    snapshot(partition_name, binding, batch) -> BeforeImage
        the state of the batch's keys before ``write_batch`` touches them
    undo_image(image) -> int
        delete the keys in ``image.absent``, rewrite the records in
        ``image.present``; return how many; repeating the call changes nothing
    drop_structure(structure) -> None
        always ``IF EXISTS``

and, optionally (looked up with ``getattr``; the default is "none"):
``missing_schema()``, ``dropped_by_schema()``, ``missing_on_close()``,
``restore_structure(structure)`` and
``snapshot_relationships(rname, rspec, from_binding, to_binding, batch)``.

``snapshot`` shapes the batch as ``write_batch`` does (same keys, empty ones
dropped, repeated ones kept once) and reads only those keys. ``undo_image`` and
``drop_structure`` work on an adapter built from the ``dbms_cfg`` alone, with no
``ensure_partition`` before.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Protocol

import pandas as pd

from polyglotimportcsv.stream_binding import EntityBinding


class DbmsSink(Protocol):
    """One DBMS's streaming write adapter."""

    def create_schema(self) -> None:
        """Data-independent DBMS-level setup (e.g. keyspace/database). May be a no-op.

        Called at most once per run, before any chunk is processed. Must NOT
        depend on any bound entity: it is given none (per-entity setup belongs
        in ``ensure_partition``).
        """
        ...

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        """Create the partition's table/collection/etc if it does not exist yet.

        Called lazily, once per distinct partition, right before that
        partition's first ``write_batch``.
        """
        ...

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        """Shape and write one already-cast batch of rows; return the row count written."""
        ...

    def close(self) -> None:
        """Release any held resources (connections, sessions, pipelines, ...)."""
        ...


#: Builds a DbmsSink from a DBMS's dbms_cfg (e.g. config["postgres"]).
SinkFactory = Callable[[Dict[str, Any]], "DbmsSink"]
