"""Missing vs unreadable counts, and top region/product by revenue (QA item K4)."""

import pandas as pd

from agents.data_loader import load_dataframe, profile_to_text
from agents.pipeline import make_pipeline
from agents.tools import analyze_csv


def test_messy_file_splits_missing_into_empty_and_unreadable(messy_csv):
    _df, p = load_dataframe(messy_csv)
    assert (p["total_missing"], p["total_empty"], p["total_unreadable"]) == (128, 116, 12)
    # 116 = what plain pandas reports as NA before any type inference
    raw_na = int(pd.read_csv(messy_csv, sep=";").isna().sum().sum())
    assert p["total_empty"] == raw_na
    assert p["quality_score"] == 87.1  # the score itself is unchanged
    flag = p["flags"][0]
    assert flag.startswith("128 missing or unreadable cells (116 empty or NA, 12 unreadable")
    assert "(incl. 10 unreadable)" in profile_to_text(p)  # amount column


def test_clean_file_keeps_plain_missing_wording(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text("a,b\n1,\n2,3\n", encoding="utf-8")
    _df, p = load_dataframe(str(f))
    assert p["total_unreadable"] == 0
    assert p["flags"][0].startswith("1 missing cells;")


def test_analyze_csv_reports_split_and_top_names(sample_csv, messy_csv):
    sales = analyze_csv(sample_csv)
    assert "Top Region by total Revenue: East (1,600.00)" in sales
    assert "Top Product by total Revenue: Laptop (4,800.00)" in sales
    assert "Missing Values (Total): 128 (116 empty or NA, 12 unreadable)" in analyze_csv(messy_csv)


def test_offline_answer_names_highest_revenue_region(sample_csv):
    result = make_pipeline("offline").run("s", "Which region has the highest revenue?", sample_csv)
    assert "Answer: East has the highest total Revenue (1,600.00)." in result.text
