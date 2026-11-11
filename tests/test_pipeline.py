"""
The Streamlit pipeline (Data Scout -> Analyst -> Report Writer) runs end-to-end
through the real ADK Runner with scripted fake models: real tool calls, no
network, no API key.
"""

import hashlib

import agents
from agents.analyst import build_analyst
from agents.data_scout import build_data_scout
from agents.orchestrator import root_agent as orchestrator
from agents.pipeline import CHART_PLACEHOLDER, IMAGE_PREFIX, InsightForgePipeline
from agents.report_writer import build_report_writer
from agents.agent import root_agent as legacy_agent
from tests.conftest import ScriptedLlm, declared_tools, fn_call, text

# sha256 of each agent instruction. Orchestrator, Data Scout and the legacy
# agent are unchanged since commit ff58430 (before Phase 2). Analyst and
# Report Writer were changed once, by approval, in the QA audit fixes (no
# promises of statistics no tool computes; numbers only from tool outputs;
# decline out-of-scope questions). Any other prompt edit fails this test.
APPROVED_PROMPT_SHA256 = {
    "insightforge_orchestrator": "5b4849cee1e4a70a4a35ce1958d801beab313935cc3b7ad200dd130cd951677c",
    "data_scout": "205be2b99521bcf66ca1ea488c975ae75fe0838658dda509b02e4c094c7d758f",
    "analyst": "d7b92ae8e81940e677976f20ca8af3014da275f42120aa591b723b1f489c98c8",
    "report_writer": "eef7fbfc668bdf7cf4be8d4ed17c5850b70d7b9aee7fe687955adafacb502d62",
    "insightforge_v1": "27b530233c3ca684ea7ac2771a9d37596e93e5cf0dd6cc9dce89b553009c5635",
}


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _scripted_models(csv_path):
    return {
        "data_scout": ScriptedLlm(
            script=[fn_call("data_quality_report", file_path=csv_path), text("scout: profiled")],
            requests=[],
        ),
        "analyst": ScriptedLlm(
            script=[
                # the tool this route offers (B4: a chart only on the chart route)
                lambda req: fn_call("generate_chart", file_path=csv_path, x_column="Product",
                                    y_column="Revenue", chart_type="bar")
                if "generate_chart" in declared_tools(req)
                else fn_call("analyze_csv", file_path=csv_path),
                text("analyst: done"),
            ],
            requests=[],
        ),
        "report_writer": ScriptedLlm(script=[text("writer: summary")], requests=[]),
    }


def test_prompts_match_approved_versions():
    built = [build_data_scout(), build_analyst(), build_report_writer()]
    for a in [orchestrator, legacy_agent, *orchestrator.sub_agents, *built]:
        assert _sha(a.instruction) == APPROVED_PROMPT_SHA256[a.name], a.name


def test_adk_web_entry_point_unchanged():
    assert agents.root_agent is orchestrator
    assert [a.name for a in orchestrator.sub_agents] == ["data_scout", "analyst", "report_writer"]


def test_pipeline_runs_all_three_agents_with_real_tools(sample_csv):
    models = _scripted_models(sample_csv)
    pipe = InsightForgePipeline(models=models)

    result = pipe.run("s1", "Write an executive summary of revenue by product", sample_csv)

    assert result.agents_run == ["data_scout", "analyst", "report_writer"]
    assert result.tool_calls == [("data_scout", "data_quality_report"), ("analyst", "analyze_csv")]
    assert [a for a, _ in result.sections] == ["data_scout", "analyst", "report_writer"]
    assert "writer: summary" in result.text
    # The Data Scout's real tool output reached the model.
    assert "DATA QUALITY SCORE" in str(models["data_scout"].requests[-1].contents)


def test_chart_route_runs_the_real_chart_tool(sample_csv):
    models = _scripted_models(sample_csv)
    result = InsightForgePipeline(models=models).run(
        "s1", "Show revenue by product as a bar chart", sample_csv)
    assert result.tool_calls == [("data_scout", "data_quality_report"), ("analyst", "generate_chart")]
    # The real chart tool ran; the PNG went to the UI, not to the model.
    assert len(result.images) == 1 and result.images[0].startswith(b"\x89PNG")
    last_analyst_request = str(models["analyst"].requests[-1].contents)
    assert CHART_PLACEHOLDER in last_analyst_request
    assert IMAGE_PREFIX not in last_analyst_request


def test_sessions_are_isolated(sample_csv):
    pipe = InsightForgePipeline(models=_scripted_models(sample_csv))
    pipe.run("alice", "q1", sample_csv)
    pipe.ensure_session("bob")
    svc = pipe.session_service
    alice = svc.get_session_sync(app_name="insightforge", user_id="alice", session_id="alice")
    bob = svc.get_session_sync(app_name="insightforge", user_id="bob", session_id="bob")
    assert len(alice.events) > 0
    assert len(bob.events) == 0


def test_end_session_and_sweep(sample_csv):
    pipe = InsightForgePipeline(models=_scripted_models(sample_csv))
    pipe.ensure_session("a")
    pipe.ensure_session("b")
    pipe.end_session("a")
    assert not pipe.has_session("a")
    assert pipe.sweep_idle(-1) == 1  # everything is "idle" with a negative window
    assert not pipe.has_session("b")
    pipe.end_session("unknown")  # no error
