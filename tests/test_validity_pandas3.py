"""
Regression test for the validity dimension under pandas 3 (item 13).

Validity = share of columns that inferred to a concrete (non-text) type.
pandas 3 gives text columns the dtype "str" instead of "object", and the old
check (`dtype != "object"`) counted them as typed, so validity was always 100%.
"""

import pandas as pd

from agents.data_loader import load_dataframe, profile_dataframe


def test_text_columns_do_not_count_as_typed():
    df = pd.DataFrame({"name": ["a", "b", "c"], "amount": [1.0, 2.0, 3.0]})
    assert profile_dataframe(df)["dimensions"]["validity"] == 0.5


def test_explicit_string_and_object_dtypes_are_text():
    df = pd.DataFrame({
        "s": pd.Series(["x", "y"], dtype="string"),
        "o": pd.Series(["x", "y"], dtype=object),
        "n": [1, 2],
        "d": pd.to_datetime(["2026-01-01", "2026-01-02"]),
    })
    assert profile_dataframe(df)["dimensions"]["validity"] == 0.5


def test_bundled_sample_validity(sample_csv):
    # Date (datetime), Revenue and Units (numeric) are typed; Product and Region are text.
    _df, profile = load_dataframe(sample_csv)
    assert profile["dimensions"]["validity"] == 0.6
