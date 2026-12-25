"""Load and validate the import and DBMS configuration JSON files.

The configuration is split into two files:

* ``dbms_config.json`` — connection settings for each DBMS
  (which DBMSs are available and how to reach them).
* ``import_config.json`` — a ``sources`` block naming the CSV(s) to import,
  plus the entity/relationship/column mapping from those sources to each
  DBMS, with no connection details.

``load_config`` validates each file against its own JSON Schema, ensures the
import configuration only targets DBMSs declared in the DBMS configuration,
and returns a single merged structure: the import configuration with the
connection settings of each DBMS added to its block.
"""

from __future__ import annotations

import copy
import json
import os
import re
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import jsonschema
import yaml

from polyglotimportcsv.business_exception import ConfigError

DBMS_NAMES = ("postgres", "mongodb", "cassandra", "redis", "neo4j")

#: Default name of the DBMS configuration file, looked up next to the import
#: configuration when an explicit path is not provided.
DEFAULT_DBMS_CONFIG_NAME = "dbms_config.json"


def _load_schema(name: str) -> Dict[str, Any]:
    pkg = resources.files("polyglotimportcsv.schemas")
    raw = (pkg / name).read_text(encoding="utf-8")
    return json.loads(raw)


#: Suffixes read as YAML; every other configuration file is read as JSON.
YAML_SUFFIXES = (".yaml", ".yml")


def read_config_file(path: Union[str, Path], label: str) -> Dict[str, Any]:
    """Parse a configuration file, as YAML when its suffix says so, else as JSON.

    Both formats describe the same structure and are checked by the same JSON
    Schema afterwards."""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"{label} file not found: {p}")
    with p.open(encoding="utf-8") as f:
        if p.suffix.lower() in YAML_SUFFIXES:
            try:
                return yaml.safe_load(f)
            except yaml.YAMLError as e:
                raise ConfigError(f"Invalid YAML in {label} ({p}): {e}") from e
        try:
            return json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(f"Invalid JSON in {label} ({p}): {e}") from e


#: Name of the pre-1.1.0 DBMS config file. Never loaded, only used to hint at
#: the rename when ``dbms_config.json`` is missing.
_LEGACY_DBMS_CONFIG_NAME = "sgbd_config.json"


def load_dbms_config(path: Union[str, Path]) -> Dict[str, Any]:
    """Load and validate the DBMS connection configuration."""
    p = Path(path)
    if not p.is_file() and p.with_name(_LEGACY_DBMS_CONFIG_NAME).is_file():
        raise ConfigError(
            f"DBMS config file not found: {p} "
            f"({_LEGACY_DBMS_CONFIG_NAME} was renamed to dbms_config.json in 1.1.0)"
        )
    data = read_config_file(path, "DBMS config")
    data = _expand_dbms_config(data, os.environ)
    validate_dbms_config(data)
    _check_cassandra_credentials(data)
    return data


#: ``$${`` (a literal ``${``), ``${NAME}`` (a variable) or any other ``${`` (malformed).
_ENV_REF = re.compile(r"\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$\{")


def expand_env(data: Any, environ: Mapping[str, str], where: str = "") -> Any:
    """Return a copy of ``data`` with ``${NAME}`` in every string value replaced.

    Keys and non-string values are left alone. ``$${`` writes a literal ``${``.
    An unset variable or a malformed reference raises ``ConfigError`` naming the
    variable and ``where`` (the dotted path), never the value.
    """
    if isinstance(data, dict):
        return {k: expand_env(v, environ, f"{where}.{k}" if where else str(k))
                for k, v in data.items()}
    if isinstance(data, list):
        return [expand_env(v, environ, f"{where}[{i}]") for i, v in enumerate(data)]
    if not isinstance(data, str):
        return data

    def replace(m: "re.Match[str]") -> str:
        if m.group(0) == "$${":
            return "${"
        name = m.group(1)
        if name is None:
            raise ConfigError(
                f"Malformed variable reference in {where}; write ${{NAME}}, "
                f"or $${{ for a literal ${{."
            )
        if name not in environ:
            raise ConfigError(f"Environment variable {name} is not set (used in {where}).")
        return environ[name]

    return _ENV_REF.sub(replace, data)


def _expand_dbms_config(data: Any, environ: Mapping[str, str]) -> Any:
    """``expand_env`` over the DBMS config, except each DBMS's ``start`` hints: they are
    printed when the DBMS is down, so they keep ``${NAME}`` (also the shell-ready form)."""
    if not isinstance(data, dict):
        return expand_env(data, environ)
    out: Dict[str, Any] = {}
    for dbms, entry in data.items():
        if isinstance(entry, dict):
            out[dbms] = {key: value if key == "start" else expand_env(value, environ, f"{dbms}.{key}")
                         for key, value in entry.items()}
        else:
            out[dbms] = expand_env(entry, environ, str(dbms))
    return out


def _check_cassandra_credentials(data: Dict[str, Any]) -> None:
    conn = (data.get("cassandra") or {}).get("connection") or {}
    for have, missing in (("user", "password"), ("password", "user")):
        if have in conn and missing not in conn:
            raise ConfigError(
                f"cassandra.connection.{have} is set but cassandra.connection.{missing} "
                f"is not; give both or neither."
            )


def load_import_config(path: Union[str, Path]) -> Dict[str, Any]:
    """Load and validate the import (mapping) configuration."""
    data = read_config_file(path, "Import config")
    validate_import_config_schema(data)
    return data


_ALTERNATIVES = ("oneOf", "anyOf")


def _branch_rank(errors: List[jsonschema.ValidationError]) -> Tuple[int, int, int, int]:
    """Order the failed branches of a oneOf/anyOf, most likely intended first.

    A branch whose only failure is the value's own type (an object where the
    branch wants an array) was not meant and goes last. Otherwise the branch the
    author meant is the one with the fewest failures; on a tie, the one whose
    failures go deepest into the instance, then the one with fewer failures that
    are themselves just another oneOf/anyOf.
    """
    wrong_type = len(errors) == 1 and errors[0].validator == "type" \
        and not errors[0].relative_path
    deepest = max(len(error.path) for error in errors)
    vague = sum(error.validator in _ALTERNATIVES for error in errors)
    return (int(wrong_type), len(errors), -deepest, vague)


def _most_useful_error(
    errors: Iterable[jsonschema.ValidationError],
) -> Optional[jsonschema.ValidationError]:
    """The error to report, descending oneOf/anyOf into the intended branch.

    ``jsonschema.best_match`` descends a failed oneOf into its deepest error,
    whichever branch it came from. A column is either a leaf spec or a MongoDB
    subdocument, so a leaf with a bad ``is_key`` was reported on a sibling
    (``db_type``) that only the subdocument reading rejects.

    When no branch stands out (e.g. a source that is neither a path nor an
    object), the oneOf error itself is kept: it says that every form failed.
    """
    best = max(errors, key=jsonschema.exceptions.relevance, default=None)
    while best is not None and best.validator in _ALTERNATIVES and best.context:
        branches: Dict[Any, List[jsonschema.ValidationError]] = {}
        for error in best.context:
            branches.setdefault(error.relative_schema_path[0], []).append(error)
        ranked = sorted(branches.values(), key=_branch_rank)
        if len(ranked) > 1 and _branch_rank(ranked[0]) == _branch_rank(ranked[1]):
            return best
        best = max(ranked[0], key=jsonschema.exceptions.relevance)
    return best


def _validate(data: Dict[str, Any], schema_name: str, label: str) -> None:
    schema = _load_schema(schema_name)
    validator = jsonschema.validators.validator_for(schema)(schema)
    error = _most_useful_error(validator.iter_errors(data))
    if error is not None:
        raise ConfigError(f"Invalid {label} JSON at {error.json_path}: {error.message}")


def validate_dbms_config(data: Dict[str, Any]) -> None:
    _validate(data, "dbms_config.schema.json", "DBMS configuration")


def validate_import_config_schema(data: Dict[str, Any]) -> None:
    _validate(data, "import_config.schema.json", "import configuration")


def merge_configs(
    import_cfg: Dict[str, Any], dbms_cfg: Dict[str, Any]
) -> Dict[str, Any]:
    """Combine mapping and connection configs into one structure per DBMS.

    Every DBMS present in the import configuration must also be declared in
    the DBMS configuration, otherwise a :class:`BusinessException` is raised.
    """
    import_dbms = [b for b in DBMS_NAMES if b in import_cfg]
    missing = [b for b in import_dbms if b not in dbms_cfg]
    if missing:
        raise ConfigError(
            "Import config targets DBMS not declared in the DBMS config: "
            f"{', '.join(missing)}. Add them to dbms_config.json or remove them "
            "from import_config.json."
        )

    merged: Dict[str, Any] = {"sources": copy.deepcopy(import_cfg.get("sources") or {})}
    for dbms in import_dbms:
        entry = copy.deepcopy(import_cfg[dbms])
        dbms_entry = dbms_cfg.get(dbms) or {}
        # Connection settings (postgres 'schema', cassandra 'replication') come from the DBMS config.
        for key in ("connection", "schema", "replication"):
            if key in dbms_entry:
                entry[key] = copy.deepcopy(dbms_entry[key])
        merged[dbms] = entry
    return merged


def resolve_dbms_config_path(
    import_path: Union[str, Path], dbms_path: Optional[Union[str, Path]] = None
) -> Path:
    """``dbms_path``, or the DBMS configuration next to the import configuration.

    A YAML import configuration picks up a ``dbms_config`` with its own suffix
    when one exists there; otherwise the default is ``dbms_config.json``."""
    if dbms_path is not None:
        return Path(dbms_path)
    import_path = Path(import_path)
    default = import_path.with_name(DEFAULT_DBMS_CONFIG_NAME)
    if import_path.suffix.lower() in YAML_SUFFIXES:
        same_format = default.with_suffix(import_path.suffix)
        if same_format.is_file():
            return same_format
    return default


def load_config(
    import_path: Union[str, Path],
    dbms_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load both configuration files and return the merged structure.

    When ``dbms_path`` is omitted, a file named ``dbms_config.json`` next to the
    import configuration is used.
    """
    import_path = Path(import_path)
    dbms_path = resolve_dbms_config_path(import_path, dbms_path)

    import_cfg = load_import_config(import_path)
    dbms_cfg = load_dbms_config(dbms_path)
    return merge_configs(import_cfg, dbms_cfg)
