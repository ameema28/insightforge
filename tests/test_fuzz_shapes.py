"""A8: robustness fuzz test over generated file shapes (offline, no model).

Every shape is generated at test time. For each one the test asks the
quality question, "which <group> has the highest <value>", a chart request
and an executive summary, and checks:

- no exception, no "Error:", no literal "\\n", no dict/list repr;
- a chart never uses an ID-like axis and has at most 16 bars;
- the Verifier passes, or the reply is the explicit "not available" message;
- every figure in the answer's ranked lines ("X has the highest ... (n)",
  "- X: n ...", "X leads ... (n)", rows/columns) equals an independent
  pandas computation done here, with this test's own aggregation choice.
  (The quality score itself is checked by the Verifier only, not recomputed.)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd
import pytest

from agents.answers import NOT_AVAILABLE_PREFIX
from agents.pipeline import make_pipeline
from agents.router import SCOPE_REPLY

RNG = np.random.default_rng(20261111)
REGIONS = ["North", "South", "East", "West"]
NA_START = f"Answer: {NOT_AVAILABLE_PREFIX}"


@dataclass
class Shape:
    name: str
    make: Callable  # (folder) -> (path, frame as pandas reads it independently)
    group: Optional[str] = None
    value: Optional[str] = None
    agg: str = "sum"            # this test's own choice: sum | mean
    ids: tuple = ()
    top_na: bool = False        # the top-item question must be "not available"
    chart_na: bool = False
    chart_by: Optional[str] = None  # ask the chart by this column (default: group)
    numeric: tuple = ()         # columns pandas should read as numbers (coerced)
    extra: dict = field(default_factory=dict)


def _csv(name: str, df: pd.DataFrame):
    def make(folder):
        path = folder / f"{name}.csv"
        df.to_csv(path, index=False)
        return path, pd.read_csv(path)
    return make


def _raw(name: str, content: str):
    def make(folder):
        path = folder / f"{name}.csv"
        path.write_text(content, encoding="utf-8")
        return path, pd.read_csv(path)
    return make


def _money(n, lo=10, hi=5000):
    return np.round(RNG.uniform(lo, hi, n), 2)


def _regions(n):
    return RNG.choice(REGIONS, n)


def _xlsx(folder):
    path = folder / "two_sheets.xlsx"
    orders = pd.DataFrame({"Region": _regions(200), "Category": RNG.choice(["Tech", "Office"], 200),
                           "Sales": _money(200)})
    with pd.ExcelWriter(path) as xw:
        orders.to_excel(xw, sheet_name="Orders", index=False)
        pd.DataFrame({"Returned": ["Yes"] * 5}).to_excel(xw, sheet_name="Returns", index=False)
    return path, pd.read_excel(path, sheet_name=0)


def _mixed(n=300):
    amount = _money(n).astype(object)
    amount[RNG.choice(n, 25, replace=False)] = "abc"
    return pd.DataFrame({"region": _regions(n), "amount": amount})


def _currency(n=300):
    amount = _money(n).astype(object)
    for i in RNG.choice(n, 20, replace=False):
        amount[i] = f"${float(amount[i]):,.2f}"
    return pd.DataFrame({"region": _regions(n), "amount": amount})


N = 300
SHAPES = [
    Shape("no_numeric", _csv("no_numeric", pd.DataFrame({
        "region": _regions(N), "product": RNG.choice(list("ABCDE"), N),
        "note": RNG.choice(["ok", "late", "n/a"], N)})),
        group="region", value="amount", top_na=True),
    Shape("all_numeric", _csv("all_numeric", pd.DataFrame({
        "a": RNG.normal(size=N), "b": RNG.normal(size=N), "amount": _money(N)})),
        group="region", value="amount", top_na=True, chart_na=True),
    Shape("one_column", _csv("one_column", pd.DataFrame({"amount": _money(N)})),
          group="region", value="amount", top_na=True, chart_na=True),
    Shape("header_only", _raw("header_only", "region,amount\n"),
          group="region", value="amount", top_na=True, chart_na=True),
    Shape("odd_headers", _raw("odd_headers", ",région,amount,amount\n" + "".join(
        f"{i},{RNG.choice(['Nord', 'Sud', 'Est'])},{RNG.uniform(1, 900):.2f},{i % 7}\n"
        for i in range(1, N + 1))),
        group="région", value="amount", ids=("Unnamed: 0",)),
    Shape("numeric_id", _csv("numeric_id", pd.DataFrame({
        "customer_number": np.arange(1001, 1001 + N), "region": _regions(N),
        "amount": _money(N)})),
        group="region", value="amount", ids=("customer_number",), chart_by="customer_number"),
    Shape("flags", _csv("flags", pd.DataFrame({
        "region": _regions(N), "churn": RNG.choice(["Yes", "No"], N),
        "active": RNG.choice([0, 1], N), "amount": _money(N)})),
        group="region", value="amount"),
    Shape("negative", _csv("negative", pd.DataFrame({
        "region": _regions(N), "profit": np.round(RNG.uniform(-900, 600, N), 2)})),
        group="region", value="profit"),
    Shape("dates_only", _csv("dates_only", pd.DataFrame({
        "order_date": pd.date_range("2025-01-01", periods=N, freq="D").strftime("%Y-%m-%d"),
        "ship_date": pd.date_range("2025-01-03", periods=N, freq="D").strftime("%Y-%m-%d")})),
        group="region", value="amount", top_na=True, chart_na=True),
    Shape("500_groups", _csv("500_groups", pd.DataFrame({
        "store": [f"S{i % 500:03d}" for i in range(5000)], "sales": _money(5000)})),
        group="store", value="sales"),
    Shape("mixed_types", _csv("mixed_types", _mixed()), group="region", value="amount",
          numeric=("amount",)),
    Shape("currency_text", _csv("currency_text", _currency()), group="region", value="amount",
          numeric=("amount",)),
    Shape("wide_64", _csv("wide_64", pd.DataFrame({
        "region": _regions(N), **{f"c{i}": RNG.normal(size=N) for i in range(64)},
        "amount": _money(N)})),
        group="region", value="amount"),
    Shape("two_sheets", _xlsx, group="Region", value="Sales"),
    Shape("rows_50k", _csv("rows_50k", pd.DataFrame({
        "region": _regions(50_000), "category": RNG.choice(["A", "B", "C"], 50_000),
        "amount": _money(50_000)})),
        group="region", value="amount"),
    Shape("flag_only", _csv("flag_only", pd.DataFrame({
        "region": _regions(N), "returned": RNG.choice([0, 1], N)})),
        group="region", value="amount", top_na=True),
    Shape("price_mean", _csv("price_mean", pd.DataFrame({
        "region": _regions(N), "price": _money(N, 1, 90)})),
        group="region", value="price", agg="mean"),
]
assert len(SHAPES) >= 15


def questions(s: Shape) -> dict[str, str]:
    return {
        "quality": "What is the data quality of this file?",
        "top": f"Which {s.group} has the highest {s.value}?",
        "chart": f"Show {s.value} by {s.chart_by or s.group} as a bar chart",
        "summary": "Write an executive summary of this data",
    }


# --------------------------------------------------------------------------- #
# Independent expectations (pandas only)
# --------------------------------------------------------------------------- #
def expected_table(s: Shape, df: pd.DataFrame, value: Optional[str], group: str) -> pd.Series:
    g = df[group].astype("string")
    if not value:
        return g.value_counts()
    v = pd.to_numeric(df[value], errors="coerce")
    return (v.groupby(g).mean() if s.agg == "mean" else v.groupby(g).sum()).dropna()


def number(text: str) -> float:
    return float(text.replace(",", "").replace("$", ""))


def close(shown: str, expected: float) -> bool:
    decimals = len(shown.split(".", 1)[1]) if "." in shown else 0
    return abs(number(shown) - expected) <= 0.5 * 10 ** (-decimals) + 1e-9


TOP_RE = re.compile(r"^Answer: (?P<item>.+?) has the highest (?:total|average) (?P<col>.+?) "
                    r"\((?P<n>-?[\d,.]+)\)\.")
COUNT_RE = re.compile(r"^Answer: (?P<item>.+?) has the highest row count \((?P<n>[\d,]+)\)\.")
BULLET_RE = re.compile(r"^- (?P<item>.+?): (?P<n>-?[\d,.]+) (?:total|average) (?P<col>[^,]+)")
LEADS_RE = re.compile(r"^- (?P<item>.+?) leads (?:total|average) (?P<col>.+?) by (?P<grp>.+?) "
                      r"\((?P<n>-?[\d,.]+)\)")


def check_ranked_lines(s: Shape, df: pd.DataFrame, answer: str) -> int:
    """Compare every ranked figure with pandas; returns how many were checked."""
    checked = 0
    lines = answer.splitlines()
    m = TOP_RE.match(lines[0]) or COUNT_RE.match(lines[0])
    if m:
        col = m.groupdict().get("col")
        value = col if col and col in df.columns else None
        group = s.chart_by if s.chart_by and s.chart_by not in s.ids else s.group
        group = group if group in df.columns else s.group
        table = expected_table(s, df, value, group).sort_values(ascending=False)
        assert m.group("item") == str(table.index[0]), (s.name, answer)
        assert close(m.group("n"), table.iloc[0]), (s.name, answer, table.iloc[0])
        checked += 1
    for line in lines[1:]:
        b = BULLET_RE.match(line)
        if b and b.group("col").strip() in df.columns:
            table = expected_table(s, df, b.group("col").strip(), s.group)
            if b.group("item") in table.index:
                assert close(b.group("n"), table[b.group("item")]), (s.name, line)
                checked += 1
        lead = LEADS_RE.match(line)
        if lead and lead.group("col") in df.columns and lead.group("grp") in df.columns:
            table = expected_table(s, df, lead.group("col"), lead.group("grp"))
            table = table.sort_values(ascending=False)
            assert lead.group("item") == str(table.index[0]), (s.name, line)
            assert close(lead.group("n"), table.iloc[0]), (s.name, line)
            checked += 1
    size = re.search(r"for (\d[\d,]*) rows and (\d+) columns", answer)
    if size:
        assert number(size.group(1)) == len(df) and int(size.group(2)) == df.shape[1], s.name
        checked += 1
    return checked


# --------------------------------------------------------------------------- #
# The test
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def pipe():
    return make_pipeline("offline")


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    folder = tmp_path_factory.mktemp("fuzz")
    return {s.name: s.make(folder) for s in SHAPES}


RESULTS: dict = {}


@pytest.mark.parametrize("kind", ["quality", "top", "chart", "summary"])
@pytest.mark.parametrize("shape", SHAPES, ids=[s.name for s in SHAPES])
def test_shape(pipe, made, shape, kind):
    path, df = made[shape.name]
    for col in shape.numeric:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    q = questions(shape)[kind]
    result = pipe.run(f"fuzz-{shape.name}-{kind}", q, str(path))
    answer = result.sections[-1][1]
    everything = result.text
    if answer == SCOPE_REPLY:
        # the router's standard refusal: none of the question's words relate to
        # this file (e.g. "region"/"amount" on a dates-only file)
        assert (kind == "top" and shape.top_na) or (kind == "chart" and shape.chart_na), \
            (shape.name, kind)
        RESULTS[(shape.name, kind)] = "scope reply"
        return

    assert answer.startswith("Answer: "), (shape.name, kind, answer)
    assert "Error:" not in everything and "\\n" not in everything
    assert not re.search(r"\{'|\['|': \{|\]\}", everything), everything
    for (_agent, tool), args in zip(result.tool_calls, result.tool_args):
        if tool == "generate_chart":
            assert args.get("x_column") not in shape.ids, (shape.name, args)
    plotted = [e for e in result.evidence if "Plotted values (" in e]
    for note in plotted:
        assert len(note.split("largest first): ", 1)[1].split("; ")) <= 16

    na = answer.startswith(NA_START)
    if (kind == "top" and shape.top_na) or (kind == "chart" and shape.chart_na):
        assert na, (shape.name, kind, answer)
        assert "Questions this file can answer:" in answer
        assert not result.images
    else:
        assert not na, (shape.name, kind, answer)
        assert result.answer_check["status"] in ("verified", "no_figures"), \
            (shape.name, kind, answer, result.answer_check)
        if kind == "chart":
            assert result.images, (shape.name, answer)
    checked = check_ranked_lines(shape, df, answer)
    if kind in ("top", "chart") and not na:
        assert checked >= 1, (shape.name, kind, answer)
    RESULTS[(shape.name, kind)] = checked
