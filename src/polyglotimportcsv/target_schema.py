"""Compare existing PostgreSQL and Cassandra tables with what the import writes.

Pure: the sinks read the catalog into ``TableShape`` and the functions here list
the differences. Two types agree when they are in the same family (integers,
numbers with decimals, text, date and time, booleans); any other type agrees
only with the same name. Modifiers (length, precision) are ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from polyglotimportcsv.business_exception import BusinessException, ImportExecutionError


@dataclass(frozen=True)
class ColumnShape:
    type: str
    not_null: bool = False
    has_default: bool = False


@dataclass
class TableShape:
    columns: Dict[str, ColumnShape]
    primary_key: List[str] = field(default_factory=list)
    partition_key: List[str] = field(default_factory=list)
    clustering: List[str] = field(default_factory=list)


@dataclass
class TableDifferences:
    dbms: str
    table: str
    details: List[str]


_FAMILIES = {
    "integer": ("smallint int2 integer int int4 bigint int8 tinyint varint "
                "serial serial2 serial4 serial8 smallserial bigserial").split(),
    "decimal": ["numeric", "decimal", "real", "float", "float4", "float8", "double",
                "double precision"],
    "text": ["text", "varchar", "character varying", "char", "character", "bpchar", "ascii"],
    "datetime": ["timestamp", "timestamp without time zone", "timestamp with time zone",
                 "timestamptz", "date"],
    "boolean": ["boolean", "bool"],
}
_FAMILY_OF = {name: family for family, names in _FAMILIES.items() for name in names}

_MODIFIER = re.compile(r"\([^)]*\)")


def _normalize(type_name: str) -> str:
    """No quotes, no ``(...)`` modifiers, single spaces; lower case unless ``frozen<...>``."""
    name = " ".join(_MODIFIER.sub("", type_name.replace('"', "")).split())
    return name if name.startswith("frozen<") else name.lower()


def type_family(type_name: str) -> Optional[str]:
    return _FAMILY_OF.get(_normalize(type_name))


def types_agree(existing: str, written: str) -> bool:
    family = type_family(existing)
    if family is not None:
        return family == type_family(written)
    return _normalize(existing) == _normalize(written)


def _listed(names: List[str]) -> str:
    return "(" + ", ".join(names) + ")"


def _shown(written: str) -> str:
    """The written type as messages show it: unquoted, lower case unless ``frozen<...>``."""
    name = written.replace('"', "")
    return name if name.startswith("frozen<") else name.lower()


def _column_differences(written: Dict[str, str], shape: TableShape) -> List[str]:
    missing = [f"column {c} missing" for c in written if c not in shape.columns]
    types = [
        f"column {c} is {shape.columns[c].type}, the import writes {_shown(t)}"
        for c, t in written.items()
        if c in shape.columns and not types_agree(shape.columns[c].type, t)
    ]
    return missing + types


def postgres_differences(
    written: Dict[str, str], key: List[str], shape: Optional[TableShape]
) -> List[str]:
    if shape is None:
        return []
    details: List[str] = []
    if key:
        if not shape.primary_key:
            details.append(f"has no primary key, the import uses {_listed(key)}")
        elif set(shape.primary_key) != set(key):
            details.append(
                f"primary key is {_listed(shape.primary_key)}, the import uses {_listed(key)}")
    details += _column_differences(written, shape)
    details += [
        f"column {c} is NOT NULL without a default and the import does not fill it"
        for c, col in shape.columns.items()
        if c not in written and col.not_null and not col.has_default
    ]
    return details


def cassandra_differences(
    written: Dict[str, str],
    partition: List[str],
    clustering: List[str],
    shape: Optional[TableShape],
) -> List[str]:
    if shape is None:
        return []
    details: List[str] = []
    if shape.partition_key != list(partition):
        details.append(f"partition key is {_listed(shape.partition_key)}, "
                       f"the import uses {_listed(list(partition))}")
    if shape.clustering != list(clustering):
        details.append(f"clustering columns are {_listed(shape.clustering)}, "
                       f"the import uses {_listed(list(clustering))}")
    return details + _column_differences(written, shape)


#: The DBMS whose tables have a schema to check, in the order they are checked.
CHECKED_DBMS = ("postgres", "cassandra")


def check_target_schema(
    partitions: Dict[str, Dict[str, Any]],
    config: Dict[str, Any],
    factories: Dict[str, Callable[[Dict[str, Any]], Any]],
) -> List[TableDifferences]:
    """Ask one sink per checked DBMS how each partition's table differs; read-only.

    ``partitions`` maps dbms -> partition name -> binding (``ValidationReport.partitions``).
    A DBMS without a factory or a sink without ``schema_differences`` is not checked.
    """
    found: List[TableDifferences] = []
    for dbms in CHECKED_DBMS:
        if not partitions.get(dbms) or dbms not in factories:
            continue
        try:
            found += _differences_of(dbms, partitions[dbms], factories[dbms](config[dbms]))
        except BusinessException:
            raise
        except Exception as exc:
            # A driver error (wrong password, missing database...) is a clean stop, as on
            # the write path: the check is the run's first real connection.
            raise ImportExecutionError(
                f"Target schema check on {dbms} failed ({type(exc).__name__}: {exc}); "
                f"nothing was written."
            ) from exc
    return found


def _differences_of(dbms: str, partitions: Dict[str, Any], sink: Any) -> List[TableDifferences]:
    try:
        compare = getattr(sink, "schema_differences", None)
        if compare is None:
            return []
        diffs = (compare(name, binding) for name, binding in partitions.items())
        return [d for d in diffs if d is not None]
    finally:
        sink.close()


def format_differences(diffs: List[TableDifferences]) -> List[str]:
    """One line per table: ``<dbms> <table>: <detail>; <detail>``."""
    return [f"{d.dbms} {d.table}: {'; '.join(d.details)}" for d in diffs]
