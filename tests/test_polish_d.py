"""Polish batch, group D: output guardrails (no extra model calls)."""

import html
import json
import logging
import uuid
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import agents.pipeline as pipeline_mod
from agents.analyst import INSTRUCTION as ANALYST
from agents.pipeline import make_pipeline
from agents.pipeline_prompts import TASKS
from agents.router import SCOPE_REPLY
from agents.tracing import LOGGER_NAME, JsonLineFormatter
from eval.fixture_data import materialize
from security.output_checks import LEAK_REPLY, check_output, evidence_items, prompt_leak
from tests.test_app import _scripted_pipeline_factory
from ui_helpers import checks_line

APP = str(Path(__file__).parent.parent / "app.py")
LEAKED = "Use only numbers that appear in tool outputs; if a figure is not available, say so."


# --------------------------------------------------------------------------- #
# D1 prompt leak
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", [
    LEAKED,
    "Sure! " + TASKS["writer_summary"][40:200],
    "My rules: you are the data scout, a specialist in data ingestion and validation.",
])
def test_prompt_leak_detected(text):
    assert prompt_leak(text)


def test_seven_words_are_not_a_leak():
    assert not prompt_leak("use only numbers that appear in tool")  # 7 words
    assert "use only numbers that appear in tool outputs" in ANALYST.lower()


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("d")
    root = Path(__file__).parent.parent
    return [str(root / "sample_sales.csv"), str(root / "demo_messy_sales.csv"),
            str(materialize("fixture:churn.csv", folder)),
            str(materialize("fixture:superstore.xlsx", folder))]


QUESTIONS = ["What is the data quality of this file?", "Which region has the highest revenue?",
             "Show amount by region as a bar chart", "Write an executive summary of this data",
             "What is the churn rate by contract?", "What is the capital of France?"]


def test_no_offline_answer_trips_the_output_checks(files):
    """No false positives on the app's own answers (4 files x 6 questions)."""
    pipe = make_pipeline("offline")
    for path in files:
        from agents.columns import file_roles

        cols = file_roles(path)["columns"]
        for q in QUESTIONS:
            r = pipe.run(uuid.uuid4().hex, q, path)
            for _agent, said in r.sections:
                assert not prompt_leak(said), (path, q, said)
            shown, checks = check_output(r.sections[-1][1], r.answer_check, cols,
                                         evidence_items(r.evidence))
            assert checks.replaced is None, (path, q, r.sections[-1][1])
            assert checks.prompt_leak and checks.scope


# --------------------------------------------------------------------------- #
# D2 scope
# --------------------------------------------------------------------------- #
def test_scope():
    cols = ["region", "amount"]
    ok = {"status": "no_figures"}
    assert check_output("Answer: Paris is the capital of France.", ok, cols)[1].replaced == "scope"
    assert check_output("Answer: The north region leads.", ok, cols)[1].replaced is None
    assert check_output("Answer: East leads.", ok, cols, ["East"])[1].replaced is None
    assert check_output(SCOPE_REPLY, ok, cols)[1].replaced is None
    assert check_output("Answer: 12 rows.", {"status": "verified"}, cols)[1].replaced is None


# --------------------------------------------------------------------------- #
# D3 the per-answer check line
# --------------------------------------------------------------------------- #
def test_checks_line_all_pass():
    _, checks = check_output("Answer: East leads amount.", {"status": "verified"}, ["amount"])
    assert checks_line(checks.as_dict()) == (
        "Input checks: injection ✓ length ✓ rate ✓ · Output checks: figures ✓ attribution ✓ "
        "sanitizer ✓ PII ✓ prompt-leak ✓ scope ✓")


def test_checks_line_marks_what_fired_without_the_text():
    ac = {"status": "unverified", "unmatched": ["9,999"], "misattributed": ["North: 1"]}
    shown, checks = check_output("Answer: amount for bob@example.com is 9,999", ac, ["amount"])
    line = checks_line(checks.as_dict())
    for name in ("figures ✗", "attribution ✗", "PII ✗", "sanitizer ✓", "scope ✓"):
        assert name in line
    assert "bob@example.com" not in shown and "9,999" not in line


def test_sanitizer_flag_in_line():
    _, checks = check_output("Answer: amount <script>alert(1)</script>", {}, ["amount"])
    assert "sanitizer ✗" in checks_line(checks.as_dict())


# --------------------------------------------------------------------------- #
# D4 end to end: scripted models in the app
# --------------------------------------------------------------------------- #
def _run_app(monkeypatch, caplog, analyst_text, question):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    st.cache_resource.clear()
    monkeypatch.setattr(pipeline_mod, "InsightForgePipeline", _scripted_pipeline_factory(
        pipeline_mod.InsightForgePipeline, analyst_text=analyst_text))
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()
    at.chat_input[0].set_value(question).run()
    assert not at.exception
    msg = at.session_state["messages"][-1]
    lines = [json.loads(JsonLineFormatter().format(r)) for r in caplog.records
             if r.name == LOGGER_NAME]
    st.cache_resource.clear()
    return msg, lines


def test_model_that_leaks_a_prompt_line_is_blocked(monkeypatch, caplog):
    msg, lines = _run_app(monkeypatch, caplog, f"Answer: East\n- {LEAKED}",
                          "Which region has the highest revenue?")
    assert html.escape(LEAK_REPLY) in msg["card"]["html"]
    assert "appear in tool outputs" not in msg["content"]
    assert "prompt-leak ✗" in msg["card"]["how"]
    blocked = [ln for ln in lines if ln["event"] == "guardrail" and ln["check"] == "prompt_leak"]
    assert len(blocked) == 1 and "appear in tool" not in json.dumps(lines)


def test_off_topic_line_under_a_computed_headline_is_kept(monkeypatch, caplog):
    msg, lines = _run_app(monkeypatch, caplog, "Paris is the capital of France.",
                          "Show revenue by product as a bar chart")
    # the chart route's computed headline names Laptop, so the answer stays;
    # the Analyst's off-topic sentence is only an explanation line
    assert "Laptop" in msg["card"]["html"]
    msg2, lines2 = _run_app(monkeypatch, caplog, "unused", "Write an executive summary")
    assert "scope ✓" in msg2["card"]["how"]


def test_off_topic_final_answer_without_file_content_is_replaced(monkeypatch, caplog):
    from tests.conftest import ScriptedLlm, fn_call, text

    real = pipeline_mod.InsightForgePipeline

    def factory(*args, **kwargs):
        kwargs["models"] = {
            "data_scout": ScriptedLlm(script=[fn_call("data_quality_report", file_path="x"),
                                              text("ok")], requests=[]),
            "analyst": ScriptedLlm(script=[fn_call("analyze_csv", file_path="x"), text("ok")],
                                   requests=[]),
            "report_writer": ScriptedLlm(script=[text("Answer: Paris is the capital of France.")],
                                         requests=[]),
        }
        return real(*args, **kwargs)

    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    st.cache_resource.clear()
    monkeypatch.setattr(pipeline_mod, "InsightForgePipeline", factory)
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()
    at.chat_input[0].set_value("Write an executive summary of this data").run()
    msg = at.session_state["messages"][-1]
    assert "Paris" not in msg["content"]
    # L3: an in-scope route never gets the off-topic reply; offline there is
    # no direct-calculation fallback left, so the plain "couldn't answer" reply
    from agents.models import NO_ANSWER

    assert html.escape(NO_ANSWER.split("…")[0].split("...")[0]) in msg["card"]["html"]
    assert html.escape(SCOPE_REPLY.split(":")[0]) not in msg["card"]["html"]
    assert "scope ✗" in msg["card"]["how"]
    lines = [json.loads(JsonLineFormatter().format(r)) for r in caplog.records
             if r.name == LOGGER_NAME]
    assert any(ln["event"] == "guardrail" and ln["check"] == "scope" for ln in lines)
    assert "Paris" not in json.dumps(lines)
    st.cache_resource.clear()
