"""Neo4j helpers shared by ``Neo4jSink``: driver, node/edge shaping and UNWIND writes."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from neo4j import GraphDatabase

from polyglotimportcsv.entity_utils import (
    flat_leaf_columns,
    is_empty_reference,
    resolve_csv_column,
    target_field_name,
)
from polyglotimportcsv.row_shaping import cell_scalar
from polyglotimportcsv.row_view import iter_rows


def _sanitize_label(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", label)


def _default_neo4j_driver(conn: Dict[str, Any], timeout: Optional[float] = None):
    """``timeout`` (seconds) bounds opening each connection."""
    uri = conn.get("uri", "bolt://127.0.0.1:7687")
    user = conn.get("user", "neo4j")
    password = conn.get("password", "password")
    options: Dict[str, Any] = {} if timeout is None else {"connection_timeout": timeout}
    driver = GraphDatabase.driver(uri, auth=(user, password), **options)
    try:
        driver.verify_connectivity()
    except BaseException:
        driver.close()
        raise
    return driver


#: ``(property name, CSV column)`` of every leaf column of an entity, resolved once
#: against the columns of a batch.
_Plan = List[Tuple[str, str]]


def _node_plan(ecfg: Dict[str, Any], csv_columns) -> _Plan:
    return [
        (target_field_name(field_key, spec), resolve_csv_column(field_key, spec, csv_columns))
        for field_key, _, spec in flat_leaf_columns(ecfg)
    ]


def _props(row, plan: _Plan) -> Dict[str, Any]:
    return {name: cell_scalar(row.get(src)) for name, src in plan}


def props_from_row(row: pd.Series, ecfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build one node's property dict from a CSV row (flat columns only)."""
    return _props(row, _node_plan(ecfg, row.index))


def _key_map(names: Sequence[str], var: str) -> str:
    """Cypher map matching every key property: ``{rua: row.k.rua, n: row.k.n}``."""
    return "{" + ", ".join(f"{k}: {var}.{k}" for k in names) + "}"


def node_props(batch: pd.DataFrame, ecfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The property dict of every row of ``batch``; the entity's columns are resolved
    once for the batch, not once per row."""
    plan = _node_plan(ecfg, batch.columns)
    return [_props(row, plan) for row in iter_rows(batch)]


def _merge_nodes_batched(
    session, plabel, key_names: Sequence[str], props_list, advance, batch: int = 1000
) -> int:
    q = (f"UNWIND $batch AS row "
         f"MERGE (n:{plabel} {_key_map(key_names, 'row.k')}) SET n = row.props")
    merged = 0
    for i in range(0, len(props_list), batch):
        chunk = props_list[i : i + batch]
        # SET n = row.props replaces every property, so the key stays in the props.
        payload = [{"k": {k: p[k] for k in key_names}, "props": p} for p in chunk]
        session.execute_write(lambda tx, q=q, payload=payload: tx.run(q, batch=payload))
        merged += len(chunk)
        advance(len(chunk))
    return merged


def _rel_rows_for_batch(dff, from_srcs, to_srcs, from_keys, to_keys, rel_cols, mk_names):
    """Shape rows for UNWIND batching: (a, b, rest_props, mk_params).

    ``a`` and ``b`` map each key property of an endpoint to its value, read from the
    columns ``from_srcs`` / ``to_srcs``. A row with any empty endpoint part
    (``is_empty_reference``) makes no edge and is left out. The edge's columns are
    resolved once for the batch.
    """
    columns = list(dff.columns)
    merge = set(mk_names)
    plan = [
        (target_field_name(fk, spec), resolve_csv_column(fk, spec, columns))
        for fk, spec in rel_cols.items()
    ]
    mk_plan = [(name, src) for name, src in plan if name in merge]
    rest_plan = [(name, src) for name, src in plan if name not in merge]
    a_plan = list(zip(from_keys, from_srcs))
    b_plan = list(zip(to_keys, to_srcs))
    rows: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = []
    for row in iter_rows(dff):
        a = _props(row, a_plan)
        b = _props(row, b_plan)
        if any(is_empty_reference(v) for v in (*a.values(), *b.values())):
            continue
        rows.append((a, b, _props(row, rest_plan), _props(row, mk_plan)))
    return rows


def _merge_rels_batched(
    session, from_label, from_keys, to_label, to_keys, rel_type, mk_names, rows, advance,
    batch: int = 1000,
) -> int:
    mk_clause = ", ".join(f"{k}: row.mk.{k}" for k in mk_names)
    mk_block = f" {{{mk_clause}}}" if mk_clause else ""
    q = (
        f"UNWIND $batch AS row "
        f"MATCH (a:{from_label} {_key_map(from_keys, 'row.a')}), "
        f"(b:{to_label} {_key_map(to_keys, 'row.b')}) "
        f"MERGE (a)-[r:{rel_type}{mk_block}]->(b) SET r = row.props"
    )
    count = 0
    for i in range(0, len(rows), batch):
        chunk = rows[i : i + batch]
        payload = [
            {"a": a, "b": b, "props": {**mk_params, **rest_props}, "mk": mk_params}
            for a, b, rest_props, mk_params in chunk
        ]
        session.execute_write(lambda tx, q=q, payload=payload: tx.run(q, batch=payload))
        count += len(chunk)
        advance(len(chunk))
    return count
