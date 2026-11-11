"""P3 / M12 / M13: column roles, generic breakdowns, rate breakdowns, chart rules."""

import base64
import io
import re

import pandas as pd
import pytest

from agents import columns as cr
from agents.data_loader import load_dataframe
from agents.offline_llm import choose_chart_columns
from agents.tools import (
    MAX_BARS,
    analyze_csv,
    chart_series,
    generate_chart,
    group_breakdown,
    safe_error,
)
from eval.fixture_data import materialize


@pytest.fixture(scope="module")
def churn(tmp_path_factory):
    return str(materialize("fixture:churn.csv", tmp_path_factory.mktemp("fx")))


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    return str(materialize("fixture:superstore.xlsx", tmp_path_factory.mktemp("fx")))


def test_words_split_camel_case_and_separators():
    assert cr.words("MonthlyCharges") == ["monthly", "charges"]
    assert cr.words("Row ID") == ["row", "id"]
    assert cr.words("customerID") == ["customer", "id"]
    assert cr.words("order_date") == ["order", "date"]


def test_value_column_by_synonym(sample_csv, messy_csv, churn, store):
    assert cr.value_column(load_dataframe(sample_csv)[0]) == "Revenue"
    assert cr.value_column(load_dataframe(messy_csv)[0]) == "amount"
    assert cr.value_column(load_dataframe(churn)[0]) == "MonthlyCharges"
    assert cr.value_column(load_dataframe(store)[0]) == "Sales"


def test_case_insensitive_and_no_value_column(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("REGION,SALES\nN,1\nS,2\nN,3\n", encoding="utf-8")
    df = load_dataframe(str(f))[0]
    assert cr.value_column(df) == "SALES" and cr.role_column(df, "region") == "REGION"
    g = tmp_path / "y.csv"
    g.write_text("team,score_pct\nA,1.5\nB,2.5\nA,3.5\n", encoding="utf-8")
    report = analyze_csv(str(g))
    assert "Value column used: none" in report
    assert "TEAM-LEVEL BREAKDOWN (row count)" in report


def test_superstore_ids_skipped_everywhere(store):
    df = load_dataframe(store)[0]
    assert {"Row ID", "Order ID", "Postal Code"} <= set(cr.id_columns(df))
    assert "Row ID" not in cr.measure_columns(df) and "Postal Code" not in cr.measure_columns(df)
    assert cr.group_columns(df)[:2] == ["Region", "Category"]
    assert "Country" not in cr.group_columns(df)  # constant
    report = analyze_csv(store)
    summary = report.split("NUMERIC SUMMARY", 1)[1].split("\n\n", 1)[0]
    assert "Row ID:" not in summary and "Postal Code:" not in summary
    top = df.groupby("Region")["Sales"].sum().sort_values(ascending=False)
    expected = f"Top Region by total Sales: {top.index[0]} ({top.iloc[0]:,.2f})"
    assert expected in report


def test_churn_flags_are_not_averaged_and_rates_match_crosstab(churn):
    df = load_dataframe(churn)[0]
    assert set(cr.flag_columns(df)) == {"SeniorCitizen", "Partner", "Churn"}
    report = analyze_csv(churn)
    assert "Flag columns (yes/no or 0/1; counted, not averaged): SeniorCitizen, Partner, Churn" in report
    assert "SeniorCitizen: mean=" not in report
    ct = pd.crosstab(df["Contract"], df["Churn"], normalize="index")["Yes"] * 100
    text = group_breakdown(churn, "contract", "Churn")
    for contract, pct in ct.items():
        assert f"{contract}: {pct:.1f}% Yes" in text
    assert "RATE BREAKDOWN: Churn = Yes by Contract" in report


def test_group_breakdown_errors_name_columns_not_reprs(sample_csv):
    out = group_breakdown(sample_csv, "Nope")
    assert out.startswith("ERROR") and "[" not in out
    assert "Available: Date, Product, Region, Revenue, Units" in out
    ok = group_breakdown(sample_csv, "region", "revenue")  # case-insensitive names
    assert ok.startswith("REGION-LEVEL BREAKDOWN (total Revenue)")
    assert "Top Region by total Revenue: East (1,600)" in ok


def test_chart_choice_skips_ids_and_uses_value_column(sample_csv, messy_csv, churn, store):
    assert choose_chart_columns("Show revenue by product as a bar chart", sample_csv) == ("Product", "Revenue")
    assert choose_chart_columns("Show amount by region as a bar chart", messy_csv) == ("region", "amount")
    assert choose_chart_columns("Show a bar chart", store) == ("Region", "Sales")
    assert choose_chart_columns("Show Sales by Category as a bar chart", store) == ("Category", "Sales")
    assert choose_chart_columns("Show MonthlyCharges by Contract as a chart", churn) == (
        "Contract", "MonthlyCharges")
    x, _ = choose_chart_columns("Plot a chart", churn)
    assert not cr.is_id_like(load_dataframe(churn)[0], x)


def test_chart_refuses_id_axis(store):
    out = generate_chart(store, "Order ID", "Row ID")
    assert out.startswith("ERROR") and "ID-like" in out


def test_bar_chart_caps_at_15_bars_sorted_with_other(tmp_path):
    rows = "\n".join(f"item{i:02d},{i}" for i in range(40))
    f = tmp_path / "many.csv"
    f.write_text("item,sales\n" + rows + "\n", encoding="utf-8")
    df = load_dataframe(str(f))[0]
    # 40 distinct items is nearly unique text, so it's ID-like and can't be an axis
    assert generate_chart(str(f), "item", "sales").startswith("ERROR")
    series = chart_series(df, "item", "sales", "bar")
    assert len(series) == MAX_BARS + 1 and series.index[-1] == "Other (25 more)"
    assert list(series.iloc[:MAX_BARS]) == sorted(series.iloc[:MAX_BARS], reverse=True)


def test_count_chart_without_value_column(churn):
    uri = generate_chart(churn, "Contract", "count")
    assert uri.startswith("data:image/png;base64,")
    assert base64.b64decode(uri.split(",", 1)[1])[:4] == b"\x89PNG"


def test_errors_never_show_server_folders(tmp_path):
    p = tmp_path / "deep" / "secret_dir" / "f.csv"
    msg = safe_error(FileNotFoundError(f"[Errno 2] No such file: '{p}'"), str(p))
    assert "f.csv" in msg and "secret_dir" not in msg and str(tmp_path) not in msg
    generic = safe_error(ValueError("cannot read /app/data/uploads/abc/x.csv now"))
    assert generic == "cannot read x.csv now"
    assert not re.search(r"/app/", generic)
