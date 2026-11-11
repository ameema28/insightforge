"""Polish batch, group A: deterministic headlines (A1), attribution (A2), the
unverifiable fallback (A3), not-available replies (A4), wording (A5), charts
(A6) and aggregation by column meaning (A7)."""

import pandas as pd
import pytest

from agents.answers import NOT_AVAILABLE_PREFIX, compose, not_available, tidy
from agents.columns import agg_word, aggregation, column_roles, is_money
from agents.models import UNVERIFIABLE_NOTE
from agents.pipeline import InsightForgePipeline, make_pipeline, run_with_fallback
from agents.tools import analyze_csv, fmt_value, generate_chart, group_breakdown
from agents.verifier import misattributed, verify
from eval.fixture_data import materialize
from tests.conftest import ScriptedLlm, fn_call, text

OFFLINE = make_pipeline("offline")


def _scout():
    return ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"), text("ok")],
                       requests=[])


def _live_like(analyst_script, mode="offline"):
    return InsightForgePipeline(models={"data_scout": _scout(),
                                        "analyst": ScriptedLlm(script=analyst_script, requests=[]),
                                        "report_writer": _scout()}, mode=mode)


@pytest.fixture(scope="module")
def churn(tmp_path_factory):
    return str(materialize("fixture:churn.csv", tmp_path_factory.mktemp("churn")))


# --------------------------------------------------------------------------- #
# A1 deterministic headline
# --------------------------------------------------------------------------- #
def test_wrong_model_headline_is_replaced_by_the_computed_one(sample_csv):
    pipe = _live_like([fn_call("analyze_csv", file_path="f"),
                       text("Answer: **North** leads the portfolio.\n- East: 1,600.00 total Revenue")])
    r = pipe.run("s", "Which region has the highest revenue?", sample_csv)
    final = r.sections[-1][1]
    assert final.splitlines()[0] == "Answer: East has the highest total Revenue (1,600.00)."
    assert "North leads" not in final and "- East: 1,600.00 total Revenue" in final
    assert r.answer_check["status"] == "verified"


def test_headline_computes_a_breakdown_the_model_skipped(sample_csv):
    """The model never called group_breakdown for Product; the code does it."""
    pipe = _live_like([fn_call("analyze_csv", file_path="f"), text("Answer: see below")])
    r = pipe.run("s", "Which product has the lowest units?", sample_csv)
    assert r.sections[-1][1].startswith("Answer: ")
    assert "PRODUCT-LEVEL BREAKDOWN (total Units)" in "\n".join(r.evidence)
    assert r.llm_calls == 4  # no extra model call


def test_quality_headline_is_computed_in_live_shape(messy_csv):
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"),
                                text("Answer: The report has been successfully generated and "
                                     "reviewed.\n- No further steps required.")], requests=[])
    r = InsightForgePipeline(models={"data_scout": scout, "analyst": scout,
                                     "report_writer": scout}).run(
        "s", "What is the data quality of this file?", messy_csv)
    final = r.sections[-1][1]
    assert final == ("Answer: The data quality score is 87.1/100 (B (good)) for 270 rows and "
                     "8 columns.")
    assert r.answer_check["status"] == "verified"


def test_compose_keeps_one_answer_line():
    out = compose("East leads.", "**Answer:** North leads\n- a\n- b")
    assert out == "Answer: East leads.\n- a\n- b"


# --------------------------------------------------------------------------- #
# A2 attribution
# --------------------------------------------------------------------------- #
EVIDENCE = [
    "REGION-LEVEL BREAKDOWN (total amount)\n  Top region by total amount: East (72,407.91)\n"
    "  East: 72,407.91 total amount, 40 units\n  North: 61,000.50 total amount, 31 units\n"
    "RATE BREAKDOWN: Churn = Yes by Contract\n  Month-to-month: 42.7% Yes (55 of 129)\n"
    "  Two year: 2.8% Yes (1 of 36)",
    {"breakdowns": [
        {"group": "region", "kind": "total", "values": {"East": 72407.91, "North": 61000.5}},
        {"group": "Contract", "kind": "rate", "values": {"Month-to-month": 42.7, "Two year": 2.8}},
        {"group": "segment", "kind": "total", "values": {"East": 10.0}},
    ]},
]


@pytest.mark.parametrize("answer,bad", [
    ("North: 72,407.91", ["North: 72,407.91"]),
    ("Answer: North has the highest total amount (72,407.91).", ["North: 72,407.91"]),
    ("East: 72,407.91; North: 61,000.50", []),
    ("East: 72,407.9 total amount, 40 units", []),       # shown precision
    ("- North: 40 units", ["North: 40"]),                # East's units
    ("Month-to-month churn is 42.7% (55 of 129)", []),
    ("Two year churn is 42.7%", ["Two year: 42.7%"]),
    ("East: 10", []),                                    # the item's value in another breakdown
    ("East leads, ahead of North (61,000.50)", []),
])
def test_attribution(answer, bad):
    assert misattributed(answer, EVIDENCE) == bad
    assert verify(answer, EVIDENCE).status == ("unverified" if bad else "verified")


def test_attribution_feedback_names_the_pair(sample_csv):
    pipe = _live_like([fn_call("analyze_csv", file_path="f"),
                       text("Answer: x\n- North: 1,600.00 total Revenue"),
                       text("Answer: x\n- East: 1,600.00 total Revenue")])
    r = pipe.run("s", "Which region has the highest revenue?", sample_csv)
    assert r.answer_check["retried"] and r.answer_check["status"] == "verified"
    retry = str(pipe.agent.sub_agents[1].model.requests[-1].config.system_instruction)
    assert "North: 1,600.00 (belongs to another item)" in retry


# --------------------------------------------------------------------------- #
# A3 unverifiable live text -> direct calculation
# --------------------------------------------------------------------------- #
def test_unverifiable_live_answer_is_replaced(sample_csv, caplog):
    live = _live_like([fn_call("analyze_csv", file_path="f"),
                       text("Answer: x\n- North: 9,999 total Revenue")], mode="live")
    result, note = run_with_fallback(live, lambda: OFFLINE, "s",
                                     "Which region has the highest revenue?", sample_csv)
    assert note == UNVERIFIABLE_NOTE
    assert "9,999" not in result.text
    assert result.sections[-1][1].startswith("Answer: East has the highest total Revenue")
    assert result.answer_check["status"] == "verified"


def test_unverifiable_offline_answer_keeps_its_badge(sample_csv):
    off = _live_like([fn_call("analyze_csv", file_path="f"),
                      text("Answer: x\n- North: 9,999 total Revenue")])
    result, note = run_with_fallback(off, lambda: OFFLINE, "s",
                                     "Which region has the highest revenue?", sample_csv)
    assert note == "" and result.answer_check["status"] == "unverified"


# --------------------------------------------------------------------------- #
# A4 not available
# --------------------------------------------------------------------------- #
def _write(tmp_path, name, df):
    path = tmp_path / name
    df.to_csv(path, index=False)
    return str(path)


def test_no_numeric_column(tmp_path):
    p = _write(tmp_path, "t.csv", pd.DataFrame({"region": ["N", "S", "E"] * 10,
                                                "name": [f"x{i % 4}" for i in range(30)]}))
    r = OFFLINE.run("s", "Which region has the highest amount?", p)
    final = r.sections[-1][1]
    assert final.startswith(f"Answer: {NOT_AVAILABLE_PREFIX}numeric value column")
    assert "Questions this file can answer:" in final and r.llm_calls == 0
    assert "How many rows are there by region?" in final


def test_no_group_column(tmp_path):
    p = _write(tmp_path, "t.csv", pd.DataFrame({"amount": range(30), "price": range(30)}))
    r = OFFLINE.run("s", "Which region has the highest amount?", p)
    assert r.sections[-1][1].startswith(f"Answer: {NOT_AVAILABLE_PREFIX}group column")


def test_no_yes_no_column(sample_csv):
    r = OFFLINE.run("s", "What is the churn rate by region?", sample_csv)
    assert r.sections[-1][1].startswith(f"Answer: {NOT_AVAILABLE_PREFIX}Yes/No")


def test_no_chart_axis(tmp_path):
    p = _write(tmp_path, "t.csv", pd.DataFrame({"amount": range(30), "price": range(30)}))
    r = OFFLINE.run("s", "Show a bar chart of this data", p)
    assert NOT_AVAILABLE_PREFIX in r.sections[-1][1] and not r.images


@pytest.mark.parametrize("question", ["What is the data quality of this file?",
                                      "Which region has the highest revenue?"])
def test_unreadable_file_says_so_plainly(tmp_path, monkeypatch, sample_csv, question):
    """A tool error (here: a file outside the data folders) gives a plain
    'could not be read' answer, not a parsed-error headline or the scope reply."""
    import shutil

    from security.output_checks import check_output

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    path = shutil.copy(sample_csv, outside / "s.csv")
    monkeypatch.setenv("INSIGHTFORGE_DATA_ROOTS", str(tmp_path / "allowed"))
    r = OFFLINE.run("s", question, str(path))
    final = r.sections[-1][1]
    assert final.startswith("Answer: The file could not be read: Access denied"), final
    assert str(outside) not in final  # path-free
    assert check_output(final, r.answer_check, ["Region"])[1].replaced is None


def test_answerable_questions_are_not_blocked(sample_csv):
    roles = column_roles(pd.read_csv(sample_csv))
    for q in ("Which region has the highest revenue?", "What is the total revenue?",
              "How many rows are there by region?", "Show revenue by product as a bar chart"):
        intent = "chart" if "chart" in q else "stats"
        assert not_available(intent, q, roles) is None, q


# --------------------------------------------------------------------------- #
# A5 wording and number formats
# --------------------------------------------------------------------------- #
def test_tidy():
    raw = ("Answer: **1,600.00** is the top\\nsecond line\n- _42.7%_ churn\n"
           "No further steps required.\nThe report was successfully generated.")
    assert tidy(raw) == "Answer: 1,600.00 is the top\nsecond line\n- 42.7% churn"


def test_formats():
    assert fmt_value(128.0, "units") == "128"
    assert fmt_value(128.0, None, "count") == "128"
    assert fmt_value(1600, "Revenue") == "1,600.00"
    assert fmt_value(2.5, "score") == "2.50"
    assert is_money("MonthlyCharges") and not is_money("Units")


def test_counts_have_no_decimals(sample_csv):
    import re

    line = next(ln for ln in analyze_csv(sample_csv).splitlines() if ln.strip().startswith("Units:"))
    assert re.search(r"min=\d+, max=\d+, total=\d+$", line), line
    revenue = next(ln for ln in analyze_csv(sample_csv).splitlines()
                   if ln.strip().startswith("Revenue:"))
    assert re.search(r"total=\d+\.\d\d$", revenue), revenue  # money keeps 2 decimals


def test_no_invented_framing_on_an_amount_file(messy_csv):
    for q in ("Which region has the highest amount?", "Write an executive summary of this data",
              "Show amount by region as a bar chart"):
        out = OFFLINE.run("s", q, messy_csv).sections[-1][1].lower()
        for word in ("portfolio", "revenue", "sales volume"):
            assert word not in out, (q, word)


# --------------------------------------------------------------------------- #
# A6 charts, A7 aggregation
# --------------------------------------------------------------------------- #
def test_chart_title_and_table(sample_csv, monkeypatch):
    import matplotlib.pyplot as plt

    titles = []
    real = plt.title
    monkeypatch.setattr(plt, "title", lambda t, *a, **k: titles.append(t) or real(t, *a, **k))
    r = OFFLINE.run("s", "Show revenue by product as a bar chart", sample_csv)
    assert titles == ["Total Revenue by Product"]
    assert r.sections[-1][1].startswith("Answer: Laptop has the highest total Revenue (4,800.00).")
    assert r.images


@pytest.mark.parametrize("col,agg", [
    ("Sales", "sum"), ("amount", "sum"), ("Quantity", "sum"), ("TotalCharges", "sum"),
    ("MonthlyCharges", "mean"), ("Price", "mean"), ("fee", "mean"), ("score", "mean"),
    ("Age", "mean"), ("rate", "mean"), ("temperature", "mean"), ("widgets", "mean"),
])
def test_aggregation_by_name(col, agg):
    assert aggregation(col) == agg
    assert agg_word(col) == ("total" if agg == "sum" else "average")


def test_churn_charges_are_averaged(churn):
    df = pd.read_csv(churn)
    out = group_breakdown(churn, "Contract", "MonthlyCharges")
    assert "average MonthlyCharges" in out and "total MonthlyCharges" not in out
    top = df.groupby("Contract")["MonthlyCharges"].mean().sort_values(ascending=False)
    assert f"{top.index[0]}: {top.iloc[0]:,.2f} average MonthlyCharges" in out
    r = OFFLINE.run("s", "Which Contract has the highest MonthlyCharges?", churn)
    assert "average MonthlyCharges" in r.sections[-1][1]
    assert r.answer_check["status"] == "verified"


def test_average_chart(churn):
    out = generate_chart(churn, "Contract", "MonthlyCharges")
    assert out.startswith("data:image/png;base64,")
