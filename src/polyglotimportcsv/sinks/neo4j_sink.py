"""Neo4jSink: DbmsSink adapter for Neo4j.

Writes both nodes (pass 1) and relationships (pass 2, if declared). Relationships
are written by a second pass driven by ``stream_runner`` calling ``write_relationships``.
Relationships need every node set to exist before edge insertion, which requires
two streaming passes over the entity/relationship sources.

Shapes node properties with ``props_from_row`` and writes them with the batched
helper ``_merge_nodes_batched`` (UNWIND). A repeated key replaces the node's
properties (``SET n = row.props``); the UNWIND runs in order, so the last row wins.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Sequence, Tuple

import pandas as pd

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.entity_utils import flat_leaf_columns, resolve_csv_column, target_field_name
from polyglotimportcsv.importers.neo4j_importer import (
    _default_neo4j_driver,
    _key_map,
    _merge_nodes_batched,
    _merge_rels_batched,
    _rel_rows_for_batch,
    _sanitize_label,
    props_from_row,
)
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.undo_journal import BeforeImage, Structure


def neo4j_constraint_name(label: str, keys: Sequence[str]) -> str:
    """Name of the uniqueness constraint the tool creates on the ``keys`` of ``label``."""
    return f"pic_{label}_{'_'.join(keys)}_unique"


def _mk_block(merge_keys) -> str:
    mk_clause = ", ".join(f"{k}: row.mk.{k}" for k in merge_keys)
    return f" {{{mk_clause}}}" if mk_clause else ""


def _edge_pattern(from_label, from_keys, to_label, to_keys, rel_type, merge_keys) -> str:
    return (f"(a:{from_label} {_key_map(from_keys, 'row.a')})-[r:{rel_type}{_mk_block(merge_keys)}]->"
            f"(b:{to_label} {_key_map(to_keys, 'row.b')})")


def _key_leaves(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    return [(fk, sp) for fk, _, sp in flat_leaf_columns(cfg) if sp.get("is_key")]


def key_names(cfg: Dict[str, Any], partition_name: str) -> List[str]:
    """Target names of the entity's ``is_key`` columns, in mapping order."""
    names = [target_field_name(*leaf) for leaf in _key_leaves(cfg)]
    if not names:
        raise ImportExecutionError(
            f"Neo4j entity '{partition_name}' must have at least one is_key column."
        )
    return names


def _key_tuples(props_rows, keys: Sequence[str]) -> List[tuple]:
    """Distinct key tuples of ``props_rows`` in order, leaving out a row missing any part."""
    return list(dict.fromkeys(
        tuple(props[k] for k in keys) for props in props_rows
        if all(props.get(k) is not None for k in keys)
    ))


def node_key_columns(cfg: Dict[str, Any], columns: Sequence[str]) -> List[str]:
    """The columns of a chunk with ``columns`` that hold the node's key parts, in order."""
    return [resolve_csv_column(*leaf, columns) for leaf in _key_leaves(cfg)]


def _edge_image_parts(image: BeforeImage):
    """``(extra, absent, present)`` of an edge image in the current format.

    An image journaled before composite keys (``extra`` with scalar ``from_key`` /
    ``to_key``, rows with scalar ``a_id`` / ``b_id``) is converted, so it can still be
    undone.
    """
    ex = image.extra
    if "from_key" not in ex:
        return ex, image.absent, image.present
    fk, tk = ex["from_key"], ex["to_key"]
    new_ex = {"from_label": ex["from_label"], "from_keys": [fk],
              "to_label": ex["to_label"], "to_keys": [tk], "merge_keys": list(ex["merge_keys"])}
    absent = [((t[0],), (t[1],), *t[2:]) for t in image.absent]
    present = [{"a": {fk: p["a_id"]}, "b": {tk: p["b_id"]}, "mk": p["mk"], "props": p["props"]}
               for p in image.present]
    return new_ex, absent, present


class RelationshipColumns(NamedTuple):
    """Where a chunk of a relationship's ``from`` entity holds what an edge needs."""

    from_srcs: List[str]    # columns of the ``from`` node's key parts
    to_srcs: List[str]      # columns of the ``to`` node's key parts
    from_keys: List[str]    # key properties of the ``from`` nodes
    to_keys: List[str]      # key properties of the ``to`` nodes
    merge_keys: List[str]   # properties the edge is merged on (its is_key columns)
    merge_src: List[str]    # and their columns


def relationship_columns(
    rspec: Dict[str, Any],
    from_binding: EntityBinding,
    to_binding: EntityBinding,
    columns: Sequence[str],
) -> RelationshipColumns:
    """Resolve an edge's columns in a chunk of its ``from`` entity, which carries both
    endpoint keys (the ``to`` key under the ``to`` entity's column name) and the edge's
    own columns. ``validate_headers`` makes sure all of them are there."""
    from_leaves, to_leaves = _key_leaves(from_binding.cfg), _key_leaves(to_binding.cfg)
    merge = [(fk, spec) for fk, spec in (rspec.get("columns") or {}).items() if spec.get("is_key")]
    return RelationshipColumns(
        from_srcs=[resolve_csv_column(*leaf, columns) for leaf in from_leaves],
        to_srcs=[resolve_csv_column(*leaf, columns) for leaf in to_leaves],
        from_keys=[target_field_name(*leaf) for leaf in from_leaves],
        to_keys=[target_field_name(*leaf) for leaf in to_leaves],
        merge_keys=[target_field_name(fk, spec) for fk, spec in merge],
        merge_src=[resolve_csv_column(fk, spec, columns) for fk, spec in merge],
    )

class Neo4jSink:
    """Streams cast batches into Neo4j nodes and relationships, one label/type per partition."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, driver_factory=_default_neo4j_driver):
        conn = dbms_cfg.get("connection") or {}
        database = conn.get("database") or None
        try:
            driver = driver_factory(conn)
        except ImportExecutionError:
            raise
        except Exception as e:
            raise ImportExecutionError(f"Neo4j connection failed: {e}") from e
        self._driver = driver
        self._session = driver.session(database=database)

    def create_schema(self) -> None:
        """No-op: per-label uniqueness constraints are created lazily in ensure_partition."""

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        keys = key_names(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        props = f"n.{keys[0]}" if len(keys) == 1 else "(" + ", ".join(f"n.{k}" for k in keys) + ")"
        self._session.run(
            f"CREATE CONSTRAINT {neo4j_constraint_name(label, keys)} IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE {props} IS UNIQUE"
        )

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        keys = key_names(binding.cfg, partition_name)
        # A row missing any key part makes no node; a repeated key is sent as is, the last
        # row wins.
        props_list = [
            props for props in (props_from_row(row, binding.cfg) for row in iter_rows(batch))
            if all(props.get(k) is not None for k in keys)
        ]
        if not props_list:
            return 0
        label = _sanitize_label(partition_name)
        # One UNWIND for the whole batch: one round trip per batch.
        return _merge_nodes_batched(
            self._session, label, keys, props_list, lambda n: None, batch=len(props_list)
        )

    def write_relationships(
        self,
        rname: str,
        rspec: Dict[str, Any],
        from_binding: EntityBinding,
        to_binding: EntityBinding,
        batch: pd.DataFrame,
    ) -> int:
        """MERGE one chunk of edges; endpoints must already exist (pass 2).

        ``batch`` is the ``from`` entity's cast chunk, which carries both
        foreign keys plus edge props. Rows with a missing endpoint key are
        dropped (by ``_rel_rows_for_batch``) and, if a node is nonetheless
        absent, Cypher ``MATCH`` silently creates no edge.
        """
        (from_label, to_label, rel_type), cols, rows = self._edge_rows(
            rname, rspec, from_binding, to_binding, batch
        )
        if not rows:
            return 0
        return _merge_rels_batched(
            self._session, from_label, cols.from_keys, to_label, cols.to_keys,
            rel_type, cols.merge_keys, rows, advance=lambda n: None,
        )

    # -- undo journal ---------------------------------------------------------

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        """The uniqueness constraint ``ensure_partition`` is about to create, if absent.

        A missing constraint does not prove the label is empty, so ``implies_empty`` stays False.
        """
        keys = key_names(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        q = (
            "SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties "
            "WHERE type IN ['UNIQUENESS', 'NODE_PROPERTY_UNIQUENESS'] "
            "AND labelsOrTypes = [$label] AND properties = $keys RETURN name"
        )
        rows = self._session.execute_read(
            lambda tx: list(tx.run(q, label=label, keys=list(keys)))
        )
        if rows:
            return []
        return [Structure("constraint", neo4j_constraint_name(label, keys))]

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        """Old properties of the nodes ``write_batch`` would MERGE, matched by key.

        Absence is decided by the database (OPTIONAL MATCH, results mapped by index), never by
        comparing driver values with batch values in Python. Duplicate matches (nodes
        without a uniqueness constraint) are captured once.
        """
        names = key_names(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        keys = _key_tuples((props_from_row(r, binding.cfg) for r in iter_rows(batch)), names)
        absent: List[tuple] = []
        present: List[Dict[str, Any]] = []
        if keys:
            q = (
                f"UNWIND range(0, size($keys) - 1) AS i WITH i, $keys[i] AS k "
                f"OPTIONAL MATCH (n:{label} {_key_map(names, 'k')}) RETURN i, properties(n) AS props"
            )
            params = [dict(zip(names, key)) for key in keys]
            found = self._session.execute_read(
                lambda tx: [(r["i"], r["props"]) for r in tx.run(q, keys=params)]
            )
            old = {}
            for i, props in found:
                if props is not None and i not in old:
                    old[i] = dict(props)
            for i, key in enumerate(keys):
                if i in old:
                    present.append(old[i])
                else:
                    absent.append(key)
        return BeforeImage("rows", partition_name, tuple(names), absent, present)

    def snapshot_relationships(
        self,
        rname: str,
        rspec: Dict[str, Any],
        from_binding: EntityBinding,
        to_binding: EntityBinding,
        batch: pd.DataFrame,
    ) -> BeforeImage:
        """Old properties of the edges ``write_relationships`` would MERGE.

        An edge is identified by its endpoints, type and merge keys; absence is decided by
        the database (OPTIONAL MATCH, results mapped by index). Duplicate matches (parallel
        edges without merge keys) are captured once.
        """
        names, cols, rows = self._edge_rows(rname, rspec, from_binding, to_binding, batch)
        from_label, to_label, rel_type = names
        identities: Dict[tuple, Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = {}
        for a, b, _rest, mk in rows:
            ident = (tuple(a.values()), tuple(b.values()), *(mk[k] for k in cols.merge_keys))
            identities.setdefault(ident, (a, b, mk))
        idents = list(identities)
        absent: List[tuple] = []
        present: List[Dict[str, Any]] = []
        if idents:
            payload = [{"a": identities[t][0], "b": identities[t][1], "mk": identities[t][2]}
                       for t in idents]
            q = (
                f"UNWIND range(0, size($rows) - 1) AS i WITH i, $rows[i] AS row "
                f"OPTIONAL MATCH {_edge_pattern(from_label, cols.from_keys, to_label, cols.to_keys, rel_type, cols.merge_keys)} "
                f"RETURN i, properties(r) AS props"
            )
            found = self._session.execute_read(
                lambda tx: [(r["i"], r["props"]) for r in tx.run(q, rows=payload)]
            )
            old = {}
            for i, props in found:
                if props is not None and i not in old:
                    old[i] = dict(props)
            for i, ident in enumerate(idents):
                if i in old:
                    present.append({**payload[i], "props": old[i]})
                else:
                    absent.append(ident)
        extra = {
            "from_label": from_label, "from_keys": list(cols.from_keys),
            "to_label": to_label, "to_keys": list(cols.to_keys),
            "merge_keys": list(cols.merge_keys),
        }
        return BeforeImage("edges", rel_type, ("a", "b", *cols.merge_keys), absent, present, extra)

    def undo_image(self, image: BeforeImage) -> int:
        """Delete what did not exist, then put back the old records (deletes first)."""
        if not image.rows:
            return 0
        if image.kind == "edges":
            self._undo_edges(image)
        else:
            self._undo_nodes(image)
        return image.rows

    def _undo_nodes(self, image: BeforeImage) -> None:
        label = _sanitize_label(image.target)
        names = list(image.key_fields)
        if image.absent:
            q = f"UNWIND $keys AS k MATCH (n:{label} {_key_map(names, 'k')}) DETACH DELETE n"
            keys = [dict(zip(names, k)) for k in image.absent]
            self._session.execute_write(lambda tx: tx.run(q, keys=keys))
        if image.present:
            q = (f"UNWIND $batch AS row MERGE (n:{label} {_key_map(names, 'row.k')}) "
                 f"SET n = row.props")
            payload = [{"k": {k: p[k] for k in names}, "props": p} for p in image.present]
            self._session.execute_write(lambda tx: tx.run(q, batch=payload))

    def _undo_edges(self, image: BeforeImage) -> None:
        ex, absent, present = _edge_image_parts(image)
        mks = list(ex["merge_keys"])
        fks, tks = ex["from_keys"], ex["to_keys"]
        pattern = _edge_pattern(ex["from_label"], fks, ex["to_label"], tks, image.target, mks)
        if absent:
            q = f"UNWIND $rows AS row MATCH {pattern} DELETE r"
            rows = [{"a": dict(zip(fks, t[0])), "b": dict(zip(tks, t[1])),
                     "mk": dict(zip(mks, t[2:]))} for t in absent]
            self._session.execute_write(lambda tx: tx.run(q, rows=rows))
        if present:
            q = (
                f"UNWIND $rows AS row "
                f"MATCH (a:{ex['from_label']} {_key_map(fks, 'row.a')}), "
                f"(b:{ex['to_label']} {_key_map(tks, 'row.b')}) "
                f"MERGE (a)-[r:{image.target}{_mk_block(mks)}]->(b) SET r = row.props"
            )
            self._session.execute_write(lambda tx: tx.run(q, rows=present))

    def drop_structure(self, structure: Structure) -> None:
        """Drop the constraint, if it exists."""
        if structure.kind != "constraint":
            return
        q = f"DROP CONSTRAINT {structure.name} IF EXISTS"
        self._session.execute_write(lambda tx: tx.run(q))

    def _edge_rows(self, rname, rspec, from_binding, to_binding, batch):
        from_label = _sanitize_label(rspec["from"])
        to_label = _sanitize_label(rspec["to"])
        rel_type = _sanitize_label(rspec.get("type") or rname)
        cols = relationship_columns(rspec, from_binding, to_binding, list(batch.columns))
        rows = _rel_rows_for_batch(
            batch, cols.from_srcs, cols.to_srcs, cols.from_keys, cols.to_keys,
            rspec.get("columns") or {}, cols.merge_keys,
        )
        return (from_label, to_label, rel_type), cols, rows

    def close(self) -> None:
        self._driver.close()
