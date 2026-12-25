"""RedisSink: DbmsSink adapter for Redis.

Shapes each batch into key-value pairs (``_kv_pairs`` -> ``redis_payloads``: a JSON value,
or the fields of a hash for ``value_type: hash``) and writes the pairs with
``_write_batched`` (``client.pipeline``: SET, or DEL + HSET for a hash).
"""

from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.importers.redis_importer import (
    _default_redis_client,
    _kv_pairs,
    _write_batched,
)
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.undo_journal import BeforeImage, Structure


class RedisSink:
    """Streams cast batches into Redis keys, one pipeline per ``write_batch``."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, client_factory=_default_redis_client):
        conn = dbms_cfg.get("connection") or {}
        self._client = client_factory(conn)
        try:
            self._client.ping()
        except Exception as e:
            raise ImportExecutionError(f"Redis connection failed: {e}") from e

    def create_schema(self) -> None:
        """No-op: Redis has no DDL."""

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        """No-op: Redis keys need no partition/table setup."""

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        pairs = _kv_pairs(batch, binding.cfg)
        if not pairs:
            return 0
        # A single pipeline covers the whole (already write-batch-sized) batch:
        # pass batch=len(pairs) so `_write_batched` issues exactly one
        # pipeline execute() instead of re-chunking at its own default of 1000.
        return _write_batched(self._client, pairs, lambda n: None, batch=len(pairs))

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        """Redis has no structures to create."""
        return []

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        """Capture every key ``write_batch`` would SET, with one pipeline of DUMP + PTTL.

        DUMP/RESTORE instead of MGET/SET: MGET returns nil for non-string keys
        (hash, list, set...) and a plain SET restore would lose the key's TTL, so
        only DUMP (any type, never decoded: bytes) plus PTTL restores the key exactly.
        """
        keys = list(dict.fromkeys(k for k, _ in _kv_pairs(batch, binding.cfg)))
        absent: List[tuple] = []
        present: List[Dict[str, Any]] = []
        if keys:
            pipe = self._client.pipeline(transaction=False)
            for key in keys:
                pipe.dump(key)
                pipe.pttl(key)
            results = pipe.execute()
            for i, key in enumerate(keys):
                dumped, pttl = results[2 * i], results[2 * i + 1]
                if dumped is None:
                    absent.append((key,))
                else:
                    present.append({"key": key, "value": dumped, "pttl": int(pttl)})
        return BeforeImage("rows", partition_name, ("key",), absent, present)

    def undo_image(self, image: BeforeImage) -> int:
        """DELETE the keys that did not exist, then RESTORE the old ones (one pipeline).

        RESTORE ... REPLACE brings back the value of any type; ttl is the recorded
        PTTL, or 0 (no expiry) when the key had none.
        """
        if not image.rows:
            return 0
        pipe = self._client.pipeline(transaction=False)
        for (key,) in image.absent:
            pipe.delete(key)
        for rec in image.present:
            pipe.restore(rec["key"], max(int(rec["pttl"]), 0), rec["value"], replace=True)
        pipe.execute()
        return image.rows

    def drop_structure(self, structure: Structure) -> None:
        """No-op: Redis has no structures."""

    def close(self) -> None:
        """Close the client's connection pool."""
        self._client.close()

    def abort(self) -> None:
        self._client.close()
