"""
Column roles, chosen by fixed rules (no model involved).

- **ID-like** columns (Row ID, Order ID, customerID, Postal Code, ...) are
  never used as measures, groups or chart axes.
- **Flag** columns (0/1, Yes/No, True/False) are counted, not averaged.
- **Measure** columns: the other numeric columns.
- The **value column** is the measure whose name's head noun (its last word,
  e.g. "charges" in "MonthlyCharges") or full name matches a synonym, in this
  priority order: revenue, sales, amount, total, then charges, charge, cost,
  price, fee, spend, payment, income. Ties go to the earlier column.
- **Group** columns: text columns (not ID-like) with 2-20 distinct values,
  preferring business names such as region, category, product, contract.

Matching is case-insensitive and on whole words.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Iterable, Optional

import pandas as pd

VALUE_SYNONYMS = ("revenue", "sales", "amount", "total",
                  "charges", "charge", "cost", "price", "fee", "spend", "payment", "income")
GROUP_PREFERENCE = ("region", "category", "product", "segment", "contract", "type", "channel",
                    "department", "status", "country", "state", "city", "item", "sub-category")
ROLE_SYNONYMS = {
    "region": ("region", "area", "zone", "territory", "location"),
    "product": ("product", "item", "sku", "goods"),
    "units": ("units", "quantity", "qty"),
    "date": ("date", "order_date", "timestamp", "created_at", "datetime"),
}
ID_WORDS = {"id", "code", "key", "postal", "zip", "uuid", "guid"}
FLAG_TEXT_SETS = ({"yes", "no"}, {"y", "n"}, {"true", "false"})
POSITIVE = {"yes", "y", "true", "1", "1.0"}
MIN_GROUPS, MAX_GROUPS = 2, 20
TEXT_DTYPES = {"object", "str", "string"}


# Aggregation by column meaning (A7): amounts that add up are summed
# ("total"); per-item levels (prices, charges, rates, scores, ages) are
# averaged ("average"). A name with "total" is always summed (TotalCharges).
SUM_WORDS = {"sales", "revenue", "amount", "total", "quantity", "qty", "units", "unit",
             "profit", "spend", "payment", "payments", "income", "volume", "orders"}
MEAN_WORDS = {"price", "prices", "charges", "charge", "fee", "fees", "cost", "costs", "rate",
              "rates", "score", "scores", "age", "rating", "ratings", "tenure", "discount",
              "salary", "temperature", "percent", "percentage", "pct", "ratio"}
# Money-like names: shown with 2 decimals (A5).
MONEY_WORDS = {"revenue", "sales", "amount", "charges", "charge", "cost", "costs", "price",
               "prices", "fee", "fees", "spend", "payment", "payments", "income", "profit",
               "salary"}


def aggregation(col: Optional[str]) -> str:
    """'sum' or 'mean' for a measure column, from its name. Unknown names are
    averaged: an average is always meaningful, a total often is not."""
    w = words(col or "")
    if not w:
        return "sum"
    if "total" in w:
        return "sum"
    for group in (w[-1:], w):  # head noun first, then any word
        if set(group) & MEAN_WORDS:
            return "mean"
        if set(group) & SUM_WORDS:
            return "sum"
    return "mean"


def agg_word(col: Optional[str]) -> str:
    """'total' or 'average' (the wording that goes with aggregation())."""
    return "total" if aggregation(col) == "sum" else "average"


def is_money(col: Optional[str]) -> bool:
    return bool(set(words(col or "")) & MONEY_WORDS)


def words(name: str) -> list[str]:
    """'MonthlyCharges' -> ['monthly', 'charges']; 'Row ID' -> ['row', 'id']."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", str(name))
    return [w for w in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if w]


def _is_text(s: pd.Series) -> bool:
    return str(s.dtype) in TEXT_DTYPES


def is_flag(s: pd.Series) -> bool:
    """0/1, Yes/No, Y/N or True/False values only (at least one of each not required)."""
    vals = s.dropna()
    if vals.empty:
        return False
    if pd.api.types.is_bool_dtype(s):
        return True
    if pd.api.types.is_numeric_dtype(s):
        return set(pd.unique(vals)) <= {0, 1}
    if _is_text(s):
        found = {str(v).strip().casefold() for v in pd.unique(vals)}
        return any(found <= allowed for allowed in FLAG_TEXT_SETS)
    return False


def is_id_like(df: pd.DataFrame, col: str) -> bool:
    """ID/code columns: the name has an ID word, or values are nearly unique
    text, or nearly unique consecutive integers (a row number)."""
    if ID_WORDS & set(words(col)):
        return True
    s = df[col].dropna()
    n = len(s)
    if n < 20:
        return False
    unique = s.nunique()
    if _is_text(df[col]):
        return unique >= 0.95 * n
    if pd.api.types.is_integer_dtype(df[col]):
        span = int(s.max()) - int(s.min()) + 1
        return unique >= 0.95 * n and span <= 1.05 * n
    return False


def id_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if is_id_like(df, c)]


def flag_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if not is_id_like(df, c) and is_flag(df[c])]


def measure_columns(df: pd.DataFrame) -> list[str]:
    """Numeric columns that are neither ID-like nor flags."""
    return [c for c in df.columns
            if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])
            and not is_id_like(df, c) and not is_flag(df[c])]


def _matches(col: str, synonym: str) -> bool:
    w = words(col)
    return bool(w) and (" ".join(w) == synonym or w[-1] == synonym)


def value_column(df: pd.DataFrame) -> Optional[str]:
    measures = measure_columns(df)
    for syn in VALUE_SYNONYMS:
        for col in measures:
            if _matches(col, syn):
                return col
    return None


def group_columns(df: pd.DataFrame) -> list[str]:
    """Text columns with 2-20 distinct values, best business names first."""
    cands = [c for c in df.columns
             if _is_text(df[c]) and not is_id_like(df, c) and not is_flag(df[c])
             and MIN_GROUPS <= df[c].nunique(dropna=True) <= MAX_GROUPS]

    def rank(c: str) -> tuple[int, int]:
        w = words(c)
        pref = next((i for i, p in enumerate(GROUP_PREFERENCE)
                     if " ".join(w) == p or (w and w[-1] == p)), len(GROUP_PREFERENCE))
        return pref, list(df.columns).index(c)

    return sorted(cands, key=rank)


def role_from_names(names: Iterable[str], role: str) -> Optional[str]:
    """A column for a role ('region', 'product', 'units', 'date') by synonym."""
    names = list(names)
    for syn in ROLE_SYNONYMS.get(role, (role,)):
        for col in names:
            if _matches(col, syn):
                return col
    return None


def role_column(df: pd.DataFrame, role: str) -> Optional[str]:
    return role_from_names(df.columns, role)


def mentioned_columns(question: str, columns: Iterable[str]) -> list[str]:
    """Columns named in the question (whole words, case-insensitive), in the
    order they appear in the question."""
    q = " " + " ".join(words(question)) + " "
    hits = []
    for col in columns:
        w = " ".join(words(col))
        if w and f" {w} " in q:
            hits.append((q.index(f" {w} "), col))
    return [c for _, c in sorted(hits)]


def column_roles(df: pd.DataFrame) -> dict:
    """All column roles of a table as plain JSON-able lists/strings."""
    measures = measure_columns(df)
    return {
        "columns": [str(c) for c in df.columns],
        "rows": int(len(df)),
        "value_column": value_column(df),
        "measures": [str(c) for c in measures],
        "groups": [str(c) for c in group_columns(df)],
        "ids": [str(c) for c in id_columns(df)],
        "flags": [str(c) for c in flag_columns(df)],
        "dates": [str(c) for c in df.columns if pd.api.types.is_datetime64_any_dtype(df[c])],
        "region": role_column(df, "region"),
        "product": role_column(df, "product"),
        "units": role_column(df, "units"),
    }


@lru_cache(maxsize=32)
def _file_roles_cached(path: str, mtime: float, size: int) -> dict:
    from agents.data_loader import load_dataframe

    return column_roles(load_dataframe(path)[0])


def file_roles(path: Optional[str]) -> dict:
    """column_roles() for a file, cached per (path, mtime, size). {} if unreadable."""
    import os

    try:
        st = os.stat(path)  # type: ignore[arg-type]
        return dict(_file_roles_cached(path, st.st_mtime, st.st_size))
    except Exception:
        return {}


@lru_cache(maxsize=32)
def _group_values_cached(path: str, mtime: float, size: int, limit: int) -> tuple:
    from agents.data_loader import load_dataframe

    df = load_dataframe(path)[0]
    out: list[str] = []
    for col in group_columns(df):
        vals = [str(v).strip() for v in pd.unique(df[col].dropna())[:limit]]
        out += [v for v in vals if len(v) >= 3 and not v.replace(".", "").isdigit()]
    return tuple(dict.fromkeys(out))


def file_group_values(path: Optional[str], limit: int = 50) -> list[str]:
    """Distinct values of the file's group columns (first `limit` per column,
    3+ characters, not plain numbers), e.g. regions and products. Used by the
    output scope check (L5). [] if unreadable."""
    import os

    try:
        st = os.stat(path)  # type: ignore[arg-type]
        return list(_group_values_cached(path, st.st_mtime, st.st_size, limit))
    except Exception:
        return []


def positive_label(s: pd.Series) -> str:
    """The value counted as 'yes' in a flag column, as it appears in the data."""
    for v in pd.unique(s.dropna()):
        if str(v).strip().casefold() in POSITIVE:
            return str(v).strip()
    return "1"


def flag_positive(s: pd.Series) -> pd.Series:
    """1.0 for 'yes'-like values, 0.0 for the others, NaN for missing."""
    return s.map(lambda v: float("nan") if pd.isna(v)
                 else float(str(v).strip().casefold() in POSITIVE)).astype("float")
