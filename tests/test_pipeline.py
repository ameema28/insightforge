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
from tests.conftest import ScriptedLlm, fn_call, text

# sha256 of each agent instruction at commit ff58430 (before Phase 2).
ORIGINAL_PROMPT_SHA256 = {
    "insightforge_orchestrator": "5b4849cee1e4a70a4a35ce1958d801beab313935cc3b7ad200dd130cd951677c",
    "data_scout": "205be2b99521bcf66ca1ea488c975ae75fe0838658dda509b02e4c094c7d758f",
    "analyst": "da1488f2075783e0d53d4d95fc7a3345ae044ebe2dc014c9e10ebad62dfe8db6",
    "report_writer": "1d647a65f77284ddefefe2493df09ba7b3502f14b4e6c4a6349f79c075758bb2",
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
                fn_call("generate_chart", file_path=csv_path, x_column="Product",
                        y_column="Revenue", chart_type="bar"),
                text("analyst: chart made"),
            ],
            requests=[],
        ),
        "report_writer": ScriptedLlm(script=[text("writer: summary")], requests=[]),
    }


def test_prompts_are_byte_identical_to_before_phase2():
    built = [build_data_scout(), build_analyst(), build_report_writer()]
    for a in [orchestrator, legacy_agent, *orchestrator.sub_agents, *built]:
        assert _sha(a.instruction) == ORIGINAL_PROMPT_SHA256[a.name], a.name


def test_adk_web_entry_point_unchanged():
    assert agents.root_agent is orchestrator
    assert [a.name for a in orchestrator.sub_agents] == ["data_scout", "analyst", "report_writer"]


def test_pipeline_runs_all_three_agents_with_real_tools(sample_csv):
    models = _scripted_models(sample_csv)
    pipe = InsightForgePipeline(models=models)

    result = pipe.run("s1", "Show revenue by product", sample_csv)

    assert result.agents_run == ["data_scout", "analyst", "report_writer"]
    assert result.tool_calls == [("data_scout", "data_quality_report"), ("analyst", "generate_chart")]
    assert [a for a, _ in result.sections] == ["data_scout", "analyst", "report_writer"]
    assert "writer: summary" in result.text
    # The real chart tool ran; the PNG went to the UI, not to the model.
    assert len(result.images) == 1 and result.images[0].startswith(b"\x89PNG")
    last_analyst_request = str(models["analyst"].requests[-1].contents)
    assert CHART_PLACEHOLDER in last_analyst_request
    assert IMAGE_PREFIX not in last_analyst_request
    # The Data Scout's real tool output reached the model.
    assert "DATA QUALITY SCORE" in str(models["data_scout"].requests[-1].contents)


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
