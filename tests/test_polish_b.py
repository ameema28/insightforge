"""Polish batch, group B: tool scope per route (B4), hallucinated tools,
the B3 quality draft, and the verifier's unmatched count in the log."""

from agents.pipeline import ROUTE_TOOLS, InsightForgePipeline, make_pipeline
from agents.verifier import verify
from tests.conftest import ScriptedLlm, fn_call, text


def _declared(request) -> set[str]:
    tools = (request.config.tools or []) if request.config else []
    return {d.name for t in tools for d in (getattr(t, "function_declarations", None) or [])}


def test_route_tool_table():
    assert ROUTE_TOOLS["quality"]["data_scout"] == ("data_quality_report",)
    assert ROUTE_TOOLS["stats"]["analyst"] == ("analyze_csv", "group_breakdown")
    assert ROUTE_TOOLS["chart"]["analyst"] == ("generate_chart",)
    assert ROUTE_TOOLS["summary"]["analyst"] == ("analyze_csv",)
    assert ROUTE_TOOLS["summary"]["report_writer"] == ()


def test_scout_cannot_run_analyze_csv_or_write_the_summary(messy_csv):
    """B4: a Scout that calls analyze_csv and writes its own Executive Summary."""
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"),
                                fn_call("analyze_csv", file_path="f"),
                                text("Executive Summary: sales are strong, invest more.")],
                        requests=[])
    analyst = ScriptedLlm(script=[fn_call("analyze_csv", file_path="f"),
                                  text("Figures for the summary: none")], requests=[])
    writer = ScriptedLlm(script=[text("Answer: The data quality score is 87.1/100.")],
                         requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": writer}, mode="offline")
    r = pipe.run("s", "Write an executive summary of this data", messy_csv)
    assert r.route["intent"] == "summary"
    assert _declared(scout.requests[0]) == {"data_quality_report"}
    assert _declared(analyst.requests[0]) == {"analyze_csv"}
    assert _declared(writer.requests[0]) == set()
    scout_tools = [s for s in r.steps if s["event"] == "tool" and s["agent"] == "data_scout"]
    assert [s["tool"] for s in scout_tools] == ["data_quality_report", "analyze_csv"]
    assert scout_tools[1]["status"] == "error"  # refused, never ran
    # the final answer is the Writer's, not the Scout's summary
    assert r.sections[-1][0] == "report_writer"
    assert "invest more" not in r.sections[-1][1]


def test_analyst_on_stats_route_cannot_chart(sample_csv):
    analyst = ScriptedLlm(script=[fn_call("generate_chart", file_path="f", x_column="Region",
                                          y_column="Revenue"),
                                  text("Answer: no chart")], requests=[])
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"), text("ok")],
                        requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": scout}, mode="offline")
    r = pipe.run("s", "Which region has the highest revenue?", sample_csv)
    assert _declared(analyst.requests[0]) == {"analyze_csv", "group_breakdown"}
    assert not r.images


def test_hallucinated_tool_does_not_end_the_question(sample_csv):
    """ADK raises ValueError for an unknown tool name; the scope plugin turns it
    into an error result so the model can carry on."""
    analyst = ScriptedLlm(script=[fn_call("data_quality_report_v2", file_path="f"),
                                  text("Answer: East")], requests=[])
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"), text("ok")],
                        requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": scout}, mode="offline")
    r = pipe.run("s", "Which region has the highest revenue?", sample_csv)
    assert r.sections[-1][0] == "analyst"
    sent = analyst.requests[-1].contents[-1].parts[0].function_response.response["result"]
    assert sent.startswith("ERROR: the tool 'data_quality_report_v2' is not available")


B3_DRAFT = ("Answer: The data quality report for demo_messy_sales.csv has been successfully "
            "generated and reviewed: 87.1/100 (Grade B, good) across 270 rows and 8 columns.")


def test_b3_quality_draft_passes_the_verifier(messy_csv):
    """B3: the draft Amy saw rejected verifies against the demo's evidence, so
    the rejected figure was elsewhere in the draft; a derived count such as
    '3 spelling variants' is the kind the tools never print."""
    q = "What is the data quality of this file?"
    r = make_pipeline("offline").run("s", q, messy_csv)
    evidence = [*r.evidence, {}]
    assert verify(B3_DRAFT, evidence, q).status == "verified"
    assert verify("- 3 spelling variants of Headset", evidence, q).unmatched == ["3"]


def test_verify_log_line_has_the_unmatched_count_only(sample_csv):
    analyst = ScriptedLlm(script=[fn_call("analyze_csv", file_path="f"),
                                  text("Answer: East.\n- 9,999 rows were read")], requests=[])
    scout = ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"), text("ok")],
                        requests=[])
    pipe = InsightForgePipeline(models={"data_scout": scout, "analyst": analyst,
                                        "report_writer": scout}, mode="offline")
    r = pipe.run("s", "Which region has the highest revenue?", sample_csv)
    verify_steps = [s for s in r.steps if s["event"] == "verify"]
    assert verify_steps and verify_steps[-1]["count"] == 1
    assert "9,999" not in str(verify_steps)
