"""Equivalence oracle: iter_rows must be indistinguishable from iterrows.

Every sink shapes rows through one of four helpers. Swapping the
frame-wide iteration underneath them is only safe if each helper produces
byte-identical output -- same values AND same Python types, since a np.int64
leaking where an int used to be would reach the DB drivers (and json.dumps).
This runs all four over the committed data/benchmark/ reference for every entity
of every DBMS, in both multi and combined mode.
"""

import json
from pathlib import Path

import pandas as pd
import pytest

from polyglotimportcsv.casting import cast_frame
from polyglotimportcsv.import_plan import plan_import
from polyglotimportcsv.importers.cassandra_importer import _batch_values
from polyglotimportcsv.importers.neo4j_importer import _node_plan, _props, node_props
from polyglotimportcsv.mapping_resolver import BoundEntity
from polyglotimportcsv.row_shaping import (
    _document, _document_plan, _json_value, _redis_plan, mongo_documents, redis_payloads,
)
from polyglotimportcsv.row_view import iter_rows
from polyglotimportcsv.sources import SOURCE_COLUMN
from polyglotimportcsv.stream_binding import entity_source_names

_REF = Path("data/benchmark")
_CFG_DIR = Path("data/ecommerce")


def _typed(obj):
    """Value plus exact type, recursively -- so 1 and np.int64(1) do not compare equal."""
    if isinstance(obj, dict):
        return {k: _typed(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj).__name__, [_typed(v) for v in obj]
    return type(obj).__name__, obj


def _read(profile):
    """The rows of one source (a plain file, or one origin of a combined file), as strings."""
    raw = pd.read_csv(profile.path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    if profile.declared != profile.name:  # an origin value: the first column says which
        origin = raw.columns[0]
        raw = raw[raw[origin] == profile.name].drop(columns=[origin])
    return raw.assign(**{SOURCE_COLUMN: profile.name})


def _bound(mode):
    cfg = json.loads((_CFG_DIR / (
        "import_config_combined.json" if mode == "combined" else "import_config.json"
    )).read_text(encoding="utf-8"))
    if mode == "combined":
        ov = {"ecommerce": str(_REF / "ecommerce_join.csv")}
    else:
        ov = {s: str(_REF / f"ecommerce_{s}.csv")
              for s in ("stock", "purchase", "select_product", "add_to_cart")}
    dbms_names = [b for b in ("postgres", "mongodb", "cassandra", "redis", "neo4j") if b in cfg]
    plan = plan_import(cfg, ".", dbms_names=dbms_names, overrides=ov)
    out = {}
    for dbms in dbms_names:
        out[dbms] = {}
        for ename, binding in plan.bindings[dbms].items():
            names = entity_source_names(ename, cfg[dbms]["entities"][ename])
            columns = list(binding.kinds)  # the data columns of the union, then _source
            frame = pd.concat(
                [_read(plan.profiles[n]).reindex(columns=columns, fill_value="") for n in names],
                ignore_index=True,
            )
            out[dbms][ename] = BoundEntity(
                name=ename, cfg=binding.cfg, df=cast_frame(frame, binding.kinds),
                kinds=binding.kinds,
            )
    return out


def _row_values(row, ordered_src, cql_by_src):
    """The parameters CassandraSink sent per row before they were built per column."""
    values = []
    for src in ordered_src:
        val = row.get(src)
        if pd.isna(val):
            values.append(None)
        elif cql_by_src[src] == "text":
            values.append(str(val))
        else:
            values.append(val)
    return values


def _row_by_row(df, fn):
    """``fn`` of every row, read the old way: one ``pd.Series`` per row (``iterrows``)."""
    return [fn(row) for _, row in df.iterrows()]


@pytest.mark.parametrize("mode", ["multi", "combined"])
def test_neo4j_props_identical(mode):
    for be in _bound(mode)["neo4j"].values():
        old = _row_by_row(be.df, lambda r: _props(r, _node_plan(be.cfg, r.index)))
        assert old and _typed(old) == _typed(node_props(be.df, be.cfg))


@pytest.mark.parametrize("mode", ["multi", "combined"])
def test_mongo_documents_identical(mode):
    for be in _bound(mode)["mongodb"].values():
        columns = be.cfg.get("columns") or {}
        old = _row_by_row(be.df, lambda r: _document(r, _document_plan(columns, r.index)))
        assert old and _typed(old) == _typed(mongo_documents(be.df, be.cfg))


@pytest.mark.parametrize("mode", ["multi", "combined"])
def test_redis_payloads_identical(mode):
    def payload(row, cfg):
        try:
            return _json_value(row, _redis_plan(cfg, row.index))
        except ValueError:  # a row with an empty key part is skipped
            return None

    for be in _bound(mode)["redis"].values():
        old = [p for p in _row_by_row(be.df, lambda r: payload(r, be.cfg)) if p is not None]
        assert old and _typed(old) == _typed(redis_payloads(be.df, be.cfg))


@pytest.mark.parametrize("mode", ["multi", "combined"])
def test_cassandra_row_values_identical(mode):
    for be in _bound(mode)["cassandra"].values():
        ordered_src = list(be.df.columns)
        # Alternate text/non-text so both branches of _row_values are exercised.
        cql_by_src = {s: ("text" if i % 2 else "int")
                      for i, s in enumerate(ordered_src)}
        old = [_row_values(row, ordered_src, cql_by_src) for _, row in be.df.iterrows()]
        new = _batch_values(be.df, ordered_src, cql_by_src)
        assert old and _typed(old) == _typed(new)


def test_row_view_surface_matches_series():
    """row[col], row.get, `in row.index` and list(row.index) behave as before."""
    import pandas as pd

    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    for (_, series), view in zip(df.iterrows(), iter_rows(df)):
        assert list(view.index) == list(series.index)
        assert "a" in view.index and "missing" not in view.index
        assert view["b"] == series["b"]
        assert view.get("a") == series.get("a")
        assert view.get("missing") is None


def test_iter_rows_never_builds_the_whole_frame_as_one_matrix(monkeypatch):
    """Equal values do not show it: ``iterrows`` and ``DataFrame.values`` interleave
    every column into one object matrix, the allocation that aborted a benchmark."""
    import pandas as pd

    df = pd.DataFrame({"a": ["1", "2"], "b": [1.5, 2.5], "c": ["y", "x"]})

    def forbidden(*args, **kwargs):
        raise AssertionError("the frame was materialized")

    monkeypatch.setattr(pd.DataFrame, "iterrows", forbidden)
    monkeypatch.setattr(pd.DataFrame, "values", property(forbidden))
    monkeypatch.setattr(pd.DataFrame, "to_numpy", forbidden)

    rows = [(row["a"], row["b"], row.get("c"), row.get("missing")) for row in iter_rows(df)]
    assert rows == [("1", 1.5, "y", None), ("2", 2.5, "x", None)]
