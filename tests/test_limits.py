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
from tests.conftest import ScriptedLlm, fn_call, text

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


def test_default_per_session_limit_follows_the_mode():
    # E5: 10/min offline (tests run with no key), 3/min live
    from agents.settings import rate_limit_per_min

    assert rate_limiter.max_requests == rate_limit_per_min() and rate_limiter.window_seconds == 60
    assert rate_limit_per_min("live") == 3 and rate_limit_per_min("offline") == 10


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


def _scripted_models():
    def file_in(req):
        # the user message, or (an agent after another agent) its instruction
        from agents.offline_llm import _current_turn

        return _current_turn(req)[1]

    return {
        "data_scout": ScriptedLlm(script=[
            lambda r: fn_call("data_quality_report", file_path=file_in(r)), text("scout")],
            requests=[]),
        "analyst": ScriptedLlm(script=[
            lambda r: fn_call("analyze_csv", file_path=file_in(r)), text("analyst")], requests=[]),
        "report_writer": ScriptedLlm(script=[text("writer")], requests=[]),
    }


def test_live_budget_settles_to_actual_calls(sample_csv):
    pipe = InsightForgePipeline(models=_scripted_models(), mode="live")
    result = pipe.run("s", "How many rows?", sample_csv)
    assert result.llm_calls == 4  # stats route: Scout 2 + Analyst 2 (no Writer)
    assert pipe.budget.used_last_minute() == 4


def test_offline_uses_no_global_budget(sample_csv):
    budget = GlobalLlmBudget(per_minute=10, per_day=10)
    pipe = make_pipeline("offline", budget=budget)
    for _ in range(3):
        assert pipe.run("s", "How many rows?", sample_csv).llm_calls == 4
    assert budget.used_last_minute() == 0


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


def _real_defaults(monkeypatch):
    for v in ("GLOBAL_LLM_CALLS_PER_MIN", "GLOBAL_LLM_CALLS_PER_DAY",
              "MAX_LLM_CALLS_PER_QUESTION", "RATE_LIMIT_PER_MIN"):
        monkeypatch.delenv(v, raising=False)


def test_fresh_app_offline_answers_three_questions_in_a_row(monkeypatch):
    """Regression: offline mode used to spend the shared model-call budget, so
    the 2nd question on a fresh container was refused as 'busy'."""
    _real_defaults(monkeypatch)
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_demo_messy_sales.csv").click().run()
    for q in ("What is the data quality of this file?",
              "Show amount by product as a bar chart", "How many rows?"):
        md = _ask(at, q)
    assert md.count("**Data Scout**") == 3
    # no "busy" refusal ("shared limit of N model calls per minute") for any of them
    assert "busy" not in md and "model calls per minute" not in md
    assert md.count("**Answer:**") == 0 and md.count('class="if-card"') == 3
    assert len(at.get("imgs")) == 1
    # offline mode allows 10 per minute (E5), so a 4th question is answered
    md = _ask(at, "How many columns?")
    assert "questions in the last minute" not in md and md.count("**Data Scout**") == 4
    st.cache_resource.clear()


def _live_scripted(monkeypatch):
    """Live mode with scripted models (no network, no real key)."""
    import agents.pipeline as pipeline_mod

    real = pipeline_mod.InsightForgePipeline

    def factory(*args, **kwargs):
        if kwargs.get("mode") == "live":
            kwargs["models"] = _scripted_models()
        return real(*args, **kwargs)

    monkeypatch.setenv("GOOGLE_API_KEY", "test-fake-key-not-real-0000000000")
    monkeypatch.setattr(pipeline_mod, "InsightForgePipeline", factory)


def _last_answer(at) -> str:
    return [m for m in at.session_state["messages"] if m["role"] == "assistant"][-1]["content"]


@pytest.mark.parametrize("per_min,per_day,which", [("8", "8", "daily"),
                                                    ("8", "200", "per-minute")])
def test_app_live_budget_spent_falls_back_to_offline(monkeypatch, per_min, per_day, which):
    _live_scripted(monkeypatch)
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_MIN", per_min)
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_DAY", per_day)
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert at.sidebar.success  # live mode
    at.button(key="sample_sample_sales.csv").click().run()

    md = _ask(at, "x" * 501)
    assert "under 500 characters" in md and "**Data Scout**" not in md

    _ask(at, "How many rows?")
    first = _last_answer(at)
    assert "analyst" in first and "offline demo mode" not in first  # live (scripted)

    _ask(at, "How many columns?")
    second = _last_answer(at)
    assert f"shared {which} limit has been reached" in second
    assert "**offline demo mode**" in second
    assert "**Answer:** The file has 5 columns." in second  # offline answer-first reply
    assert "busy right now" not in second and "Please try again" not in second
    st.cache_resource.clear()
