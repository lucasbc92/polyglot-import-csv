"""Inject a write failure into one DBMS's adapter, to exercise the rollback.

``failing_sink_factories`` wraps the factory of one DBMS so that its adapter raises
``ImportExecutionError("injected failure")`` at a chosen point:

- ``point="write"``: on ``write_batch`` call number ``after_batches + 1``;
- ``point="close"``: on ``close()``, before the call reaches the adapter.

Every other attribute is forwarded to the real adapter, the rollback methods and
``write_relationships`` included, and an attribute the adapter lacks stays absent
(the engine probes the optional hooks with ``getattr``).

Only the first adapter the wrapped factory builds is faulty. The import builds one
adapter per DBMS; the rollback then builds new ones from the same factories, and
those must work, or the injected fault would also block the rollback.
"""

from __future__ import annotations

from typing import Any, Dict

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.dbms_sink import SinkFactory

POINTS = ("write", "close")
#: The text of the injected error; the benchmark tells it from a real failure by it.
INJECTED_FAILURE = "injected failure"


class _FailingSink:
    def __init__(self, sink: Any, point: str, after_batches: int) -> None:
        self._sink = sink
        self._point = point
        self._after = after_batches
        self._batches = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sink, name)

    def write_batch(self, partition_name: str, binding: Any, batch: Any) -> int:
        if self._point == "write":
            if self._batches >= self._after:
                raise ImportExecutionError(INJECTED_FAILURE)
            self._batches += 1
        return self._sink.write_batch(partition_name, binding, batch)

    def close(self) -> None:
        if self._point == "close":
            raise ImportExecutionError(INJECTED_FAILURE)
        self._sink.close()


def failing_sink_factories(
    factories: Dict[str, SinkFactory], *, dbms: str, point: str, after_batches: int = 1
) -> Dict[str, SinkFactory]:
    """``factories`` with the adapter of ``dbms`` failing at ``point`` (see the module)."""
    if point not in POINTS:
        raise ValueError(f"Unknown failure point {point!r}: use one of {', '.join(POINTS)}")
    if dbms not in factories:
        raise ValueError(f"No sink factory for {dbms}")
    inner = factories[dbms]
    built = []

    def build(dbms_cfg: Dict[str, Any]) -> Any:
        sink = inner(dbms_cfg)
        built.append(sink)
        return _FailingSink(sink, point, after_batches) if len(built) == 1 else sink

    return {**factories, dbms: build}
