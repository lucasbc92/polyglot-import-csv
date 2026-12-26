"""Kind→type table and native-value casting for typed columns."""

from __future__ import annotations

import logging
import warnings
from decimal import Decimal, InvalidOperation
from typing import Any, Collection, Dict, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

#: Inferred column kind -> DDL type used when auto-mapping (spec §2.5).
KIND_TO_DB_TYPE: Dict[str, str] = {
    "integer": "BIGINT",
    "float": "NUMERIC",
    "datetime": "TIMESTAMPTZ",
    "boolean": "BOOLEAN",
    "string": "TEXT",
    "empty": "TEXT",
}

_BOOL_WORDS = {"true", "false"}

#: Declared ``db_type`` (its base name, upper case) -> the kind its column is cast to.
_DB_TYPE_KIND: Dict[str, str] = {
    **dict.fromkeys(
        ("TEXT", "VARCHAR", "CHARACTER VARYING", "CHAR", "CHARACTER", "BPCHAR", "CITEXT",
         "ASCII"),
        "string",
    ),
    **dict.fromkeys(
        ("SMALLINT", "INT2", "INTEGER", "INT", "INT4", "BIGINT", "INT8", "TINYINT", "VARINT",
         "SERIAL", "SERIAL2", "SERIAL4", "SERIAL8", "SMALLSERIAL", "BIGSERIAL"),
        "integer",
    ),
    **dict.fromkeys(
        ("NUMERIC", "DECIMAL", "REAL", "FLOAT4", "DOUBLE PRECISION", "DOUBLE", "FLOAT8", "FLOAT"),
        "float",
    ),
    **dict.fromkeys(
        ("TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE",
         "DATE"),
        "datetime",
    ),
}


def declared_kind(db_type: Optional[str], inferred: str) -> str:
    """The kind a column is cast to: that of its declared ``db_type``, which wins over
    the kind ``inferred`` from its values.

    A column declared as text is never cast, so "00123" keeps its zeros; one declared
    as a number or a timestamp is cast to it, and what does not convert is reported.
    The inferred kind stands in four cases: no declared type, or one this table does
    not know; a column without values (``empty``); an integer column declared with a
    fractional type, since an integer is exact and fits there; and a boolean type,
    because the DBMS takes more spellings ("yes", "1", "t") than the cast, which would
    read each of them as false.
    """
    if not db_type or inferred == "empty":
        return inferred
    kind = db_type_kind(db_type) or inferred
    if kind == "float" and inferred == "integer":
        return inferred
    return kind


def db_type_base(db_type: str) -> str:
    """The base name of a declared type, upper case: ``"numeric (14, 2)"`` -> ``"NUMERIC"``."""
    return " ".join(str(db_type).upper().split()).partition("(")[0].strip()


def db_type_kind(db_type: Optional[str]) -> Optional[str]:
    """The kind a declared ``db_type`` stands for (``"NUMERIC(14,2)"`` -> ``"float"``),
    or ``None`` for no type, a boolean type, or one this table does not know."""
    if not db_type:
        return None
    return _DB_TYPE_KIND.get(db_type_base(db_type))


def is_boolean_series(non_empty: pd.Series) -> bool:
    """True when every non-empty value is 'true'/'false' (case-insensitive).

    Stops at the first value that is not a boolean word instead of building a set
    over the whole column: this runs on every non-numeric column of every import,
    and all but the genuinely boolean ones are decided by their first value.
    """
    seen = False
    for v in non_empty:
        if str(v).strip().lower() not in _BOOL_WORDS:
            return False
        seen = True
    return seen


def _integral_value(val: Any) -> Optional[int]:
    """The int a text stands for when it is a finite number with no fractional part
    ("12", "3.0", "1e3"), else ``None``.

    Whatever ``csv_reader.ColumnStats`` counts as an integer column, this converts. The
    conversion goes through ``Decimal`` so that a value beyond 2**53 stays exact.
    """
    try:
        number = Decimal(str(val).strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or number != number.to_integral_value():
        return None
    return int(number)


def cast_value(val: Any, kind: str) -> Any:
    """Convert one CSV string to a native Python value; '' and None become None.

    Caveat: the "boolean" branch assumes ``val`` was already validated by
    ``is_boolean_series`` (i.e. every non-empty value in the column is
    'true'/'false', case-insensitive). It does not itself validate the
    input — any value that isn't the literal string 'true' (case-insensitive)
    silently maps to False, so passing unvalidated/dirty data here can
    produce misleading results.
    """
    if val is None or val == "":
        return None
    if kind == "integer":
        number = _integral_value(val)
        return val if number is None else number
    if kind == "float":
        try:
            return float(val)
        except (TypeError, ValueError):
            return val
    if kind == "boolean":
        return str(val).strip().lower() == "true"
    if kind == "datetime":
        ts = pd.to_datetime(val, errors="coerce", utc=True)
        return None if pd.isna(ts) else ts.to_pydatetime()
    return val


def parse_datetimes(series: pd.Series) -> pd.Series:
    """The values of ``series`` as UTC instants; what does not parse is ``NaT``.

    The one parse shared by the cast and the filters, so both read a value the same way.
    ``format="mixed"`` is required: without it pandas infers ONE format from the first
    element and coerces every value in another format to NaT. A column holding
    "2023-11-02 03:30:00Z" and "2024-01-01T00:00:00Z" (space vs T) would lose the
    second format entirely.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return pd.to_datetime(series, errors="coerce", utc=True, format="mixed")


def _cast_column_vectorized(series: pd.Series, kind: str) -> "tuple[pd.Series, int]":
    """Vectorized cast of one column to native values; return (result, fallbacks).

    Empty cells ('' and None) become None in every kind (masked before the
    converter runs, so NaT/NaN/eq('true') never leak through). For integer
    and float, values the converter can't parse are returned unchanged as
    their original text and counted as fallbacks, matching cast_value's
    try/except contract. For datetime, cast_value has no such fallback (an
    unparseable value always becomes None, never text); this mirrors that
    exactly, though it still counts and warns on the fallback since the
    vectorized path can detect it precisely.
    """
    # Real float NaN cells (as opposed to '' / None) are treated as empty
    # here, yielding None. cast_value treats only '' and None as empty; a
    # real NaN falls through to int(nan)/float(nan) and comes back as the
    # NaN value itself (a fallback), which differs from this None. This is
    # unreachable in production: csv_reader.read_csv uses dtype=str,
    # keep_default_na=False, so no real NaN ever appears in a column cast
    # here, and _union_source fills missing columns with '', not NaN.
    empty = series.isna() | (series == "")
    original = series.astype(object)
    fallbacks = 0

    if kind == "boolean":
        parsed = series.astype(str).str.strip().str.lower().eq("true")
        result = parsed.astype(object)
        result[empty] = None
        return result, 0

    if kind == "integer":
        # Plain digits ("12", "-3") are the common case and take a vectorized regex
        # mask; the few integral values written otherwise ("3.0", "1e3") are parsed one
        # by one (``_integral_value``), and what does not parse is the fallback, kept
        # as its original text.
        s = series.where(~empty)
        int_like = s.astype(str).str.strip().str.fullmatch(r"[+-]?\d+").fillna(False)
        good = int_like & ~empty
        other = ~empty & ~good
        other_values = [_integral_value(v) for v in original[other]]
        fallbacks = sum(v is None for v in other_values)

        # pd.to_numeric silently promotes the ENTIRE column to float64 once
        # a single value overflows int64: it neither raises nor returns
        # NaN, and float64 cannot represent every integer above 2**53
        # exactly (e.g. 9007199254740993 == 2**53 + 1 rounds to exactly
        # 2**53, indistinguishable from a legitimately in-range value once
        # it has already gone through the conversion). A magnitude check on
        # the resulting float is therefore not a reliable oracle -- it
        # tests a value that may already have been rounded away.
        #
        # Ask pandas' own RESULT DTYPE instead, recomputed on just the good
        # (int-like, non-empty) values so an empty cell elsewhere in the
        # column -- which forces its own float64 promotion via NaN padding,
        # unrelated to any overflow -- doesn't falsely trigger this path.
        # When pandas can represent every good value as int64 it does so
        # exactly regardless of magnitude (up to int64 range): that is the
        # common case and stays fully vectorized. When it falls back to
        # float64, no value in that subset can be trusted, so every good
        # value is recovered exactly by parsing the original text with
        # int(), which is exact for arbitrary precision. This exact-parse
        # path only runs for columns that actually contain an
        # out-of-int64-range value, which is rare.
        good_text = s[good]
        num_good = pd.to_numeric(good_text, errors="coerce")
        exact = pd.api.types.is_integer_dtype(num_good.dtype)
        good_vals = (
            num_good.astype(object)
            if exact
            else pd.Series(
                [int(str(v).strip()) for v in good_text],
                index=good_text.index,
                dtype=object,
            )
        )

        result = pd.Series([None] * len(series.index), index=series.index, dtype=object)
        result[other] = pd.Series(
            [o if v is None else v for o, v in zip(original[other], other_values)],
            index=original[other].index,
            dtype=object,
        )
        result[good] = good_vals
        return result, fallbacks

    if kind == "float":
        # pd.to_numeric().isna() is a poor success oracle for float() too,
        # but for the opposite reason: it is AMBIGUOUS. float("nan")
        # succeeds and returns a real NaN, which is indistinguishable from
        # a coerce failure (also NaN) once it comes back through
        # pd.to_numeric. Detect the literal nan/inf/infinity spellings
        # (any case, optional sign) with a vectorized regex mask and parse
        # those directly with float() so the ambiguity never arises;
        # everything else keeps the fast pd.to_numeric path.
        s = series.where(~empty)
        num = pd.to_numeric(s, errors="coerce")
        text = s.astype(str).str.strip()
        special = (
            text.str.fullmatch(r"[+-]?(?:nan|inf|infinity)", case=False).fillna(False) & ~empty
        )
        bad = num.isna() & ~empty & ~special
        fallbacks = int(bad.sum())
        # Column-wise, with no Python loop over the rows: the parsed numbers, then the
        # few cells that are something else written over them.
        result = num.astype(object)
        if fallbacks:
            result[bad] = original[bad]
        if special.any():
            result[special] = pd.Series(
                [float(o) for o in original[special]], index=original[special].index, dtype=object
            )
        result[empty] = None
        return result, fallbacks

    if kind == "datetime":
        ts = parse_datetimes(series.where(~empty))
        bad = ts.isna() & ~empty
        fallbacks = int(bad.sum())
        # Unlike integer/float, cast_value's datetime branch has no
        # try/except fallback: an unparseable value always becomes None,
        # never the original text (see cast_value above), and the value here
        # matches it. This path also detects the failure (ts.isna()) and
        # warns, which a per-cell identity check could not: a silently
        # NULLed timestamp is real data loss worth surfacing.
        # np.asarray: to_pydatetime gives an array or a Series with an index of its
        # own, depending on the pandas version; only its values are wanted.
        py = np.asarray(ts.dt.to_pydatetime(), dtype=object)
        result = pd.Series(py, index=series.index, dtype=object)
        result[ts.isna()] = None
        return result, fallbacks

    return original, 0


def cast_frame(
    df: pd.DataFrame,
    kinds: Dict[str, str],
    source: Optional[str] = None,
    columns: Optional[Collection[str]] = None,
) -> pd.DataFrame:
    """Return a copy with typed columns converted to native values.

    Casts per column with pandas; the values and element types equal those of
    ``cast_value`` applied cell by cell. Only integer/float/boolean/datetime
    columns are converted (empty cells become None); string columns keep raw
    values. With ``columns``, only those are converted and every other column keeps
    its raw text: the cast is the largest cost of a row, and an entity that maps 3 of
    39 columns should pay for 3.

    A column with values that did not convert logs one warning, whose record carries
    ``cast_source`` (``source``, the name of what the rows came from) and
    ``cast_column``, so that a caller can tell the warnings of one column of one source
    from those of another whatever the count in their text.
    """
    # Shallow: the columns that are not cast are shared with ``df``, never rewritten.
    out = df.copy(deep=False)
    for col in out.columns:
        if columns is not None and col not in columns:
            continue
        kind = kinds.get(col, "string")
        if kind not in ("integer", "float", "boolean", "datetime"):
            continue
        result, fallbacks = _cast_column_vectorized(out[col], kind)
        out[col] = result
        if fallbacks:
            # Datetime failures become None (cast_value has no text fallback
            # for datetime, see above); integer/float failures stay as text.
            outcome = "became None" if kind == "datetime" else "stayed text"
            logger.warning(
                "column %r: %d value(s) could not be cast to %s and %s",
                col, fallbacks, kind, outcome,
                extra={"cast_source": source, "cast_column": col},
            )
    return out
