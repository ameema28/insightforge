"""Offline demo mode: same ADK pipeline, deterministic stand-in models."""

import re
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from agents.offline_llm import OFFLINE_LABEL
from agents.pipeline import InsightForgePipeline, make_pipeline
from agents.router import SCOPE_REPLY
from agents.settings import get_mode

APP = str(Path(__file__).parent.parent / "app.py")
AI_WORDING = re.compile(r"\bAI\b|Gemini|GPT|\bLLM\b|artificial intelligence", re.I)


FAKE_KEY = "fake-key-for-tests-0000000000"  # not a real key; right shape only


@pytest.mark.parametrize("env,expected", [
    ({}, "offline"),
    ({"GOOGLE_API_KEY": FAKE_KEY}, "live"),
    ({"GEMINI_API_KEY": FAKE_KEY}, "live"),
    ({"GOOGLE_API_KEY": "  "}, "offline"),
    ({"GOOGLE_API_KEY": FAKE_KEY, "INSIGHTFORGE_OFFLINE": "1"}, "offline"),
    ({"GOOGLE_GENAI_USE_VERTEXAI": "true"}, "offline"),
    # placeholders and too-short values count as "no key"
    ({"GOOGLE_API_KEY": "your_google_api_key_here"}, "offline"),
    ({"GEMINI_API_KEY": "YOUR-GEMINI-KEY"}, "offline"),
    ({"GOOGLE_API_KEY": "paste_your_key_here_please_ok_here"}, "offline"),
    ({"GOOGLE_API_KEY": "<your key>"}, "offline"),
    ({"GOOGLE_API_KEY": "x"}, "offline"),
    ({"GOOGLE_API_KEY": "x" * 40}, "offline"),
    ({"GOOGLE_API_KEY": "changeme"}, "offline"),
    ({"GOOGLE_API_KEY": "\t \n"}, "offline"),
    ({"GOOGLE_API_KEY": "your_google_api_key_here", "GEMINI_API_KEY": FAKE_KEY}, "live"),
])
def test_mode_selection(monkeypatch, env, expected):
    monkeypatch.delenv("INSIGHTFORGE_OFFLINE", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert get_mode() == expected


def test_placeholder_key_gives_offline_app_without_showing_the_value(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "your_google_api_key_here")
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    warnings = [w.value for w in at.sidebar.warning]
    assert "Offline demo mode (no valid Gemini key set)" in warnings
    assert not at.sidebar.success
    shown = [e.value for kind in (at.markdown, at.info, at.warning, at.success, at.text,
                                  at.caption) for e in kind]
    assert not any("your_google_api_key_here" in str(v) for v in shown)
    st.cache_resource.clear()


def test_make_pipeline_live_uses_configured_model_name():
    pipe = make_pipeline("live")
    assert [a.model.model for a in pipe.agent.sub_agents] == ["gemini-3.5-flash-lite"] * 3


def test_offline_quality_question_runs_only_the_scout(sample_csv):
    result = make_pipeline("offline").run("s", "What is the data quality of this file?", sample_csv)
    assert result.route["intent"] == "quality"
    assert result.agents_run == ["data_scout"]
    assert result.tool_calls == [("data_scout", "data_quality_report")]
    assert "The data quality score is" in result.text
    assert "for 10 rows and 5 columns" in result.text


def test_offline_summary_runs_all_three_steps(sample_csv):
    result = make_pipeline("offline").run("s", "Write an executive summary of this data", sample_csv)
    assert result.agents_run == ["data_scout", "analyst", "report_writer"]
    assert result.tool_calls == [("data_scout", "data_quality_report"), ("analyst", "analyze_csv")]
    assert "Laptop" in result.text  # product breakdown from analyze_csv


def test_offline_is_deterministic(messy_csv):
    q = "Write an executive summary of this data"
    a = make_pipeline("offline").run("s", q, messy_csv)
    b = make_pipeline("offline").run("t", q, messy_csv)
    assert a.sections == b.sections


def test_offline_chart_picks_columns_from_question(messy_csv):
    result = make_pipeline("offline").run("s", "Show amount by product as a bar chart", messy_csv)
    assert ("analyst", "generate_chart") in result.tool_calls
    assert len(result.images) == 1
    assert "has the highest total amount (" in result.text and "shown below" not in result.text


def test_offline_line_chart_on_sample(sample_csv):
    result = make_pipeline("offline").run("s", "Plot the revenue trend as a line chart", sample_csv)
    assert "The line chart shows total Revenue by Date; the first point is 2026-01-01 (" \
        in result.text


def test_off_topic_question_is_refused_by_the_router_without_agents(sample_csv):
    result = make_pipeline("offline").run("s", "What is the capital of France?", sample_csv)
    assert result.route["intent"] == "unsupported"
    assert result.tool_calls == [] and result.agents_run == [] and result.llm_calls == 0
    assert result.sections == [("router", SCOPE_REPLY)]


def test_tool_error_is_reported_not_raised(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_bytes(b"")
    result = make_pipeline("offline").run("s", "What is the data quality?", str(bad))
    assert result.agents_run == ["data_scout"]
    assert "Tool message" in result.text or "failed" in result.text


@pytest.mark.parametrize("q", [
    "What is the data quality of this file?",
    "Show revenue by product as a bar chart",
    "Write an executive summary of this data",
    "Tell me a joke",
])
def test_no_ai_wording_in_offline_output(sample_csv, q):
    result = make_pipeline("offline").run("s", q, sample_csv)
    assert not AI_WORDING.search(result.text)
    assert not AI_WORDING.search(OFFLINE_LABEL)


def test_app_shows_offline_label_and_runs_pipeline(monkeypatch):
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert any(OFFLINE_LABEL in i.value for i in at.info)
    assert any("Offline demo mode" in w.value for w in at.warning)
    hero = "\n".join(m.value for m in at.markdown)
    assert not AI_WORDING.search(hero)
    at.button(key="sample_sample_sales.csv").click().run()
    at.chat_input[0].set_value("What is the data quality of this file?").run()
    assert not at.exception
    assert "The data quality score is" in "\n".join(m.value for m in at.markdown)
    st.cache_resource.clear()


def test_pipeline_class_still_importable():
    assert InsightForgePipeline is not None
