"""Build per-entity pandas frames from a source DataFrame and entity config."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
from polyglotimportcsv.row_view import iter_rows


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


#: A document's fields, resolved once per batch: ``(target name, CSV column)`` for a
#: leaf, ``(field name, sub-plan)`` for a nested document. An array is not in it.
_DocumentPlan = List[Tuple[str, Any]]


def _document_plan(columns: Dict[str, Any], csv_columns: Sequence[str]) -> _DocumentPlan:
    plan: _DocumentPlan = []
    for field_key, node in (columns or {}).items():
        if is_column_spec(node):
            plan.append(
                (target_field_name(field_key, node), resolve_csv_column(field_key, node, csv_columns))
            )
        elif is_column_branch(node):
            plan.append((field_key, _document_plan(node, csv_columns)))
    return plan


def _document(row: Any, plan: _DocumentPlan) -> Dict[str, Any]:
    return {
        name: _document(row, src) if isinstance(src, list) else cell_scalar(row.get(src))
        for name, src in plan
    }


def _build_document_from_columns(row: pd.Series, columns: Dict[str, Any]) -> Dict[str, Any]:
    return _document(row, _document_plan(columns, row.index))


def mongo_document_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build one BSON-ready dict from a CSV row (recursive columns; an array is skipped)."""
    return _build_document_from_columns(row, entity_cfg.get("columns") or {})


def mongo_documents(df: pd.DataFrame, entity_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One BSON-ready dict per row of ``df`` (an array is skipped). The entity's columns
    are resolved once for the batch, not once per row."""
    plan = _document_plan(entity_cfg.get("columns") or {}, df.columns)
    return [_document(row, plan) for row in iter_rows(df)]


def mongo_item_from_row(row: pd.Series, template: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The array item of a row, built from the item template like a document.

    ``None`` when every leaf of the template is empty (null or ``""``): such a row
    adds no item, the shape of a LEFT JOIN export of a parent with no children.
    """
    if all(is_empty_reference(_row_cell(row, fk, spec)) for _, fk, spec in iter_column_tree(template)):
        return None
    return _build_document_from_columns(row, template)


#: A Redis entity resolved once per batch: its key parts and its value fields, each
#: ``(target name, CSV column)``, and its ``key_template``.
_RedisPlan = Tuple[_DocumentPlan, _DocumentPlan, Optional[str]]


def _redis_plan(entity_cfg: Dict[str, Any], csv_columns: Sequence[str]) -> _RedisPlan:
    keys: _DocumentPlan = []
    values: _DocumentPlan = []
    for field_key, _, spec in flat_leaf_columns(entity_cfg):
        pair = (target_field_name(field_key, spec), resolve_csv_column(field_key, spec, csv_columns))
        (keys if spec.get("is_key") else values).append(pair)
    if not keys:
        raise ValueError("Redis entity requires at least one is_key column for the key name")
    return keys, values, entity_cfg.get("key_template")


def _json_value(row: Any, plan: _RedisPlan) -> tuple[str, str]:
    return _redis_key(row, plan), json.dumps(_document(row, plan[1]), default=str)


def _hash_value(row: Any, plan: _RedisPlan) -> tuple[str, Dict[str, str]]:
    fields: Dict[str, str] = {}
    for name, src in plan[1]:
        value = cell_scalar(row.get(src))
        if value is not None:
            fields[name] = _hash_text(value)
    return _redis_key(row, plan), fields


def redis_payload_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> tuple[str, str]:
    """Return (redis_key, redis_value_json) for a row.

    The key comes from ``_redis_key``; the value holds every other column.
    """
    return _json_value(row, _redis_plan(entity_cfg, row.index))


def redis_hash_from_row(row: pd.Series, entity_cfg: Dict[str, Any]) -> tuple[str, Dict[str, str]]:
    """Return (redis_key, fields) for a row of a ``value_type: hash`` entity.

    One field per non-key column, holding ``_hash_text`` of the cell; a null cell
    leaves its field out (a hash cannot hold a null).
    """
    return _hash_value(row, _redis_plan(entity_cfg, row.index))


def redis_payloads(df: pd.DataFrame, entity_cfg: Dict[str, Any]) -> List[tuple[str, Any]]:
    """``(redis_key, value)`` of every row of ``df`` whose key has no empty part: a JSON
    string, or the fields of a hash with ``value_type: hash``. The entity's columns are
    resolved once for the batch, not once per row."""
    plan = _redis_plan(entity_cfg, df.columns)
    shape = _hash_value if entity_cfg.get("value_type", "json") == "hash" else _json_value
    pairs = []
    for row in iter_rows(df):
        try:
            pairs.append(shape(row, plan))
        except ValueError:
            continue
    return pairs


def _hash_text(value: Any) -> str:
    """The text the JSON value would show, without the JSON quotes."""
    if isinstance(value, str):
        return value
    text = json.dumps(value, default=str)
    return json.loads(text) if text.startswith('"') else text


def _redis_key(row: Any, plan: _RedisPlan) -> str:
    """The Redis key of a row.

    Built from every ``is_key`` column, in mapping order: through ``key_template``
    (each ``{name}`` replaced by the part whose target name is ``name``), else the
    bare value of a single part, else the parts joined by ``:``. An empty part
    raises ``ValueError``.
    """
    keys, _, template = plan
    parts: Dict[str, Any] = {}
    for name, src in keys:
        value = row[src]
        if value is None or (not isinstance(value, str) and pd.isna(value)) or value == "":
            raise ValueError("Redis key column value is null")
        parts[name] = value
    if template:
        return re.sub(r"\{([^{}]+)\}", lambda m: str(parts[m.group(1)]), template)
    return ":".join(str(v) for v in parts.values())
