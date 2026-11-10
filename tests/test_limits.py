"""Abuse limits (item 6 + amendment A1). Clocks are faked; nothing sleeps."""

from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from agents.pipeline import InsightForgePipeline, make_pipeline
from agents.settings import validate_limits
from security.guardrails import (
    BudgetExceeded,
    GlobalLlmBudget,
    RateLimiter,
    check_question_length,
    rate_limiter,
)
from tests.conftest import ScriptedLlm, text

APP = str(Path(__file__).parent.parent / "app.py")


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def test_question_length_limit():
    assert check_question_length("x" * 500, 500) == (True, "")
    ok, msg = check_question_length("x" * 501, 500)
    assert not ok and "under 500 characters" in msg


def test_default_per_session_limit_is_3_per_minute():
    assert rate_limiter.max_requests == 3 and rate_limiter.window_seconds == 60


def test_per_session_rate_limit_and_window():
    clock = Clock()
    rl = RateLimiter(max_requests=3, window_seconds=60, clock=clock)
    assert all(rl.check("s")[0] for _ in range(3))
    assert not rl.check("s")[0]
    assert rl.check("other")[0]  # separate bucket
    clock.t += 61
    assert rl.check("s")[0]


def test_rate_limiter_forgets_idle_sessions():
    clock = Clock()
    rl = RateLimiter(max_requests=3, window_seconds=60, clock=clock)
    for i in range(50):
        rl.check(f"s{i}")
    clock.t += 61
    rl.check("new")
    assert list(rl.requests) == ["new"]


def test_global_per_minute_budget_refuses_up_front():
    clock = Clock()
    budget = GlobalLlmBudget(per_minute=10, per_day=200, clock=clock)
    token = budget.reserve(8)
    budget.settle(token, 5)
    with pytest.raises(BudgetExceeded, match="busy"):
        budget.reserve(8)  # 5 used + 8 needed > 10
    clock.t += 61
    budget.reserve(8)


def test_global_per_day_budget():
    clock = Clock()
    budget = GlobalLlmBudget(per_minute=10, per_day=20, clock=clock)
    for _ in range(2):
        budget.settle(budget.reserve(8), 8)
        clock.t += 61
    with pytest.raises(BudgetExceeded, match="daily usage limit"):
        budget.reserve(8)  # 16 used + 8 > 20
    clock.t += 86400
    budget.reserve(8)


def test_refused_question_makes_no_model_call(sample_csv):
    llm = ScriptedLlm(script=[text("hi")], requests=[])
    budget = GlobalLlmBudget(per_minute=10, per_day=10)
    budget.reserve(10)  # spend everything
    pipe = InsightForgePipeline(
        models={"data_scout": llm, "analyst": llm, "report_writer": llm}, budget=budget
    )
    with pytest.raises(BudgetExceeded):
        pipe.run("s", "How many rows?", sample_csv)
    assert llm.calls == 0
    assert not pipe.has_session("s")


def test_budget_settles_to_actual_calls(sample_csv):
    pipe = make_pipeline("offline")
    result = pipe.run("s", "How many rows?", sample_csv)
    assert result.llm_calls == 5  # Scout 2 + Analyst 2 + Writer 1
    assert pipe.budget.used_last_minute() == 5


def test_startup_validation(monkeypatch):
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_MIN", "10")
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_DAY", "200")
    monkeypatch.setenv("MAX_LLM_CALLS_PER_QUESTION", "11")
    with pytest.raises(ValueError, match="MAX_LLM_CALLS_PER_QUESTION"):
        validate_limits()
    with pytest.raises(ValueError):
        make_pipeline("offline")
    monkeypatch.setenv("MAX_LLM_CALLS_PER_QUESTION", "8")
    validate_limits()
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_DAY", "5")
    with pytest.raises(ValueError, match="GLOBAL_LLM_CALLS_PER_DAY"):
        validate_limits()


def test_defaults_are_consistent(monkeypatch):
    for v in ("GLOBAL_LLM_CALLS_PER_MIN", "GLOBAL_LLM_CALLS_PER_DAY", "MAX_LLM_CALLS_PER_QUESTION"):
        monkeypatch.delenv(v, raising=False)
    validate_limits()


def _ask(at, q):
    at.chat_input[0].set_value(q).run()
    assert not at.exception
    return "\n".join(m.value for m in at.markdown)


def test_app_refuses_long_question_and_spent_budget(monkeypatch):
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_MIN", "8")
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_DAY", "8")
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()

    md = _ask(at, "x" * 501)
    assert "under 500 characters" in md and "**Data Scout**" not in md

    md = _ask(at, "How many rows?")
    assert "**Data Scout**" in md
    md = _ask(at, "How many columns?")
    assert "daily usage limit" in md
    assert md.count("**Data Scout**") == 1  # second question never started
    st.cache_resource.clear()
