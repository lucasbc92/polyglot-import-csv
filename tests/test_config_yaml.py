"""Configuration files may be written in YAML as well as JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from polyglotimportcsv.business_exception import ConfigError
from polyglotimportcsv.entity_utils import iter_leaf_columns
from polyglotimportcsv.config_parser import (
    load_config,
    load_dbms_config,
    load_import_config,
    resolve_dbms_config_path,
)

ECOMMERCE = Path(__file__).resolve().parents[1] / "data" / "ecommerce"


def _as_yaml(src: Path, dest: Path) -> Path:
    data = json.loads(src.read_text(encoding="utf-8"))
    dest.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return dest


@pytest.mark.parametrize("suffix", [".yaml", ".yml"])
def test_yaml_import_config_equals_json(tmp_path, suffix):
    yml = _as_yaml(ECOMMERCE / "import_config.json", tmp_path / f"import_config{suffix}")
    assert load_import_config(yml) == load_import_config(ECOMMERCE / "import_config.json")


def test_yaml_dbms_config_equals_json(tmp_path):
    yml = _as_yaml(ECOMMERCE / "dbms_config.json", tmp_path / "dbms_config.yaml")
    assert load_dbms_config(yml) == load_dbms_config(ECOMMERCE / "dbms_config.json")


def test_shipped_yaml_examples_match_json():
    assert load_config(ECOMMERCE / "import_config.yaml") == load_config(
        ECOMMERCE / "import_config.json"
    )


def test_shipped_examples_declare_keys_for_every_entity():
    for name in ("import_config.json", "import_config_combined.json", "import_config_invalido.json"):
        cfg = json.loads((ECOMMERCE / name).read_text(encoding="utf-8"))
        for dbms in ("postgres", "mongodb"):
            for ename, ecfg in cfg[dbms]["entities"].items():
                assert any(s.get("is_key") for _, _, s in iter_leaf_columns(ecfg)), (name, dbms, ename)


def test_invalid_yaml_is_a_config_error(tmp_path):
    bad = tmp_path / "import_config.yaml"
    bad.write_text("sources:\n  stock: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid YAML in Import config"):
        load_import_config(bad)


def test_yaml_is_checked_by_the_same_schema(tmp_path):
    bad = tmp_path / "import_config.yaml"
    bad.write_text("sources: {}\npostgress: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="import configuration"):
        load_import_config(bad)


def test_yaml_import_config_finds_yaml_dbms_config_next_to_it(tmp_path):
    imp = tmp_path / "import_config.yaml"
    imp.write_text("sources: {}\n", encoding="utf-8")
    (tmp_path / "dbms_config.yaml").write_text("version: 1\n", encoding="utf-8")
    assert resolve_dbms_config_path(imp) == tmp_path / "dbms_config.yaml"


def test_dbms_config_json_stays_the_default(tmp_path):
    imp = tmp_path / "import_config.yaml"
    imp.write_text("sources: {}\n", encoding="utf-8")
    assert resolve_dbms_config_path(imp) == tmp_path / "dbms_config.json"
    assert resolve_dbms_config_path(tmp_path / "import_config.json") == (
        tmp_path / "dbms_config.json"
    )
