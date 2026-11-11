"""Structured step logging (item 5)."""

import json
import logging

import pytest

from agents.pipeline import InsightForgePipeline, make_pipeline
from agents.tracing import LOGGER_NAME, STEP_FIELDS, JsonLineFormatter
from tests.conftest import ScriptedLlm, text


def _step_lines(caplog):
    fmt = JsonLineFormatter()
    return [json.loads(fmt.format(r)) for r in caplog.records if r.name == LOGGER_NAME]


def test_one_json_line_per_step_with_exact_fields(caplog, sample_csv):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    result = make_pipeline("offline").run("sess-abc", "Show revenue by product as a chart", sample_csv)
    lines = _step_lines(caplog)
    assert lines == result.steps
    assert all(tuple(line) == STEP_FIELDS for line in lines)

    events = [(s["event"], s["agent"], s["tool"]) for s in lines]
    # chart route: 1 route step, Scout + Analyst + the flow agent itself,
    # 4 model calls (2 each), 2 tool calls.
    assert [s["route"] for s in lines if s["event"] == "route"] == ["chart"]
    assert sum(e == "agent" for e, _, _ in events) == 3
    assert sum(e == "model" for e, _, _ in events) == 4
    assert ("tool", "data_scout", "data_quality_report") in events
    assert ("tool", "analyst", "generate_chart") in events
    assert [s["status"] for s in lines if s["event"] == "verify"] == ["verified"]
    assert all(s["status"] == "ok" and s["error_type"] is None
               for s in lines if s["event"] != "verify")
    assert all(isinstance(s["duration_ms"], int) and s["duration_ms"] >= 0 for s in lines)
    assert {s["mode"] for s in lines} == {"offline"}
    assert {s["session"] for s in lines} == {lines[0]["session"]}
    assert lines[0]["session"] != "sess-abc" and len(lines[0]["session"]) == 12


def test_never_logs_keys_prompts_paths_or_rows(caplog, tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "CANARY_KEY_789")
    data = tmp_path / "canary.csv"
    data.write_text("name,amount\nCANARY_ROW_123,5\nother,7\n", encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    make_pipeline("offline").run("s", "data quality please CANARY_PROMPT_456", str(data))
    everything = "\n".join(
        JsonLineFormatter().format(r) + r.getMessage() for r in caplog.records
    )
    for canary in ("CANARY_KEY_789", "CANARY_ROW_123", "CANARY_PROMPT_456", "canary.csv"):
        assert canary not in everything


def test_tool_error_prefix_maps_to_error_status(caplog, tmp_path, monkeypatch):
    outside = tmp_path / "x.csv"
    outside.write_text("a\n1\n")
    monkeypatch.setenv("INSIGHTFORGE_DATA_ROOTS", str(tmp_path / "elsewhere"))
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    make_pipeline("offline").run("s", "How many rows?", str(outside))
    tool_steps = [s for s in _step_lines(caplog) if s["event"] == "tool"]
    assert tool_steps and all(s["status"] == "error" for s in tool_steps)
    assert {s["error_type"] for s in tool_steps} == {"SECURITY_ERROR"}


class _Boom(ScriptedLlm):
    async def generate_content_async(self, llm_request, stream=False):
        raise RuntimeError("model down")
        yield  # pragma: no cover


def test_model_exception_is_logged_with_type(caplog, sample_csv):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    ok = ScriptedLlm(script=[text("fine")], requests=[])
    pipe = InsightForgePipeline(models={"data_scout": _Boom(script=[], requests=[]),
                                        "analyst": ok, "report_writer": ok})
    with pytest.raises(RuntimeError):
        pipe.run("s", "How many rows?", sample_csv)
    model_steps = [s for s in _step_lines(caplog) if s["event"] == "model"]
    assert model_steps[0]["status"] == "error"
    assert model_steps[0]["error_type"] == "RuntimeError"


def test_formatter_handles_plain_messages():
    rec = logging.LogRecord(LOGGER_NAME, logging.INFO, __file__, 1, "hello", None, None)
    assert json.loads(JsonLineFormatter().format(rec)) == {"message": "hello"}
