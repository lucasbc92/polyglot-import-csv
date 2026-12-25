"""Helpers to traverse entity column definitions (including nested)."""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pandas as pd

COLUMN_SPEC_KEYS = frozenset(
    {"is_key", "db_type", "csv_column", "schema_column"}
)

FLAT_DBMS = frozenset({"postgres", "redis", "neo4j"})


def is_column_spec(node: Any) -> bool:
    """True when *node* is a leaf columnSpec (not a nested branch)."""
    return isinstance(node, dict) and all(k in COLUMN_SPEC_KEYS for k in node)


def is_column_branch(node: Any) -> bool:
    return isinstance(node, dict) and not is_column_spec(node) and len(node) > 0


def is_column_array(node: Any) -> bool:
    """True when *node* is an array of subdocuments: a list holding one item template."""
    return (
        isinstance(node, list) and len(node) == 1 and isinstance(node[0], dict) and len(node[0]) > 0
    )


def target_field_name(field_key: str, spec: Dict[str, Any]) -> str:
    """JSON field key -> target attribute name in the destination store."""
    return spec.get("schema_column") or field_key


def output_column_name(source_col: str, spec: Dict[str, Any]) -> str:
    """Backward-compatible alias for target_field_name (first arg is the field key)."""
    return target_field_name(source_col, spec)


def resolve_csv_column(
    field_key: str, spec: Dict[str, Any], csv_columns: Sequence[str]
) -> str:
    """Resolve csv_column (name or 1-based index) to the actual CSV header."""
    csv = spec.get("csv_column")
    if isinstance(csv, int):
        if csv < 1 or csv > len(csv_columns):
            raise ValueError(
                f"csv_column index {csv} out of range (valid: 1-{len(csv_columns)})."
            )
        return csv_columns[csv - 1]
    if isinstance(csv, str):
        return csv
    return field_key


def iter_column_tree(
    columns: Dict[str, Any], prefix: Tuple[str, ...] = ()
) -> Iterator[Tuple[Tuple[str, ...], str, Dict[str, Any]]]:
    """
    Walk a recursive ``columns`` map.

    Yields (nested_path_tuple, field_key, column_spec) for each leaf. The leaves of an
    array's item template carry the array's key in their path.
    """
    for field_key, node in (columns or {}).items():
        if is_column_spec(node):
            yield prefix, field_key, node
        elif is_column_branch(node):
            yield from iter_column_tree(node, prefix + (field_key,))
        elif is_column_array(node):
            yield from iter_column_tree(node[0], prefix + (field_key,))


def iter_leaf_columns(
    entity_cfg: Dict[str, Any], prefix: Tuple[str, ...] = ()
) -> Iterator[Tuple[Tuple[str, ...], str, Dict[str, Any]]]:
    """
    Yields (nested_path_tuple, field_key, column_spec) for all leaves of the
    recursive ``columns`` map.
    """
    yield from iter_column_tree(entity_cfg.get("columns") or {}, prefix)


def entity_has_nested_branches(entity_cfg: Dict[str, Any]) -> bool:
    """True when ``columns`` contains nested objects or an array (MongoDB subdocuments)."""
    for node in (entity_cfg.get("columns") or {}).values():
        if is_column_branch(node) or is_column_array(node):
            return True
    return False


def entity_array(entity_cfg: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """``(field name, item template)`` of the entity's top-level array, or ``None``."""
    for field_key, node in (entity_cfg.get("columns") or {}).items():
        if is_column_array(node):
            return field_key, node[0]
    return None


def primary_key_source_columns(
    entity_cfg: Dict[str, Any], csv_columns: Sequence[str] | None = None
) -> List[str]:
    keys: List[str] = []
    for _, field_key, spec in iter_leaf_columns(entity_cfg):
        if spec.get("is_key"):
            if csv_columns is not None:
                keys.append(resolve_csv_column(field_key, spec, csv_columns))
            else:
                keys.append(field_key)
    return keys


def is_empty_reference(value: Any) -> bool:
    """Is a foreign key or relationship endpoint value empty? An empty reference means
    there is no relationship: ``None``, a null-like (NaN, NaT, pd.NA) or ``""``."""
    if isinstance(value, str):
        return value == ""
    return value is None or (pd.api.types.is_scalar(value) and bool(pd.isna(value)))


def flat_leaf_columns(
    entity_cfg: Dict[str, Any],
) -> Iterator[Tuple[str, str, Dict[str, Any]]]:
    """
    Yields (field_key, resolved_source_placeholder, spec) for top-level leaves only.
    Used by flat DBMS after validation ensures no nesting.
    """
    for field_key, node in (entity_cfg.get("columns") or {}).items():
        if is_column_spec(node):
            yield field_key, field_key, node
