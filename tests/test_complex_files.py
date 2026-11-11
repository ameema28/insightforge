"""P10: complex files (fixtures generated at test time; no binaries in the repo).

1. Excel with title rows above the header  -> header row detected (fixed)
2. multi-sheet workbook                     -> first sheet used, and said so (fixed)
3. currency strings "$1,200" / "1.200,50"   -> flagged, not converted (limitation)
4. mixed date formats                       -> flagged, not converted (limitation)
5. 60+ columns                              -> works; text lists 40 columns (fixed)
"""

import uuid

import pandas as pd
import pytest

from agents.data_loader import load_dataframe, profile_to_text
from agents.handoff import scout_handoff
from agents.pipeline import make_pipeline
from agents.tools import analyze_csv, data_quality_report
from eval.fixture_data import materialize


@pytest.fixture
def title_rows_xlsx(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Report"
    ws.append(["Quarterly Sales Report"])
    ws.append(["Generated 2026-01-05 by the finance team"])
    ws.append([])
    ws.append(["Region", "Product", "Sales"])
    for row in [("North", "Laptop", 1200), ("East", "Mouse", 25), ("East", "Laptop", 1100),
                ("West", "Monitor", 300), ("North", "Mouse", 30)]:
        ws.append(list(row))
    path = tmp_path / "title_rows.xlsx"
    wb.save(path)
    return str(path)


def test_title_rows_above_header_are_skipped(title_rows_xlsx):
    df, p = load_dataframe(title_rows_xlsx)
    assert list(df.columns) == ["Region", "Product", "Sales"]
    assert len(df) == 5 and pd.api.types.is_numeric_dtype(df["Sales"])
    assert p["source"]["header_row"] == 4
    assert "Header found on row 4 (title rows above it were skipped)" in profile_to_text(p)
    assert "Top Region by total Sales: North (1,230.00)" in analyze_csv(title_rows_xlsx)


def test_normal_excel_header_is_not_moved(tmp_path):
    path = tmp_path / "plain.xlsx"
    pd.DataFrame({"a": [1, 2], "b": ["x", "y"]}).to_excel(path, index=False)
    df, p = load_dataframe(str(path))
    assert list(df.columns) == ["a", "b"] and "header_row" not in p["source"]


def test_multi_sheet_says_which_sheet_is_used(tmp_path):
    store = str(materialize("fixture:superstore.xlsx", tmp_path))
    df, p = load_dataframe(store)
    assert p["source"]["sheet"] == "Orders" and len(df) == 320
    text = data_quality_report(store)
    assert "Sheet used: Orders (first of 2 sheets: Orders, Returns)" in text
    from agents.tools import scout_record

    assert "- sheet used: Orders (first of 2 sheet(s): Orders, Returns)" in scout_handoff(
        scout_record(p, df, "superstore.xlsx"))
    result = make_pipeline("offline").run(uuid.uuid4().hex, "Which region has the highest sales?",
                                          store)
    assert "Sheet used: Orders" in dict(result.sections)["data_scout"]


def test_currency_text_is_flagged_not_converted(tmp_path):
    f = tmp_path / "money.csv"
    f.write_text("item,price\nA,\"$1,200\"\nB,$350.50\nC,\"1.200,50\"\nD,75\nE,\"$2,000\"\n",
                 encoding="utf-8")
    df, p = load_dataframe(str(f))
    assert str(df["price"].dtype) in ("str", "string", "object")  # kept as text
    flag = next(x for x in p["flags"] if "currency" in x)
    assert "4 value(s) in 'price'" in flag and "read as text; not converted" in flag
    assert df["price"].tolist()[0] == "$1,200"  # nothing normalised silently


def test_demo_currency_values_are_flagged_and_score_unchanged(messy_csv):
    _df, p = load_dataframe(messy_csv)
    assert p["quality_score"] == 87.1
    flag = next(x for x in p["flags"] if "currency" in x)
    assert "'amount'" in flag and "counted as unreadable" in flag


def test_mixed_date_formats_are_flagged_not_converted(tmp_path):
    f = tmp_path / "dates.csv"
    f.write_text("order_date,amount\n2026-01-05,10\n05/01/2026,20\nJan 7, 2026,30\n"
                 "2026-02-01,40\n03/02/2026,50\n", encoding="utf-8")
    df, p = load_dataframe(str(f))
    assert not pd.api.types.is_datetime64_any_dtype(df["order_date"])
    flag = next(x for x in p["flags"] if "more than one format" in x)
    assert "'order_date'" in flag and "YYYY-MM-DD" in flag and "not converted" in flag


def test_single_date_format_is_not_flagged(sample_csv):
    _df, p = load_dataframe(sample_csv)
    assert not any("more than one format" in x for x in p["flags"])


def test_wide_file_lists_40_columns_and_still_answers(tmp_path):
    cols = [f"metric_{i:02d}" for i in range(62)] + ["region", "sales"]
    rows = [",".join([str(i + j) for j in range(62)] + [["North", "South"][i % 2], str(10 * i)])
            for i in range(30)]
    f = tmp_path / "wide.csv"
    f.write_text(",".join(cols) + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    report = data_quality_report(str(f))
    assert "Rows: 30 | Columns: 64" in report
    assert "... and 24 more column(s), not listed" in report
    assert report.count(" :: ") == 40
    assert "... and 24 more" in analyze_csv(str(f))
    result = make_pipeline("offline").run(uuid.uuid4().hex, "Which region has the highest sales?",
                                          str(f))
    assert result.sections[-1][1].startswith("Answer: South has the highest total sales")
