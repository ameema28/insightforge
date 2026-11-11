"""A2 structured handoffs through ADK session state, and M8 (no server paths)."""

import hashlib
import shutil

import pytest
from google.adk.tools.function_tool import FunctionTool

from agents.handoff import ANALYST_HEADER, SCOUT_HEADER, roles_from_handoff
from agents.pipeline import (
    APP_NAME,
    CHART_PLACEHOLDER,
    QUESTION_STATE_KEYS,
    InsightForgePipeline,
    build_pipeline,
    make_pipeline,
)
from agents.pipeline_prompts import PIPELINE_SUFFIX
from agents.tools import analyze_csv, data_quality_report, generate_chart, group_breakdown
from tests.conftest import ScriptedLlm, fn_call, text

# sha256 of each pipeline instruction suffix (agents/pipeline_prompts.py).
# The static prompts are pinned separately in test_pipeline.py.
APPROVED_SUFFIX_SHA256 = {
    "data_scout": "02b0937f86b1a053e7881fcd805acc115fac40c42250465e0398ca779d819a13",
    "analyst": "8433ebe5348afe527fdfff034cea3d2f8e794fa848ad8e61ac330b2886b19e45",
    "report_writer": "7afba20e057a254224ff648837bf3eb0f85cc1459c11074d15ff140dfcd1f881",
}


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def test_pipeline_suffixes_are_pinned():
    assert {k: _sha(v) for k, v in PIPELINE_SUFFIX.items()} == APPROVED_SUFFIX_SHA256


def test_pipeline_agents_get_static_prompt_plus_suffix():
    from agents import analyst, data_scout, report_writer

    flow = build_pipeline()
    by_name = {a.name: a for a in flow.sub_agents}
    for mod, name in [(data_scout, "data_scout"), (analyst, "analyst"),
                      (report_writer, "report_writer")]:
        assert by_name[name].instruction == mod.INSTRUCTION + PIPELINE_SUFFIX[name]
    assert by_name["report_writer"].include_contents == "none"
    assert "group_breakdown" in [t.__name__ for t in by_name["analyst"].tools]


@pytest.mark.parametrize("tool", [data_quality_report, analyze_csv, group_breakdown,
                                  generate_chart])
def test_tool_context_is_hidden_from_the_model(tool):
    decl = FunctionTool(tool)._get_declaration()
    props = set((decl.parameters_json_schema or {}).get("properties", {})) or set(
        (decl.parameters.properties or {}) if decl.parameters else {})
    assert "tool_context" not in props and "file_path" in props


def _state(pipe, sid):
    return pipe.session_service.get_session_sync(
        app_name=APP_NAME, user_id=sid, session_id=sid).state


def test_summary_route_writes_every_handoff_key(messy_csv):
    pipe = make_pipeline("offline")
    pipe.run("s", "Write an executive summary of this data", messy_csv)
    st = _state(pipe, "s")
    assert set(QUESTION_STATE_KEYS) <= set(st)
    assert st["scout_result"]["quality_score"] == 87.1
    assert st["scout_result"]["roles"]["value_column"] == "amount"
    assert st["analyst_result"]["value_column"] == "amount"
    assert st["scout_handoff"].startswith(SCOUT_HEADER)
    assert st["analyst_handoff"].startswith(ANALYST_HEADER)
    assert len(st["evidence"]) == 2  # data_quality_report + analyze_csv outputs
    assert roles_from_handoff(st["scout_handoff"])["groups"][0] == "region"


def test_state_is_reset_between_questions(sample_csv):
    pipe = make_pipeline("offline")
    pipe.run("s", "Show revenue by region as a chart", sample_csv)
    assert _state(pipe, "s")["analyst_result"]["chart"]["x"] == "Region"
    pipe.run("s", "How many duplicate rows are there?", sample_csv)
    st = _state(pipe, "s")
    assert st["analyst_result"] is None and st["analyst_handoff"] is None
    assert st["route"]["intent"] == "quality"


def _live_like_models():
    """Scripted models that read only what the pipeline gives them."""
    def file_in(req):
        return req.contents[0].parts[0].text.split("(File:")[1].rsplit(")", 1)[0].strip()

    return {
        "data_scout": ScriptedLlm(script=[
            lambda r: fn_call("data_quality_report", file_path=file_in(r)), text("scout ok")],
            requests=[]),
        "analyst": ScriptedLlm(script=[
            # a model trying another file is ignored: tools read the session's file only
            lambda r: fn_call("analyze_csv", file_path="/etc/passwd"), text("analyst ok")],
            requests=[]),
        "report_writer": ScriptedLlm(script=[text("Answer: writer ok")], requests=[]),
    }


def test_writer_reads_state_not_raw_tool_results(sample_csv):
    models = _live_like_models()
    pipe = InsightForgePipeline(models=models)
    result = pipe.run("s", "Write an executive summary", sample_csv)
    assert result.agents_run == ["data_scout", "analyst", "report_writer"]
    req = models["report_writer"].requests[-1]
    contents = str(req.contents)
    instruction = str(req.config.system_instruction)
    assert "tool returned result" not in contents  # no foreign tool reprs
    assert "The user's question: Write an executive summary" in instruction
    assert SCOUT_HEADER in instruction and ANALYST_HEADER in instruction
    assert "Top Region by total Revenue" not in contents  # raw analyze_csv text not copied in
    analyst_instruction = str(models["analyst"].requests[0].config.system_instruction)
    assert SCOUT_HEADER in analyst_instruction  # the Analyst reads the Scout's findings


def test_no_server_path_reaches_models_outputs_or_logs(tmp_path, sample_csv, caplog):
    import logging

    from agents.tracing import JsonLineFormatter

    secret = tmp_path / "secret_dir_xyz" / "3f9a0c.csv"
    secret.parent.mkdir()
    shutil.copy(sample_csv, secret)
    models = _live_like_models()
    pipe = InsightForgePipeline(models=models)
    caplog.set_level(logging.DEBUG)
    result = pipe.run("s", "Write an executive summary", str(secret), file_name="sales.csv")
    seen = "".join(str(r.contents) + str(r.config.system_instruction)
                   for m in models.values() for r in m.requests)
    shown = result.text + str(result.steps) + "".join(
        JsonLineFormatter().format(r) + r.getMessage() for r in caplog.records)
    for blob in (seen, shown):
        assert "secret_dir_xyz" not in blob and str(tmp_path) not in blob
        assert "3f9a0c" not in blob
    assert "sales.csv" in seen
    # the Analyst asked for /etc/passwd; the tool read the session's own file instead
    assert "Rows: 10" in str(models["analyst"].requests[-1].contents)
    assert "root:" not in seen


def test_chart_result_tells_the_model_the_plotted_values(messy_csv):
    models = {
        "data_scout": ScriptedLlm(script=[fn_call("data_quality_report", file_path="x"),
                                          text("scout")], requests=[]),
        "analyst": ScriptedLlm(script=[fn_call("generate_chart", file_path="x", x_column="region",
                                               y_column="amount"), text("analyst")], requests=[]),
        "report_writer": ScriptedLlm(script=[text("w")], requests=[]),
    }
    pipe = InsightForgePipeline(models=models)
    result = pipe.run("s", "Show amount by region as a bar chart", messy_csv)
    sent = str(models["analyst"].requests[-1].contents)
    assert CHART_PLACEHOLDER in sent and "Plotted values (total amount by region" in sent
    assert len(result.images) == 1
