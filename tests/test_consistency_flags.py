"""P5: case/space category variants and delimiter-containing cells are flagged only."""

import pandas as pd

from agents.data_loader import category_variants, delimiter_values, load_dataframe


def test_demo_score_unchanged_and_new_flags(messy_csv):
    _df, p = load_dataframe(messy_csv)
    assert p["quality_score"] == 87.1 and p["quality_grade"] == "B (good)"
    flags = " | ".join(p["flags"])
    assert "differ only by case or spaces" in flags
    assert "HEADSET" in flags and "Headset" in flags and "'Headset  '" in flags
    assert "contain the file delimiter ';'" in flags
    assert p["category_variants"]["product"]
    assert p["delimiter_values"]["product"]["example"] == "Laptop;Mouse"


def test_clean_sample_has_no_new_flags(sample_csv):
    _df, p = load_dataframe(sample_csv)
    assert p["category_variants"] == {} and p["delimiter_values"] == {}
    assert p["flags"] == ["no major data-quality issues detected"]


def test_values_are_not_normalised():
    df = pd.DataFrame({"p": ["A", "a ", "B"], "n": [1, 2, 3]})
    before = df.copy()
    assert category_variants(df) == {"p": ["A", "a "]}
    pd.testing.assert_frame_equal(df, before)


def test_delimiter_detection_needs_a_delimiter():
    df = pd.DataFrame({"p": ["x;y", "z"]})
    assert delimiter_values(df, None) == {}
    assert delimiter_values(df, ";") == {"p": {"count": 1, "example": "x;y"}}
