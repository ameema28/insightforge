"""A4: request timeout, one retry on transient model errors, labelled offline fallback."""

import asyncio
from pathlib import Path

import pytest
import streamlit as st
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.models.google_llm import Gemini
from google.genai import errors
from streamlit.testing.v1 import AppTest

import agents.models as models_mod
import agents.pipeline as pipeline_mod
from agents.models import (
    REQUEST_TIMEOUT_MS,
    failure_note,
    is_model_failure,
    live_model,
    request_config,
)
from agents.pipeline import InsightForgePipeline, make_pipeline
from tests.conftest import ScriptedLlm, text

APP = str(Path(__file__).parent.parent / "app.py")


def _server_error(code=503):
    return errors.ServerError(code, {"error": {"code": code, "message": "overloaded",
                                               "status": "UNAVAILABLE"}})


def test_live_model_retries_once_on_5xx_only():
    m = live_model()
    assert isinstance(m, Gemini)
    assert m.retry_options.attempts == 2  # original request + one retry
    assert set(m.retry_options.http_status_codes) == {500, 502, 503, 504}
    assert 429 not in m.retry_options.http_status_codes


def test_live_pipeline_agents_get_retrying_models_and_a_timeout():
    pipe = make_pipeline("live")
    for agent in pipe.agent.sub_agents:
        assert isinstance(agent.model, Gemini) and agent.model.model == "gemini-3.5-flash-lite"
        assert agent.generate_content_config.http_options.timeout == REQUEST_TIMEOUT_MS
    assert request_config().http_options.timeout == 30_000


def test_adk_web_orchestrator_keeps_its_model_string():
    from agents import root_agent

    assert root_agent.model == "gemini-3.5-flash-lite"


@pytest.mark.parametrize("error,expected", [
    (_server_error(), True),
    (errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "X"}}), True),
    (asyncio.TimeoutError(), True),
    (ConnectionError("down"), True),
    (LlmCallsLimitExceededError("too many"), True),
    (RuntimeError("bug"), False),
    (KeyError("x"), False),
])
def test_is_model_failure(error, expected):
    assert is_model_failure(error) is expected


def test_failure_notes_are_labelled_offline():
    quota = errors.ClientError(429, {"error": {"code": 429, "message": "q", "status": "X"}})
    assert "hit its quota" in failure_note(quota)
    assert "took too long" in failure_note(asyncio.TimeoutError())
    assert "didn't respond (ServerError)" in failure_note(_server_error())
    assert all("**offline demo mode**" in failure_note(e) for e in (quota, _server_error()))


class _Raises(ScriptedLlm):
    error: object = None

    async def generate_content_async(self, llm_request, stream=False):
        raise self.error
        yield  # pragma: no cover


class _Slow(ScriptedLlm):
    async def generate_content_async(self, llm_request, stream=False):
        await asyncio.sleep(2)
        yield  # pragma: no cover


def test_whole_question_time_cap(sample_csv, monkeypatch):
    monkeypatch.setattr(models_mod, "RUN_TIMEOUT_S", 0.2)
    slow = _Slow(script=[], requests=[])
    pipe = InsightForgePipeline(models={"data_scout": slow, "analyst": slow, "report_writer": slow},
                                mode="live")
    with pytest.raises(asyncio.TimeoutError):
        pipe.run("s", "How many rows?", sample_csv)


def _live_app(monkeypatch, error):
    real = pipeline_mod.InsightForgePipeline

    def factory(*args, **kwargs):
        if kwargs.get("mode") == "live":
            boom = _Raises(script=[], requests=[], error=error)
            kwargs["models"] = {"data_scout": boom, "analyst": boom, "report_writer": boom}
        return real(*args, **kwargs)

    monkeypatch.setenv("GOOGLE_API_KEY", "test-fake-key-not-real-0000000000")
    monkeypatch.setattr(pipeline_mod, "InsightForgePipeline", factory)
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()
    at.chat_input[0].set_value("Which region has the highest revenue?").run()
    assert not at.exception
    return at.session_state["messages"][-1]


def test_server_error_falls_back_to_labelled_offline_answer(monkeypatch):
    msg = _live_app(monkeypatch, _server_error())
    assert "The live model didn't respond (ServerError)" in msg["content"]
    assert "**offline demo mode**" in msg["content"]
    assert "East has the highest total Revenue (1,600)." in msg["card"]["html"]
    st.cache_resource.clear()


def test_a_bug_is_not_hidden_by_the_fallback(monkeypatch):
    msg = _live_app(monkeypatch, RuntimeError("bug"))
    assert msg["content"] == "Error: the pipeline failed (RuntimeError)."
    st.cache_resource.clear()


def test_scripted_model_still_works_live(sample_csv):
    ok = ScriptedLlm(script=[text("Answer: fine")], requests=[])
    pipe = InsightForgePipeline(models={"data_scout": ok, "analyst": ok, "report_writer": ok},
                                mode="live")
    assert pipe.run("s", "How many duplicate rows are there?", sample_csv).sections
