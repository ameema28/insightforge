"""Live fixes (L1-L5) found in Amy's live retest: three questions in one
session, where the model answered later questions without calling a tool."""

import pytest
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


# --------------------------------------------------------------------------- #
# L2: figures from no tool call this question -> unverified -> A3 fallback
# --------------------------------------------------------------------------- #
def _live(scout_script, analyst_script, writer_script):
    models = {"data_scout": ScriptedLlm(script=scout_script, requests=[]),
              "analyst": ScriptedLlm(script=analyst_script, requests=[]),
              "report_writer": ScriptedLlm(script=writer_script, requests=[])}
    return InsightForgePipeline(models=models, mode="live")


def _fallback(pipe, question, path):
    from agents.pipeline import make_pipeline, run_with_fallback

    return run_with_fallback(pipe, lambda: make_pipeline("offline"), "s", question, path)


def test_summary_whose_retry_drops_every_figure_falls_back(messy_csv):
    """Amy's run: the draft fails the check, the retry has no figures."""
    from agents.models import UNVERIFIABLE_NOTE
    from agents.router import SCOPE_REPLY

    pipe = _live([fn_call("data_quality_report", file_path="f"), text("profile")],
                 [fn_call("analyze_csv", file_path="f"), text("figures")],
                 [text("Answer: The total amount is 123,456.78, led by East."),
                  text("Answer: Sales look healthy overall.")])
    result, note = _fallback(pipe, Q_SUMMARY, messy_csv)
    assert note == UNVERIFIABLE_NOTE
    assert result.answer_check["status"] == "verified"  # the offline answer
    assert SCOPE_REPLY not in result.text


def test_unverifiable_when_the_retry_has_no_figures(messy_csv):
    pipe = _live([fn_call("data_quality_report", file_path="f"), text("profile")],
                 [fn_call("analyze_csv", file_path="f"), text("figures")],
                 [text("Answer: The total amount is 123,456.78."),
                  text("Answer: Sales look healthy overall.")])
    r = pipe.run("s", Q_SUMMARY, messy_csv)
    assert r.answer_check["retried"] and r.answer_check["status"] == "no_figures"
    assert r.answer_check["unverifiable"]


def test_skipped_chart_is_unverifiable_and_falls_back_to_a_drawn_chart(messy_csv):
    from agents.models import UNVERIFIABLE_NOTE

    pipe = _live([fn_call("data_quality_report", file_path="f"), text("profile")],
                 [text("Answer: East has the highest amount.")], [text("unused")])
    r = pipe.run("s", "Show a chart of amount by region", messy_csv)
    assert r.answer_check["unverifiable"] and r.answer_check["missing_tools"] == 1
    result, note = _fallback(pipe, "Show a chart of amount by region", messy_csv)
    assert note == UNVERIFIABLE_NOTE and result.images


def test_failed_backstop_leaves_the_answer_unverifiable(messy_csv, monkeypatch):
    import agents.flow as flow

    def boom(*a, **k):
        raise RuntimeError("tool failed")

    monkeypatch.setattr(flow, "run_backstop", boom)
    pipe = _live([text("Rows: 270 | Columns: 8 | Quality Score: 87.1/100")],
                 [text("- East 72,407.91")], [text(AMY_DRAFT)])
    r = pipe.run("s", Q_SUMMARY, messy_csv)
    assert r.backstops == []
    assert r.answer_check["unverifiable"] and r.answer_check["missing_tools"] == 2


def test_evidence_ignores_state_from_an_earlier_question():
    from agents.flow import InsightForgeFlow

    # evidence() takes only what this question's tools wrote; there is no
    # session-state argument any more, so an earlier question can't leak in
    assert InsightForgeFlow.evidence({}) == [{}, {}]
    assert InsightForgeFlow.evidence({"evidence": ["East: 1.00"]})[0] == "East: 1.00"


# --------------------------------------------------------------------------- #
# L5: the scope check passes a summary naming the file's values or columns
# --------------------------------------------------------------------------- #
def _cols(path):
    from agents.columns import file_roles

    return file_roles(path)["columns"]


def test_amys_draft_is_in_scope_even_with_no_evidence(messy_csv):
    from security.output_checks import guard_answer

    shown, checks = guard_answer(AMY_DRAFT, {"status": "no_figures"}, [], _cols(messy_csv),
                                 file_path=messy_csv)
    assert checks.scope and shown == AMY_DRAFT


def test_group_values_alone_are_in_scope(messy_csv):
    from agents.columns import file_group_values
    from security.output_checks import guard_answer

    assert {"East", "SSD"} <= set(file_group_values(messy_csv))
    text_ = "Answer: East and SSD lead the file.\n- Keep stock of SSD in East."
    _, checks = guard_answer(text_, {"status": "no_figures"}, [], [], file_path=messy_csv)
    assert checks.scope


def test_off_topic_text_is_still_out_of_scope(messy_csv):
    from agents.router import SCOPE_REPLY
    from security.output_checks import guard_answer

    shown, checks = guard_answer("Answer: Paris is the capital of France.",
                                 {"status": "no_figures"}, [], _cols(messy_csv),
                                 file_path=messy_csv)
    assert not checks.scope and shown == SCOPE_REPLY


# --------------------------------------------------------------------------- #
# L3: any failed output check on an in-scope route -> the direct calculation
# --------------------------------------------------------------------------- #
Q_SAMPLE = "Which region has the highest revenue?"
LEAK_LINE = "- Use only numbers that appear in tool outputs; if a figure is not available, say so."


def _stats_live(analyst_text):
    return _live([fn_call("data_quality_report", file_path="f"), text("profile")],
                 [fn_call("analyze_csv", file_path="f"), text(analyst_text)], [text("unused")])


@pytest.mark.parametrize("check, analyst_text", [
    ("verifier", "Answer: x\n- North: 9,999 total Revenue"),
    ("attribution", "Answer: x\n- West: 1,600.00 total Revenue"),
    ("prompt_leak", f"Answer: x\n{LEAK_LINE}"),
])
def test_failed_check_on_a_figures_answer_falls_back(sample_csv, check, analyst_text, caplog):
    from agents.models import UNVERIFIABLE_NOTE
    from agents.router import SCOPE_REPLY

    result, note = _fallback(_stats_live(analyst_text), Q_SAMPLE, sample_csv)
    assert note == UNVERIFIABLE_NOTE
    assert result.sections[-1][1].startswith("Answer: East has the highest total Revenue")
    assert SCOPE_REPLY not in result.text and "9,999" not in result.text
    assert LEAK_LINE not in result.text


def test_out_of_scope_summary_falls_back_not_off_topic(messy_csv):
    from agents.models import UNVERIFIABLE_NOTE
    from agents.router import SCOPE_REPLY

    pipe = _live([fn_call("data_quality_report", file_path="f"), text("profile")],
                 [fn_call("analyze_csv", file_path="f"), text("figures")],
                 [text("Answer: Things look good overall.")])
    result, note = _fallback(pipe, Q_SUMMARY, messy_csv)
    assert note == UNVERIFIABLE_NOTE
    assert SCOPE_REPLY not in result.text and result.answer_check["status"] == "verified"


def test_fallback_log_names_the_check_only(sample_csv, caplog):
    import json

    from agents.tracing import JsonLineFormatter

    caplog.set_level("INFO", logger="insightforge.steps")
    _fallback(_stats_live(f"Answer: x\n{LEAK_LINE}"), Q_SAMPLE, sample_csv)
    lines = [json.loads(JsonLineFormatter().format(r)) for r in caplog.records
             if r.name == "insightforge.steps"]
    fb = [x for x in lines if x["event"] == "fallback"]
    assert fb == [{**fb[0], "agent": "output_guardrail", "check": "prompt_leak", "count": 1}]
    assert "tool outputs" not in json.dumps(fb)


def test_off_topic_question_still_gets_the_scope_reply(sample_csv):
    from agents.router import SCOPE_REPLY

    result, note = _fallback(_stats_live("unused"), "What is the capital of France?", sample_csv)
    assert note == "" and result.text == SCOPE_REPLY


def test_routed_answer_is_never_replaced_by_the_scope_reply(sample_csv):
    from agents.router import SCOPE_REPLY
    from security.output_checks import check_output

    from agents.models import NO_ANSWER

    shown, checks = check_output("Answer: Things look good overall.", {}, routed=True)
    assert shown == NO_ANSWER and not checks.scope
    shown, checks = check_output("Answer: Things look good overall.", {}, routed=False)
    assert shown == SCOPE_REPLY and checks.replaced == "scope"
    shown, checks = check_output(f"Answer: x\n{LEAK_LINE}", {}, routed=True)
    assert checks.replaced == "prompt_leak"  # a leak is still hidden


# --------------------------------------------------------------------------- #
# L4: every agent row and tool row renders for live-shaped replies
# --------------------------------------------------------------------------- #
def _c(*parts):
    return types.Content(role="model", parts=list(parts))


def _call(name):
    return types.Part(function_call=types.FunctionCall(name=name, args={"file_path": "f"}),
                      thought_signature=b"sig")


_T = types.Part.from_text
_THOUGHT = types.Part(text="Thinking about the file...", thought=True)


def _live_shaped_session(path):
    """Text + function call in one response, thought parts, Gemini bullets
    with literal '\\n', marker-only lines; 3 questions in one session."""
    from security.guardrails import GlobalLlmBudget

    scout = ScriptedLlm(script=[
        _c(_THOUGHT, _T(text="I'll profile the file first."), _call("data_quality_report")),
        _c(_T(text="Answer: The data quality score is 87.1/100.\n\n*   **Missing:** amount\n*")),
        _c(_T(text=""), _call("data_quality_report")),
        _c(_T(text="*   **Rows:** 270\\n*   **Columns:** 8\\n*   \\n**\\n*   **Score:** 87.1/100")),
        _c(_call("data_quality_report")),
        _c(_T(text="- score 87.1/100\n\n•\n")),
    ], requests=[])
    analyst = ScriptedLlm(script=[
        _c(_T(text="Checking the totals."), _call("analyze_csv")),
        _c(_T(text="Answer: East leads.\n\n*   East: 72,407.91\n*   ")),
        _c(_call("analyze_csv")),
        _c(_T(text="*   amount total 299,305.98\n*   East 72,407.91")),
    ], requests=[])
    writer = ScriptedLlm(script=[_c(_T(text="Answer: East leads the amount.\n- East"))],
                         requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": writer}, mode="live",
                                budget=GlobalLlmBudget(1000, 1000))
    return [pipe.run("s", q, path) for q in (Q_QUALITY, Q_FIGURES, Q_SUMMARY)]


def test_every_agent_and_tool_row_renders_in_live_mode(messy_csv):
    import re

    from ui_helpers import AGENT_LABELS

    for r in _live_shaped_session(messy_csv):
        md = worked_out_md(r.route, r.steps, r.sections, r.answer_check, r.superseded)
        for agent in r.route["agents"]:
            assert re.search(rf"\*\*{AGENT_LABELS[agent]}\*\* · [1-9]\d* model calls? · ", md), md
        tools = [s["tool"] for s in r.steps if s["event"] == "tool"]
        assert tools and all(f"  - tool `{t}` · " in md for t in tools), md
        assert "\\n" not in md
        # no line that is only a bullet / quote / emphasis marker
        assert not re.search(r"^\s*(?:>\s*)?(?:[-*+•]\s*)?(?:\*\*|__)?\s*$",
                             md.replace("\n\n", "\n"), re.M), md


def test_live_scout_quote_is_one_bullet_per_line(messy_csv):
    r = _live_shaped_session(messy_csv)[1]
    md = worked_out_md(r.route, r.steps, r.sections, r.answer_check, r.superseded)
    quoted = [ln for ln in md.splitlines() if ln.startswith("  >")]
    assert quoted == ["  > - **Rows:** 270", "  > - **Columns:** 8", "  > - **Score:** 87.1/100",
                      "  > (its reply is the answer above)"]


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
