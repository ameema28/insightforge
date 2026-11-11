"""Polish batch, group C: output fixes from the browser check."""

import re

import pytest

from agents.pipeline import make_pipeline
from eval.fixture_data import materialize
from ui_helpers import worked_out_md

PIPE = make_pipeline("offline")


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    folder = tmp_path_factory.mktemp("c")
    return {"churn": str(materialize("fixture:churn.csv", folder)),
            "store": str(materialize("fixture:superstore.xlsx", folder))}


def _final(question, path):
    return PIPE.run("s", question, path).sections[-1][1]


def _section(text, heading):
    block = text.split(f"**{heading}**", 1)[1]
    return [ln for ln in block.split("**", 1)[0].splitlines() if ln.startswith("- ")]


def test_c1_quality_answer_lists_every_flag_once(messy_csv):
    final = _final("What is the data quality of this file?", messy_csv)
    flags = [ln for ln in final.splitlines() if ln.startswith("- Flag: ")]
    assert len(flags) == 5  # the Flags card says 5 on the messy demo
    joined = " ".join(flags)
    for part in ("missing or unreadable", "duplicate", "case or spaces", "delimiter", "currency"):
        assert part in joined
    assert "Data quality score:" not in final  # the headline already has it
    assert final.count("87.1/100") == 1


NOTE = "Note: product has spelling variants (e.g. HEADSET / Headset); totals are per spelling."


@pytest.mark.parametrize("question", [
    "Which product has the highest amount?",
    "Show amount by product as a bar chart",
])
def test_c2_variant_note_on_product_answers(messy_csv, question):
    r = PIPE.run("s", question, messy_csv)
    assert r.sections[-1][1].endswith(NOTE)
    assert r.answer_check["status"] == "verified"


def test_c2_note_only_for_the_column_asked_about(messy_csv):
    assert "spelling variants (e.g." not in _final("Which region has the highest amount?",
                                                   messy_csv)


def test_c2_data_is_not_merged(messy_csv):
    from agents.data_loader import load_dataframe

    df, _ = load_dataframe(messy_csv)
    spellings = set(df["product"].dropna().astype(str))
    assert {"HEADSET", "Headset"} <= spellings  # still separate after loading


def test_c2_summary_note(messy_csv):
    final = _final("Write an executive summary of this data", messy_csv)
    if "leads total amount by product" in final:
        assert NOTE in final


def test_c3_no_chart_shown_below_line(sample_csv):
    final = _final("Show revenue by product as a bar chart", sample_csv)
    assert "shown below" not in final and "(bar chart)" not in final


def test_c4_every_recommendation_maps_to_a_listed_risk(messy_csv):
    final = _final("Write an executive summary of this data", messy_csv)
    risks = _section(final, "Risks")
    recs = _section(final, "Recommendations")
    assert 1 <= len(risks) <= 4 and 1 <= len(recs) <= 3
    names = {"duplicate rows": "duplicate", "missing values": "missing",
             "spelling variants": "case or spaces", "merged records": "delimiter",
             "currency text": "currency", "mixed date formats": "more than one format",
             "constant columns": "constant"}
    for rec in recs:
        m = re.search(r"\(risk: (.+?)\)\.$", rec)
        assert m, rec
        assert any(names[m.group(1)] in r for r in risks), (rec, risks)


def test_c4_clean_file_recommendation_maps_to_a_finding(sample_csv):
    final = _final("Write an executive summary of this data", sample_csv)
    recs = _section(final, "Recommendations")
    assert recs and all("(finding: " in r for r in recs)
    assert "East" in recs[0] and "- East leads" in final


def test_c5_churn_rate_is_headline_and_first_finding(fx):
    final = _final("Write an executive summary of this data", fx["churn"])
    assert re.match(r"Answer: .+ has the highest Churn = Yes rate by Contract \([\d.]+%\)", final)
    assert _section(final, "Key findings")[0].startswith("- Month-to-month has the highest Churn")


def test_c6_top_lists_show_up_to_ten(fx):
    final = _final("Which Region has the highest Sales?", fx["store"])
    for region in ("West", "East", "Central", "South"):
        assert re.search(rf"^- {region}: ", final, re.M), region


def test_c7_superstore_trace_has_no_empty_bullets(fx):
    r = PIPE.run("s", "Which Region has the highest Sales?", fx["store"])
    md = worked_out_md(r.route, r.steps, r.sections, r.answer_check, r.superseded)
    assert not re.search(r"^\s*(?:>\s*)?[-*]?\s*$", md.replace("\n\n", "\n"), re.M), md


def test_c7_multiline_live_reply_is_quoted_without_empty_lines():
    sections = [("data_scout", "Rows: 9,994 | Columns: 21\n\n* \n-\n\nQuality: 89.8/100"),
                ("analyst", "Answer: West")]
    route = {"intent": "stats", "agents": ["data_scout", "analyst"], "matched": []}
    md = worked_out_md(route, [], sections, {}, [])
    quoted = [ln for ln in md.splitlines() if ln.startswith("  >")]
    assert quoted == ["  > Rows: 9,994 | Columns: 21", "  > Quality: 89.8/100",
                      "  > (its reply is the answer above)"]
