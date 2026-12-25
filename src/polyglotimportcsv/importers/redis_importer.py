"""Redis helpers shared by ``RedisSink``: client, key-value shaping and pipelined writes."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, Union

import redis

from polyglotimportcsv.row_shaping import redis_hash_from_row, redis_payload_from_row
from polyglotimportcsv.row_view import iter_rows

#: A JSON string (``value_type`` json, the default) or the fields of a hash.
RedisValue = Union[str, Dict[str, str]]


def _default_redis_client(conn: Dict[str, Any], timeout: Optional[float] = None):
    """``timeout`` (seconds) bounds connecting and each reply."""
    options: Dict[str, Any] = {}
    if timeout is not None:
        options = {"socket_connect_timeout": timeout, "socket_timeout": timeout}
    return redis.Redis(
        host=conn.get("host", "127.0.0.1"),
        port=int(conn.get("port", 6379)),
        db=int(conn.get("db", 0)),
        password=conn.get("password") or None,
        decode_responses=True,
        **options,
    )


def _kv_pairs(part_df, entity_cfg) -> List[Tuple[str, RedisValue]]:
    shape = (
        redis_hash_from_row
        if entity_cfg.get("value_type", "json") == "hash"
        else redis_payload_from_row
    )
    pairs: List[Tuple[str, RedisValue]] = []
    for row in iter_rows(part_df):
        try:
            pairs.append(shape(row, entity_cfg))
        except ValueError:
            continue
    return pairs


def _write_batched(client, pairs: List[Tuple[str, RedisValue]], advance, batch: int = 1000) -> int:
    """SET a JSON value; replace a hash whole (DEL, then HSET of its fields, if any)."""
    count = 0
    for i in range(0, len(pairs), batch):
        chunk = pairs[i : i + batch]
        pipe = client.pipeline(transaction=False)
        for k, v in chunk:
            if isinstance(v, dict):
                pipe.delete(k)
                if v:
                    pipe.hset(k, mapping=v)
            else:
                pipe.set(k, v)
        pipe.execute()
        count += len(chunk)
        advance(len(chunk))
    return count
