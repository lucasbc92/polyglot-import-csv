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
    _merge_nodes_batched,
    _merge_rels_batched,
    _rel_rows_for_batch,
    _sanitize_label,
    props_from_row,
)
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.undo_journal import BeforeImage, Structure


def neo4j_constraint_name(label: str, key: str) -> str:
    """Name of the uniqueness constraint the tool creates on ``label.key``."""
    return f"pic_{label}_{key}_unique"


def _mk_block(merge_keys) -> str:
    mk_clause = ", ".join(f"{k}: row.mk.{k}" for k in merge_keys)
    return f" {{{mk_clause}}}" if mk_clause else ""


def _edge_pattern(from_label, from_key, to_label, to_key, rel_type, merge_keys) -> str:
    return (f"(a:{from_label} {{{from_key}: row.a_id}})-[r:{rel_type}{_mk_block(merge_keys)}]->"
            f"(b:{to_label} {{{to_key}: row.b_id}})")


def _key_leaves(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    return [(fk, sp) for fk, _, sp in flat_leaf_columns(cfg) if sp.get("is_key")]


def _single_key(cfg: Dict[str, Any], partition_name: str):
    key_cols = _key_leaves(cfg)
    if len(key_cols) != 1:
        raise ImportExecutionError(
            f"Neo4j entity '{partition_name}' must have exactly one is_key column."
        )
    return target_field_name(*key_cols[0])


def node_key_column(cfg: Dict[str, Any], columns: Sequence[str]) -> str:
    """The column of a chunk with ``columns`` that holds the node's key."""
    return resolve_csv_column(*_key_leaves(cfg)[0], columns)


class RelationshipColumns(NamedTuple):
    """Where a chunk of a relationship's ``from`` entity holds what an edge needs."""

    from_src: str           # column of the ``from`` node's key
    to_src: str             # column of the ``to`` node's key
    from_key: str           # key property of the ``from`` nodes
    to_key: str             # key property of the ``to`` nodes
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
    from_leaf, to_leaf = _key_leaves(from_binding.cfg)[0], _key_leaves(to_binding.cfg)[0]
    merge = [(fk, spec) for fk, spec in (rspec.get("columns") or {}).items() if spec.get("is_key")]
    return RelationshipColumns(
        from_src=resolve_csv_column(*from_leaf, columns),
        to_src=resolve_csv_column(*to_leaf, columns),
        from_key=target_field_name(*from_leaf),
        to_key=target_field_name(*to_leaf),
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
        key_name = _single_key(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        self._session.run(
            f"CREATE CONSTRAINT {neo4j_constraint_name(label, key_name)} IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE n.{key_name} IS UNIQUE"
        )

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        key_name = _single_key(binding.cfg, partition_name)
        # A row without a key makes no node; a repeated key is sent as is, the last row wins.
        props_list = [
            props for props in (props_from_row(row, binding.cfg) for row in iter_rows(batch))
            if props.get(key_name) is not None
        ]
        if not props_list:
            return 0
        label = _sanitize_label(partition_name)
        # One UNWIND for the whole batch: one round trip per batch.
        return _merge_nodes_batched(
            self._session, label, key_name, props_list, lambda n: None, batch=len(props_list)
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
            self._session, from_label, cols.from_key, to_label, cols.to_key,
            rel_type, cols.merge_keys, rows, advance=lambda n: None,
        )

    # -- undo journal ---------------------------------------------------------

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        """The uniqueness constraint ``ensure_partition`` is about to create, if absent.

        A missing constraint does not prove the label is empty, so ``implies_empty`` stays False.
        """
        key_name = _single_key(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        q = (
            "SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties "
            "WHERE type IN ['UNIQUENESS', 'NODE_PROPERTY_UNIQUENESS'] "
            "AND labelsOrTypes = [$label] AND properties = [$key] RETURN name"
        )
        rows = self._session.execute_read(
            lambda tx: list(tx.run(q, label=label, key=key_name))
        )
        if rows:
            return []
        return [Structure("constraint", neo4j_constraint_name(label, key_name))]

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        """Old properties of the nodes ``write_batch`` would MERGE, matched by key.

        Absence is decided by the database (OPTIONAL MATCH, results mapped by index), never by
        comparing driver values with batch values in Python. Duplicate matches (nodes
        without a uniqueness constraint) are captured once.
        """
        key_name = _single_key(binding.cfg, partition_name)
        label = _sanitize_label(partition_name)
        keys = list(dict.fromkeys(
            props[key_name] for props in (props_from_row(r, binding.cfg) for r in iter_rows(batch))
            if props.get(key_name) is not None
        ))
        absent: List[tuple] = []
        present: List[Dict[str, Any]] = []
        if keys:
            q = (
                f"UNWIND range(0, size($keys) - 1) AS i WITH i, $keys[i] AS k "
                f"OPTIONAL MATCH (n:{label} {{{key_name}: k}}) RETURN i, properties(n) AS props"
            )
            found = self._session.execute_read(
                lambda tx: [(r["i"], r["props"]) for r in tx.run(q, keys=keys)]
            )
            old = {}
            for i, props in found:
                if props is not None and i not in old:
                    old[i] = dict(props)
            for i, key in enumerate(keys):
                if i in old:
                    present.append(old[i])
                else:
                    absent.append((key,))
        return BeforeImage("rows", partition_name, (key_name,), absent, present)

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
        identities: Dict[tuple, Dict[str, Any]] = {}
        for a_id, b_id, _rest, mk in rows:
            identities.setdefault((a_id, b_id, *(mk[k] for k in cols.merge_keys)), mk)
        idents = list(identities)
        absent: List[tuple] = []
        present: List[Dict[str, Any]] = []
        if idents:
            payload = [{"a_id": t[0], "b_id": t[1], "mk": identities[t]} for t in idents]
            q = (
                f"UNWIND range(0, size($rows) - 1) AS i WITH i, $rows[i] AS row "
                f"OPTIONAL MATCH {_edge_pattern(from_label, cols.from_key, to_label, cols.to_key, rel_type, cols.merge_keys)} "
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
                    present.append({"a_id": ident[0], "b_id": ident[1],
                                    "mk": payload[i]["mk"], "props": old[i]})
                else:
                    absent.append(ident)
        extra = {
            "from_label": from_label, "from_key": cols.from_key,
            "to_label": to_label, "to_key": cols.to_key, "merge_keys": list(cols.merge_keys),
        }
        return BeforeImage("edges", rel_type, ("a_id", "b_id", *cols.merge_keys), absent, present, extra)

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
        key_name = image.key_fields[0]
        if image.absent:
            q = f"UNWIND $keys AS k MATCH (n:{label} {{{key_name}: k}}) DETACH DELETE n"
            keys = [k[0] for k in image.absent]
            self._session.execute_write(lambda tx: tx.run(q, keys=keys))
        if image.present:
            q = f"UNWIND $batch AS row MERGE (n:{label} {{{key_name}: row.k}}) SET n = row.props"
            payload = [{"k": p[key_name], "props": p} for p in image.present]
            self._session.execute_write(lambda tx: tx.run(q, batch=payload))

    def _undo_edges(self, image: BeforeImage) -> None:
        ex = image.extra
        mks = list(ex["merge_keys"])
        pattern = _edge_pattern(ex["from_label"], ex["from_key"], ex["to_label"], ex["to_key"],
                                image.target, mks)
        if image.absent:
            q = f"UNWIND $rows AS row MATCH {pattern} DELETE r"
            rows = [{"a_id": t[0], "b_id": t[1], "mk": dict(zip(mks, t[2:]))} for t in image.absent]
            self._session.execute_write(lambda tx: tx.run(q, rows=rows))
        if image.present:
            q = (
                f"UNWIND $rows AS row "
                f"MATCH (a:{ex['from_label']} {{{ex['from_key']}: row.a_id}}), "
                f"(b:{ex['to_label']} {{{ex['to_key']}: row.b_id}}) "
                f"MERGE (a)-[r:{image.target}{_mk_block(mks)}]->(b) SET r = row.props"
            )
            self._session.execute_write(lambda tx: tx.run(q, rows=image.present))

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
            batch, cols.from_src, cols.to_src, rspec.get("columns") or {}, cols.merge_keys
        )
        return (from_label, to_label, rel_type), cols, rows

    def close(self) -> None:
        self._driver.close()
