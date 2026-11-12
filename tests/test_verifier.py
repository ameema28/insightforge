"""A3: deterministic figure verifier and the one retry of the final agent."""

import json
import logging
import uuid

import pytest

from agents.pipeline import InsightForgePipeline, make_pipeline
from agents.tracing import LOGGER_NAME, JsonLineFormatter
from agents.verifier import BADGE_FAIL, BADGE_OK, figures, verify
from tests.conftest import ScriptedLlm, fn_call, text

EVIDENCE = ["REGION-LEVEL BREAKDOWN (total Revenue)\n  Top Region by total Revenue: East (1,600)\n"
            "  East: 1,600 total Revenue\nDATA QUALITY SCORE: 87.1/100\n"
            "  amount: mean=500.10, max=2483.87\n  Month-to-month: 46.6% Yes (61 of 131)\n"
            "completeness=94%"]


@pytest.mark.parametrize("answer,status,unmatched", [
    ("Answer: East has the highest total Revenue (1,600).", "verified", []),
    ("Quality score **87.1/100**", "verified", []),
    ("1. East: $1,600", "verified", []),            # list marker ignored
    ("Max amount 2,483.9", "verified", []),          # 1 decimal shown
    ("Max amount 2,484", "verified", []),
    ("Month-to-month churns most (46.6%, 61 of 131).", "verified", []),
    ("Completeness is 94%.", "verified", []),
    ("Orders up to 2026-01-15 were included.", "no_figures", []),  # dates ignored
    ("Order ORD-1030 and Q3 look fine.", "no_figures", []),         # glued to letters
    ("Out of scope: ask about the file.", "no_figures", []),
    ("East has 1,650", "unverified", ["1,650"]),
    ("East is 31% of revenue", "unverified", ["31%"]),               # derived share
    ("About 2,500", "unverified", ["2,500"]),
])
def test_rules(answer, status, unmatched):
    check = verify(answer, EVIDENCE)
    assert check.status == status, (answer, check)
    assert check.unmatched == unmatched


def test_numbers_from_the_question_are_ignored():
    assert verify("Top 3 regions: East (1,600)", EVIDENCE, "Show the top 3 regions").status \
        == "verified"
    assert verify("Top 3 regions: East (1,600)", EVIDENCE, "Show the top regions").status \
        == "unverified"


def test_structured_state_counts_as_evidence():
    assert verify("Total is 4,800.", [{"values": {"Laptop": 4800.0}}]).status == "verified"


def test_figure_parsing():
    assert [f.value for f in figures("-$1,234.50 and 7% and ID-99 and x2")] == [-1234.5, 7.0]


def test_badge_wording():
    assert BADGE_OK == "All figures found in tool output"
    assert BADGE_FAIL == "Some figures could not be verified"


def _models(*answers):
    return {
        "data_scout": ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"),
                                          text("Rows: 10")], requests=[]),
        "analyst": ScriptedLlm(script=[fn_call("analyze_csv", file_path="f"),
                                       *[text(a) for a in answers]], requests=[]),
        "report_writer": ScriptedLlm(script=[text("unused")], requests=[]),
    }


def test_bad_then_good_answer_is_retried_once_and_verified(sample_csv, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    # The model's own Answer line is replaced by the computed headline (A1), so
    # the wrong figure sits in its explanation.
    models = _models("Answer: East.\n- East: 1,650 total Revenue",
                     "Answer: East.\n- East: 1,600.00 total Revenue")
    result = InsightForgePipeline(models=models).run("s", "Which region has the highest revenue?",
                                                     sample_csv)
    assert {k: v for k, v in result.answer_check.items() if k != "ms"} == {
        "status": "verified", "checked": 2, "unmatched": [], "misattributed": [],
        "retried": True, "unverifiable": False, "missing_tools": 0}
    assert isinstance(result.answer_check["ms"], int)
    assert result.sections[-1] == ("analyst", "Answer: East has the highest total Revenue "
                                              "(1,600.00).\n- East: 1,600.00 total Revenue")
    assert result.superseded == [("analyst", "Answer: East.\n- East: 1,650 total Revenue")]
    retry_instruction = str(models["analyst"].requests[-1].config.system_instruction)
    assert "VERIFIER: these figures" in retry_instruction and "1,650" in retry_instruction
    assert result.llm_calls == 2 + 3  # Scout 2, Analyst tool + answer + retry


def test_bad_twice_is_shown_unverified_and_logged_without_figures(sample_csv, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    result = InsightForgePipeline(models=_models("Answer: East.\n- East: 1,650 total")).run(
        "s", "Which region has the highest revenue?", sample_csv)
    assert result.answer_check["status"] == "unverified" and result.answer_check["retried"]
    assert result.answer_check["unverifiable"]  # A3: the app replaces it (live mode)
    assert result.sections[-1][1].endswith("- East: 1,650 total")
    lines = [json.loads(JsonLineFormatter().format(r)) for r in caplog.records
             if r.name == LOGGER_NAME]
    verify_lines = [ln for ln in lines if ln["event"] == "verify"]
    assert verify_lines == [{**verify_lines[0], "status": "unverified", "agent": "verifier"}]
    assert "1,650" not in json.dumps(lines) and "1650" not in json.dumps(lines)


def test_good_answer_is_not_retried(sample_csv):
    models = _models("Answer: East has the highest total Revenue (1,600).")
    result = InsightForgePipeline(models=models).run("s", "Which region has the highest revenue?",
                                                     sample_csv)
    assert result.answer_check["status"] == "verified" and not result.answer_check["retried"]
    assert result.superseded == [] and result.llm_calls == 4


def test_scope_reply_has_no_figures(sample_csv):
    result = make_pipeline("offline").run("s", "What is the capital of France?", sample_csv)
    assert result.answer_check["status"] == "no_figures"


@pytest.mark.parametrize("question", [
    "What is the data quality of this file?", "How many missing cells are there in total?",
    "Which column has the most missing values?", "How many duplicate rows are there?",
    "Which region has the highest revenue?", "What is the maximum amount?",
    "Show amount by region as a bar chart", "Write an executive summary of this data",
])
def test_offline_answers_pass_the_verifier(messy_csv, question):
    result = make_pipeline("offline").run(uuid.uuid4().hex, question, messy_csv)
    assert result.answer_check["status"] == "verified", (result.sections[-1], result.answer_check)
    assert not result.answer_check["retried"]
