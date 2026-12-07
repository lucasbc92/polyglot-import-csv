"""Run an import that dies mid-write, as a killed process would (tests/test_rollback_live.py).

Usage: python tests/live_kill_driver.py <import_config> <dbms_config>

Imports with the Cassandra adapter wrapped so that its second ``write_batch`` ends
the process with ``os._exit(3)``: no exception handler, no ``finally``, no rollback.
Write batches of 10 rows give Cassandra's one partition several batches. The journal
is left pending, as after a crash or a closed terminal.
"""

from __future__ import annotations

import os
import sys

from polyglotimportcsv.runner import run_import
from polyglotimportcsv.sinks import default_sink_factories


class _DiesOnSecondBatch:
    def __init__(self, sink):
        self._sink = sink
        self._batches = 0

    def __getattr__(self, name):
        return getattr(self._sink, name)

    def write_batch(self, partition_name, binding, batch):
        self._batches += 1
        if self._batches == 2:
            os._exit(3)
        return self._sink.write_batch(partition_name, binding, batch)


def main(config_path: str, dbms_config_path: str) -> None:
    factories = default_sink_factories()
    cassandra = factories["cassandra"]
    factories["cassandra"] = lambda cfg: _DiesOnSecondBatch(cassandra(cfg))
    run_import(config_path, dbms_config_path=dbms_config_path, sink_factories=factories,
               batch_size=10)
    sys.exit(0)  # not reached when the kill works


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
