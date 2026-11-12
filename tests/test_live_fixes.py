"""Live fixes (L1-L5) found in Amy's live retest: three questions in one
session, where the model answered later questions without calling a tool."""

from google.genai import types

from agents.pipeline import InsightForgePipeline
from tests.conftest import ScriptedLlm, fn_call, text
from ui_helpers import BACKSTOP_LABEL, worked_out_md

Q_QUALITY = "What is the data quality of this file?"
Q_FIGURES = "Which region has the highest amount?"
Q_SUMMARY = "Write an executive summary"
AMY_DRAFT = ("Answer: The data shows a total amount of 299,305.98, led by the East region "
             "and SSD product.")


def _texts(request) -> str:
    return " ".join(p.text or "" for c in request.contents or [] for p in c.parts or [])


def _mode(request):
    tc = request.config.tool_config if request.config else None
    return tc.function_calling_config.mode if tc and tc.function_calling_config else None


def _skipping_session(messy_csv):
    """Q1 calls its tool; on Q2 and Q3 every agent replies from 'memory'."""
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"),
                                text("Answer: quality is fine"),
                                text("Rows: 270 | Columns: 8 | Quality Score: 87.1/100"),
                                text("Rows: 270 | Columns: 8 | Quality Score: 87.1/100")],
                        requests=[])
    analyst = ScriptedLlm(script=[text("Answer: East leads with 72,407.91"),
                                  text("- amount total 299,305.98\n- East 72,407.91")],
                          requests=[])
    writer = ScriptedLlm(script=[text(AMY_DRAFT)], requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": writer}, mode="offline")
    runs = [pipe.run("s", q, messy_csv, "demo_messy_sales.csv")
            for q in (Q_QUALITY, Q_FIGURES, Q_SUMMARY)]
    return runs, scout, analyst, writer


# --------------------------------------------------------------------------- #
# L1: route tools run on every question; no earlier turns in the context
# --------------------------------------------------------------------------- #
def test_skipped_tools_still_run_and_the_evidence_is_present(messy_csv):
    (r1, r2, r3), *_ = _skipping_session(messy_csv)
    assert r1.backstops == []
    both = [{"agent": "data_scout", "tool": "data_quality_report"},
            {"agent": "analyst", "tool": "analyze_csv"}]
    assert r2.backstops == both and r3.backstops == both
    for r in (r2, r3):
        assert any("DATA QUALITY SCORE:" in e for e in r.evidence)
        assert any(e.startswith("DATA SCOUT REPORT\n") for e in r.evidence)


def test_backstop_log_and_trace_have_names_only(messy_csv):
    (_, r2, _), *_ = _skipping_session(messy_csv)
    steps = [s for s in r2.steps if s["event"] == "tool_backstop"]
    assert [(s["agent"], s["tool"]) for s in steps] == [("data_scout", "data_quality_report"),
                                                        ("analyst", "analyze_csv")]
    assert "East" not in str(steps) and "demo_messy" not in str(steps)
    how = worked_out_md(r2.route, r2.steps, r2.sections, r2.answer_check, r2.superseded)
    assert how.count(BACKSTOP_LABEL) == 2
    assert f"tool `analyze_csv` · {BACKSTOP_LABEL}" in how


def test_backstop_fills_the_writers_handoffs(messy_csv):
    _, _, _, writer = _skipping_session(messy_csv)
    si = writer.requests[0].config.system_instruction
    rendered = si if isinstance(si, str) else "".join(p.text or "" for p in si.parts)
    assert "87.1" in rendered and "East" in rendered


def test_no_earlier_question_reaches_the_model(messy_csv):
    _, scout, analyst, writer = _skipping_session(messy_csv)
    q3_scout, q3_analyst = scout.requests[-1], analyst.requests[-1]
    for req in (q3_scout, q3_analyst, writer.requests[0]):
        sent = _texts(req)
        assert Q_QUALITY not in sent and Q_FIGURES not in sent
        assert "quality is fine" not in sent and "East leads with" not in sent  # Q1/Q2 replies
    assert Q_SUMMARY in _texts(q3_scout)
    # the Analyst gets the question from its instruction
    si = q3_analyst.config.system_instruction
    rendered = si if isinstance(si, str) else "".join(p.text or "" for p in si.parts)
    assert f"The user's question: {Q_SUMMARY} (File: demo_messy_sales.csv)" in rendered


def test_function_calling_is_forced_on_the_first_call_only(messy_csv):
    _, scout, analyst, writer = _skipping_session(messy_csv)
    first, after_tool = scout.requests[0], scout.requests[1]
    assert _mode(first) == types.FunctionCallingConfigMode.ANY
    assert first.config.tool_config.function_calling_config.allowed_function_names == [
        "data_quality_report"]
    assert _mode(after_tool) is None  # the model may answer once it has a tool result
    assert _mode(analyst.requests[0]) == types.FunctionCallingConfigMode.ANY
    assert analyst.requests[0].config.tool_config.function_calling_config \
        .allowed_function_names == ["analyze_csv", "group_breakdown"]
    assert all(_mode(r) is None for r in writer.requests)  # the Writer has no tools


def test_offline_pipeline_never_needs_the_backstop(messy_csv):
    from agents.pipeline import make_pipeline

    pipe = make_pipeline("offline")
    for q in (Q_QUALITY, Q_FIGURES, "Show a chart of amount by region", Q_SUMMARY):
        r = pipe.run("s", q, messy_csv)
        assert r.backstops == [] and r.agents_run, q


def test_eval_rows_count_backstops():
    from types import SimpleNamespace

    from eval.score import _run_metrics, summarize

    rows = []
    for n in (0, 2, 1):
        row: dict = {}
        _run_metrics(row, SimpleNamespace(backstops=[{}] * n, sections=[], route={},
                                          answer_check={}, llm_calls=1), 0.01)
        rows.append(row)
    assert [r["backstop"] for r in rows] == [0, 2, 1]
    assert summarize(rows)["backstop_questions"] == 2
