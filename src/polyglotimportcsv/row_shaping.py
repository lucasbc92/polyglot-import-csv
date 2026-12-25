"""Build per-entity pandas frames from a source DataFrame and entity config."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional

import pandas as pd

from polyglotimportcsv.entity_utils import (
    flat_leaf_columns,
    is_empty_reference,
    iter_column_tree,
    is_column_branch,
    is_column_spec,
    resolve_csv_column,
    target_field_name,
)


def _row_cell(row: pd.Series, field_key: str, spec: Dict[str, Any]) -> Any:
    src = resolve_csv_column(field_key, spec, row.index)
    val = row[src] if src in row.index else None
    return cell_scalar(val)


def flatten_entity_dataframe(df: pd.DataFrame, entity_cfg: Dict[str, Any]) -> pd.DataFrame:
    """Select entity columns, rename to schema targets, drop duplicate primary keys.

    Built per leaf column (not select+rename) so one CSV column mapped to two
    schema_column targets (the duplicate csv_column feature) doesn't collide.
    """
    csv_columns = list(df.columns)
    data: Dict[str, pd.Series] = {}
    key_outs: list[str] = []
    for field_key, _, spec in flat_leaf_columns(entity_cfg):
        src = resolve_csv_column(field_key, spec, csv_columns)
        out = target_field_name(field_key, spec)
        data[out] = df[src].copy()
        if spec.get("is_key"):
            key_outs.append(out)
    if not data:
        raise ValueError("Entity has no columns")
    sub = pd.DataFrame(data, index=df.index)
    if key_outs:
        for kc in key_outs:
            sub[kc] = sub[kc].replace("", pd.NA)
        sub = sub.dropna(subset=key_outs, how="any")
        sub = sub.drop_duplicates(subset=key_outs, keep="last")
    return sub


def cell_scalar(val: Any) -> Any:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if hasattr(val, "item"):
        try:
            return val.item()
        except Exception:
            return val
    return val


def _build_document_from_columns(row: pd.Series, columns: Dict[str, Any]) -> Dict[str, Any]:
    doc: Dict[str, Any] = {}
    for field_key, node in (columns or {}).items():
        if is_column_spec(node):
            doc[target_field_name(field_key, node)] = _row_cell(row, field_key, node)
        elif is_column_branch(node):
            doc[field_key] = _build_document_from_columns(row, node)
    return doc


def mongo_document_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build one BSON-ready dict from a CSV row (recursive columns; an array is skipped)."""
    return _build_document_from_columns(row, entity_cfg.get("columns") or {})


def mongo_item_from_row(row: pd.Series, template: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The array item of a row, built from the item template like a document.

    ``None`` when every leaf of the template is empty (null or ``""``): such a row
    adds no item, the shape of a LEFT JOIN export of a parent with no children.
    """
    if all(is_empty_reference(_row_cell(row, fk, spec)) for _, fk, spec in iter_column_tree(template)):
        return None
    return _build_document_from_columns(row, template)


def redis_payload_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> tuple[str, str]:
    """Return (redis_key, redis_value_json) for a row.

    The key comes from ``_redis_key``; the value holds every other column.
    """
    key = _redis_key(row, entity_cfg)
    payload: Dict[str, Any] = {}
    for field_key, _, spec in flat_leaf_columns(entity_cfg):
        if spec.get("is_key"):
            continue
        name = target_field_name(field_key, spec)
        payload[name] = _row_cell(row, field_key, spec)
    return key, json.dumps(payload, default=str)


def redis_hash_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> tuple[str, Dict[str, str]]:
    """Return (redis_key, fields) for a row of a ``value_type: hash`` entity.

    One field per non-key column, holding ``_hash_text`` of the cell; a null cell
    leaves its field out (a hash cannot hold a null).
    """
    key = _redis_key(row, entity_cfg)
    fields: Dict[str, str] = {}
    for field_key, _, spec in flat_leaf_columns(entity_cfg):
        if spec.get("is_key"):
            continue
        value = _row_cell(row, field_key, spec)
        if value is not None:
            fields[target_field_name(field_key, spec)] = _hash_text(value)
    return key, fields


def _hash_text(value: Any) -> str:
    """The text the JSON value would show, without the JSON quotes."""
    if isinstance(value, str):
        return value
    text = json.dumps(value, default=str)
    return json.loads(text) if text.startswith('"') else text


def _redis_key(row: pd.Series, entity_cfg: Dict[str, Any]) -> str:
    """The Redis key of a row.

    Built from every ``is_key`` column, in mapping order: through ``key_template``
    (each ``{name}`` replaced by the part whose target name is ``name``), else the
    bare value of a single part, else the parts joined by ``:``. An empty part
    raises ``ValueError``.
    """
    parts: Dict[str, Any] = {}
    for field_key, _, spec in flat_leaf_columns(entity_cfg):
        if not spec.get("is_key"):
            continue
        value = row[resolve_csv_column(field_key, spec, row.index)]
        if value is None or (not isinstance(value, str) and pd.isna(value)) or value == "":
            raise ValueError("Redis key column value is null")
        parts[target_field_name(field_key, spec)] = value
    if not parts:
        raise ValueError("Redis entity requires at least one is_key column for the key name")
    template = entity_cfg.get("key_template")
    if template:
        return re.sub(r"\{([^{}]+)\}", lambda m: str(parts[m.group(1)]), template)
    return ":".join(str(v) for v in parts.values())
