"""MongoSink: DbmsSink adapter for MongoDB.

Shapes each row into a document with ``mongo_document_from_row``. An entity with an
array of subdocuments is built in MongoDB row by row: the first row of a key in the
import replaces the document, the next ones ``$push`` their item (``_array_ops``).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

import pandas as pd
from pymongo import ASCENDING, MongoClient, ReplaceOne, UpdateOne
from pymongo.errors import DuplicateKeyError, OperationFailure

from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.entity_utils import entity_array, flat_leaf_columns, target_field_name
from polyglotimportcsv.row_shaping import mongo_document_from_row, mongo_item_from_row
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.stream_binding import EntityBinding
from polyglotimportcsv.undo_journal import BeforeImage, Structure


def _connect(conn: Dict[str, Any], timeout: Optional[float] = None):
    """``timeout`` (seconds) bounds server selection and connecting (default: 5 s selection)."""
    uri = conn.get("uri", "mongodb://127.0.0.1:27017")
    options: Dict[str, Any] = {"serverSelectionTimeoutMS": 5000}
    if timeout is not None:
        ms = int(timeout * 1000)
        options = {"serverSelectionTimeoutMS": ms, "connectTimeoutMS": ms}
    client = None
    try:
        client = MongoClient(uri, **options)
        client.admin.command("ping")
    except Exception as e:
        if client is not None:
            client.close()
        raise ImportExecutionError(f"MongoDB connection failed: {e}") from e
    return client


def _key_filter(fields, keys) -> Dict[str, Any]:
    """One filter for many keys: ``$in`` for a single field, ``$or`` for a composite key."""
    if len(fields) == 1:
        return {fields[0]: {"$in": [k[0] for k in keys]}}
    return {"$or": [dict(zip(fields, k)) for k in keys]}


def mongo_key_fields(cfg: Dict[str, Any]) -> List[str]:
    """Target names of the entity's ``is_key`` leaves (all top-level), in config order."""
    return [
        target_field_name(fk, spec)
        for fk, _, spec in flat_leaf_columns(cfg)
        if spec.get("is_key")
    ]


class MongoSink:
    """Streams cast batches into MongoDB collections, one collection per partition."""

    def __init__(self, dbms_cfg: Dict[str, Any], *, client_factory=None):
        conn = dbms_cfg.get("connection") or {}
        database = conn.get("database", "test")
        factory = client_factory or _connect
        self._client = factory(conn)
        self.db = self._client[database]
        # Per collection, the keys this import has already written (array entities):
        # the first row of a key replaces its document, the next ones push their item.
        self._seen: Dict[str, Set[tuple]] = {}

    def create_schema(self) -> None:
        """No-op: MongoDB is schemaless, databases/collections need no DDL."""

    def ensure_partition(self, partition_name: str, binding: EntityBinding) -> None:
        """Unique index on the key: it makes the replace-by-key upserts exact and fast."""
        keys = mongo_key_fields(binding.cfg)
        try:
            self.db[partition_name].create_index(
                [(k, ASCENDING) for k in keys], unique=True, name="pic_key"
            )
        except (DuplicateKeyError, OperationFailure) as e:
            if isinstance(e, OperationFailure) and e.code in (85, 86):
                # IndexOptionsConflict / IndexKeySpecsConflict: a pic_key index on other keys
                raise ImportExecutionError(
                    f"MongoDB collection '{partition_name}' already has an index named "
                    f"'pic_key' with other keys or options than the unique key "
                    f"({', '.join(keys)}) this import needs, probably left by another "
                    f"configuration; drop it (db.{partition_name}.dropIndex('pic_key')), "
                    "then import again."
                ) from e
            if isinstance(e, OperationFailure) and not isinstance(e, DuplicateKeyError) \
                    and e.code != 11000:
                raise
            raise ImportExecutionError(
                f"MongoDB collection '{partition_name}' already holds documents with a "
                f"repeated key ({', '.join(keys)}), probably written by an earlier version "
                "of the tool, which did not replace documents; remove the duplicates or "
                "drop the collection, then import again."
            ) from e

    def write_batch(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> int:
        if entity_array(binding.cfg) is not None:
            ops = self._array_ops(partition_name, binding.cfg, batch)
            if ops:
                self.db[partition_name].bulk_write(ops, ordered=True)
            return len(ops)
        docs = [mongo_document_from_row(row, binding.cfg) for row in iter_rows(batch)]
        if not docs:
            return 0
        keys = mongo_key_fields(binding.cfg)
        # One ordered bulk write: a repeated key replaces the document, the last row wins.
        self.db[partition_name].bulk_write(
            [ReplaceOne({k: doc[k] for k in keys}, doc, upsert=True) for doc in docs],
            ordered=True,
        )
        return len(docs)

    def _array_ops(self, partition_name: str, cfg: Dict[str, Any], batch: pd.DataFrame) -> list:
        """One op per row: ReplaceOne on a key's first row in this import, else UpdateOne
        that sets the parent fields (the last row wins) and pushes the row's item."""
        field, template = entity_array(cfg)
        keys = mongo_key_fields(cfg)
        seen = self._seen.setdefault(partition_name, set())
        ops: list = []
        for row in iter_rows(batch):
            parent = mongo_document_from_row(row, cfg)
            item = mongo_item_from_row(row, template)
            key = tuple(parent[k] for k in keys)
            flt = dict(zip(keys, key))
            if key not in seen:
                seen.add(key)
                ops.append(ReplaceOne(flt, {**parent, field: [] if item is None else [item]},
                                      upsert=True))
            elif item is None:
                ops.append(UpdateOne(flt, {"$set": parent}))
            else:
                ops.append(UpdateOne(flt, {"$set": parent, "$push": {field: item}}))
        return ops

    def missing_partition(self, partition_name: str, binding: EntityBinding) -> List[Structure]:
        """What ``ensure_partition`` is about to create: the collection and/or its key index."""
        if partition_name not in self.db.list_collection_names():
            return [
                Structure("collection", partition_name, implies_empty=True),
                Structure("index", "pic_key", parent=partition_name),
            ]
        if "pic_key" not in self.db[partition_name].index_information():
            return [Structure("index", "pic_key", parent=partition_name)]
        return []

    def snapshot(self, partition_name: str, binding: EntityBinding, batch: pd.DataFrame) -> BeforeImage:
        fields = mongo_key_fields(binding.cfg)
        keys: List[tuple] = []
        seen = set()
        for row in iter_rows(batch):
            doc = mongo_document_from_row(row, binding.cfg)
            key = tuple(doc[k] for k in fields)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        present: List[Dict[str, Any]] = []
        if keys:
            present = [dict(d) for d in self.db[partition_name].find(_key_filter(fields, keys))]
        # A stored key whose Python type differs from the batch's lands in both lists, which
        # is safe: undo_image deletes ``absent`` first and rewrites ``present`` after.
        found = {tuple(d.get(k) for k in fields) for d in present}
        absent = [k for k in keys if k not in found]
        return BeforeImage("rows", partition_name, tuple(fields), absent, present)

    def undo_image(self, image: BeforeImage) -> int:
        coll = self.db[image.target]
        fields = list(image.key_fields)
        # Delete first, rewrite after: a key listed in both ends up restored.
        if image.absent:
            coll.delete_many(_key_filter(fields, image.absent))
        if image.present:
            coll.bulk_write(
                [ReplaceOne({k: d[k] for k in fields}, d, upsert=True) for d in image.present],
                ordered=True,
            )
        return len(image.absent) + len(image.present)

    def drop_structure(self, structure: Structure) -> None:
        if structure.kind == "index":
            try:
                self.db[structure.parent].drop_index(structure.name)
            except OperationFailure as e:
                if e.code not in (26, 27):  # NamespaceNotFound, IndexNotFound
                    raise
        elif structure.kind == "collection":
            self.db.drop_collection(structure.name)

    def close(self) -> None:
        self._client.close()
