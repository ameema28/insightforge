"""A4: request timeout, one retry on transient model errors, labelled offline fallback."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
    INTERNAL_NOTE,
    REQUEST_TIMEOUT_MS,
    LoopSafeGemini,
    failure_note,
    is_model_failure,
    live_model,
    request_config,
)
from agents.pipeline import InsightForgePipeline, PipelineFailed, make_pipeline, run_with_fallback
from security.guardrails import GlobalLlmBudget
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
    assert "East has the highest total Revenue (1,600.00)." in msg["card"]["html"]
    st.cache_resource.clear()


def test_any_live_exception_falls_back_to_labelled_offline_answer(monkeypatch):
    """B2: a bug in live mode still gives the visitor an answer, never 'Error: ...'."""
    msg = _live_app(monkeypatch, RuntimeError("bug"))
    assert "Error" not in msg["content"]
    assert msg["content"].startswith(INTERNAL_NOTE)
    assert "East has the highest total Revenue (1,600.00)." in msg["card"]["html"]
    st.cache_resource.clear()


def test_run_with_fallback_offline_failure_raises_pipeline_failed(sample_csv):
    boom = _Raises(script=[], requests=[], error=KeyError("x"))
    off = InsightForgePipeline(models={"data_scout": boom, "analyst": boom, "report_writer": boom},
                               mode="offline")
    with pytest.raises(PipelineFailed):
        run_with_fallback(off, lambda: off, "s", "How many rows?", sample_csv)


def test_run_with_fallback_live_bug_uses_offline(sample_csv):
    boom = _Raises(script=[], requests=[], error=RuntimeError("Event loop is closed"))
    live = InsightForgePipeline(models={"data_scout": boom, "analyst": boom, "report_writer": boom},
                                mode="live")
    result, note = run_with_fallback(live, lambda: make_pipeline("offline"), "s",
                                     "Which region has the highest revenue?", sample_csv)
    assert note == INTERNAL_NOTE
    assert "East" in result.text


# --------------------------------------------------------------------------- #
# B1: the live client must survive a new event loop per question
# --------------------------------------------------------------------------- #
class _StubGemini(BaseHTTPRequestHandler):
    """Loopback stand-in for the Gemini REST API (keep-alive, like the real one)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        si = json.dumps(body.get("systemInstruction", ""))
        contents = body["contents"]
        start = max((i for i, c in enumerate(contents)
                     if any("(File:" in p.get("text", "") for p in c["parts"])), default=0)
        done = {p["functionResponse"]["name"] for c in contents[start:] for p in c["parts"]
                if "functionResponse" in p}  # tools already run for THIS question
        f = "sample_sales.csv"
        if "You are the Data Scout" in si and "data_quality_report" not in done:
            parts = [{"functionCall": {"name": "data_quality_report", "args": {"file_path": f}}}]
        elif "You are the Analyst" in si and "analyze_csv" not in done:
            # parallel calls, as Gemini makes them on the figures route
            parts = [{"functionCall": {"name": "analyze_csv", "args": {"file_path": f}}},
                     {"functionCall": {"name": "group_breakdown", "args": {
                         "file_path": f, "group_column": "Region", "measure_column": "Revenue"}}}]
        else:
            parts = [{"text": "Answer: stub reply"}]
        out = json.dumps({"candidates": [{"content": {"role": "model", "parts": parts},
                                          "finishReason": "STOP"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def stub_gemini(monkeypatch, allow_loopback):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-fake-key-not-real-0000000000")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubGemini)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


QUESTIONS = ["What is the data quality of this file?", "Which region has the highest revenue?",
             "Write an executive summary of this data", "Which region has the highest revenue?"]


def _stub_pipeline(cls, base_url):
    models = {n: cls(model="gemini-3.5-flash-lite", base_url=base_url)
              for n in ("data_scout", "analyst", "report_writer")}
    return InsightForgePipeline(models=models, mode="live", request_config=request_config(),
                                budget=GlobalLlmBudget(1000, 10_000))


def test_plain_gemini_fails_on_a_later_question_reproducing_b1(stub_gemini, sample_csv):
    """Root cause of B1: ADK caches one client (httpx pool) per model, and every
    question runs in a new event loop, so a pooled connection from the closed
    loop raises RuntimeError on the next question that reuses it."""
    pipe = _stub_pipeline(Gemini, stub_gemini)
    pipe.run("s", QUESTIONS[0], sample_csv)
    with pytest.raises(RuntimeError, match="Event loop is closed"):
        pipe.run("s", QUESTIONS[1], sample_csv)


def test_loop_safe_gemini_answers_every_question(stub_gemini, sample_csv):
    pipe = _stub_pipeline(LoopSafeGemini, stub_gemini)
    for q in QUESTIONS:
        result = pipe.run("s", q, sample_csv)
        assert result.sections and result.llm_calls >= 2
    tools = [t for _, t in result.tool_calls]
    assert {"analyze_csv", "group_breakdown"} <= set(tools)


def _unretrieved(caplog):
    return [r.getMessage() for r in caplog.records
            if "never retrieved" in r.getMessage() or "Event loop is closed" in r.getMessage()]


def test_old_client_is_closed_in_its_own_loop_no_unretrieved_task_exception(
        stub_gemini, sample_csv, caplog):
    """Item 0: the old client's async close used to run on the new loop and raise
    "Task exception was never retrieved ... Event loop is closed" in the logs."""
    import gc
    import logging

    pipe = _stub_pipeline(LoopSafeGemini, stub_gemini)
    with caplog.at_level(logging.DEBUG):
        finals = []
        for q in (QUESTIONS[0], QUESTIONS[1], QUESTIONS[0]):
            result = pipe.run("s", q, sample_csv)
            assert result.sections
            finals.append(result.sections[-1][1])
            gc.collect()
        gc.collect()
    assert finals[0] == finals[2]  # closing the client changes no answer
    assert _unretrieved(caplog) == []
    # the question's client was closed before its loop ended
    assert all(m._loop_client is None for m in pipe.models.values())


def test_close_client_is_safe_without_a_client_and_never_raises():
    m = LoopSafeGemini(model="gemini-3.5-flash-lite")
    asyncio.run(m.close_client())  # nothing built yet

    class Boom:
        async def aclose(self):
            raise RuntimeError("Event loop is closed")

    m._loop_client = (None, Boom())
    asyncio.run(m.close_client())  # swallowed
    assert m._loop_client is None


def test_live_models_are_loop_safe():
    assert all(isinstance(m, LoopSafeGemini) for m in models_mod.live_models().values())


def test_scripted_model_still_works_live(sample_csv):
    ok = ScriptedLlm(script=[text("Answer: fine")], requests=[])
    pipe = InsightForgePipeline(models={"data_scout": ok, "analyst": ok, "report_writer": ok},
                                mode="live")
    assert pipe.run("s", "How many duplicate rows are there?", sample_csv).sections
