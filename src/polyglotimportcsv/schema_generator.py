"""Generate SQL DDL for PostgreSQL from entity definitions."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from polyglotimportcsv.entity_utils import flat_leaf_columns, target_field_name


def postgres_column_type(spec: Dict[str, Any]) -> str:
    """The type of a column in its table: its ``db_type``, or ``TEXT`` without one."""
    return spec.get("db_type") or "TEXT"


def postgres_column_ddl(col_name: str, db_type: str) -> str:
    safe = col_name.replace('"', "")
    return f'"{safe}" {db_type}'


def build_postgres_create_tables(
    schema: str,
    entities: Dict[str, Dict[str, Any]],
    relationships: Dict[str, Dict[str, Any]],
) -> List[str]:
    """Return ordered CREATE TABLE statements (no FK yet)."""
    stmts: List[str] = []
    stmts.append(f'CREATE SCHEMA IF NOT EXISTS "{schema}";')
    for table, ecfg in entities.items():
        cols: List[str] = []
        pks: List[str] = []
        for field_key, _, spec in flat_leaf_columns(ecfg):
            db_col = target_field_name(field_key, spec)
            safe_col = db_col.replace('"', "")
            cols.append(postgres_column_ddl(safe_col, postgres_column_type(spec)))
            if spec.get("is_key"):
                pks.append(f'"{safe_col}"')
        if pks:
            cols.append(f"PRIMARY KEY ({', '.join(pks)})")
        fq = f'"{schema}"."{table}"'
        stmts.append(f"CREATE TABLE IF NOT EXISTS {fq} (\n  " + ",\n  ".join(cols) + "\n);")
    return stmts


def postgres_foreign_keys(
    schema: str,
    relationships: Dict[str, Dict[str, Any]],
) -> List[Tuple[str, str, str]]:
    """One ``(constraint name, source table, ADD CONSTRAINT command)`` per relationship.

    The single place that names and spells a foreign key, so the commands that add,
    drop and re-create it cannot drift apart.
    """
    fks: List[Tuple[str, str, str]] = []
    for rname, rspec in (relationships or {}).items():
        from_t = rspec["from"]
        to_t = rspec["to"]
        fk = rspec["foreign_key"]
        refk = rspec.get("references_key") or fk
        con_name = f"{from_t}_{to_t}_{rname}_fk".replace("-", "_")
        fks.append((
            con_name,
            from_t,
            f'ALTER TABLE "{schema}"."{from_t}" ADD CONSTRAINT "{con_name}" '
            f'FOREIGN KEY ("{fk}") REFERENCES "{schema}"."{to_t}" ("{refk}");',
        ))
    return fks


def postgres_drop_foreign_key(schema: str, con_name: str, from_t: str) -> str:
    """``ALTER TABLE IF EXISTS ... DROP CONSTRAINT IF EXISTS`` for one foreign key."""
    return (
        f'ALTER TABLE IF EXISTS "{schema}"."{from_t}" '
        f'DROP CONSTRAINT IF EXISTS "{con_name}";'
    )


def build_postgres_drop_foreign_keys(
    schema: str,
    relationships: Dict[str, Dict[str, Any]],
) -> List[str]:
    """ALTER TABLE ... DROP CONSTRAINT for each relationship, run before a load.

    The counterpart to ``build_postgres_foreign_keys``: constraints are added
    only once the load finished, so a load must start from unconstrained tables.
    Both ``IF EXISTS`` clauses matter -- on a first run neither the table nor the
    constraint is there yet.
    """
    return [
        postgres_drop_foreign_key(schema, con_name, from_t)
        for con_name, from_t, _ in postgres_foreign_keys(schema, relationships)
    ]


def build_postgres_foreign_keys(
    schema: str,
    entities: Dict[str, Dict[str, Any]],
    relationships: Dict[str, Dict[str, Any]],
) -> List[str]:
    """ALTER TABLE ... DROP and ADD CONSTRAINT for each relationship, one statement
    per list item (an identifier may hold a ``;``, so a caller must not split them)."""
    stmts: List[str] = []
    for con_name, from_t, add_ddl in postgres_foreign_keys(schema, relationships):
        stmts.append(f'ALTER TABLE "{schema}"."{from_t}" DROP CONSTRAINT IF EXISTS "{con_name}";')
        stmts.append(add_ddl)
    return stmts
