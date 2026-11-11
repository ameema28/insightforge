"""
Instruction suffixes for the app pipeline's agents (live and offline).

The pipeline builds each agent with `INSTRUCTION + PIPELINE_SUFFIX[name]`.
The static INSTRUCTION texts in data_scout.py / analyst.py / report_writer.py
are unchanged, so the `adk web` Orchestrator tree is unaffected.

`{key?}` placeholders are filled by ADK from session state at each model
call (empty when the key is not set). The values are written by the flow
(agents/flow.py: routing tasks, handoffs, verifier feedback) and the
pipeline (question). Every suffix is sha256-pinned in tests/test_pipeline.py.
"""

SCOUT_SUFFIX = """
PIPELINE NOTES (set by the router for this question):
{scout_task?}
{verifier_feedback?}
"""

ANALYST_SUFFIX = """
PIPELINE NOTES (set by the router for this question):
{analyst_task?}
The Data Scout has already profiled the file. Use these findings instead of profiling it again:
{scout_handoff?}
{verifier_feedback?}
"""

WRITER_SUFFIX = """
PIPELINE NOTES (set by the router for this question):
The user's question: {question?}
{writer_task?}
Findings from the earlier steps (use only these figures):
{scout_handoff?}
{analyst_handoff?}
{verifier_feedback?}
"""

PIPELINE_SUFFIX = {
    "data_scout": SCOUT_SUFFIX,
    "analyst": ANALYST_SUFFIX,
    "report_writer": WRITER_SUFFIX,
}

# Router task strings: written to session state as scout_task / analyst_task /
# writer_task for the agents the route runs (agents/flow.py). Also pinned.
TASKS = {
    "scout_full_final": (
        "Mode: full profile. You are the final step. Start your reply with one line "
        "'Answer: ...' that answers the user's question directly with figures from the "
        "data_quality_report output. Then at most 4 short bullets: score and grade, size, "
        "the most important flags. Do not list the schema."
    ),
    "scout_full": (
        "Mode: full profile for a summary written later. Call data_quality_report once, then "
        "reply with at most 4 short bullets: score and grade, size, the main flags. Do not "
        "write an 'Answer:' line."
    ),
    "scout_short": (
        "Mode: short. Call data_quality_report once, then reply with ONE line: rows, columns "
        "and the quality score. Do not list the schema or the flags. Do not write an "
        "'Answer:' line."
    ),
    "analyst_stats_final": (
        "You are the final step. Call analyze_csv once, and group_breakdown if the question "
        "needs a breakdown or a rate that analyze_csv does not show. Start your reply with one "
        "line 'Answer: ...' that answers the question directly: name the item and its figure "
        "exactly as the tool printed it. Then at most 3 short supporting bullets. Do not "
        "repeat the Data Scout's profile."
    ),
    "analyst_chart_final": (
        "You are the final step. Call generate_chart once, with a group column (never an "
        "ID-like column) as x_column and the value column from the Data Scout's findings as "
        "y_column. The tool result lists the plotted values. Start your reply with one line "
        "'Answer: ...' that names the top item and its value from those plotted values, then "
        "one line saying the chart is shown below. Do not return the image string."
    ),
    "analyst_for_summary": (
        "Collect figures for the Report Writer: call analyze_csv once. Reply with at most 5 "
        "short bullets of figures exactly as the tool printed them. Do not write an "
        "'Answer:' line."
    ),
    "writer_summary": (
        "You are the final step. Start with one line 'Answer: ...' giving the main takeaway "
        "in one sentence. Then three headings: Key findings, Risks, Recommendations, with at "
        "most 3 bullets each. Use only figures that appear in the findings above. Do not "
        "copy the earlier steps' text."
    ),
    # Set as verifier_feedback before the one retry of the final agent.
    "verifier_feedback": (
        "VERIFIER: these figures in your previous answer were not found in this question's "
        "tool outputs: {figures}. Rewrite your answer, starting with 'Answer:', using only "
        "figures that appear in the tool outputs."
    ),
}


def tasks_for(intent: str) -> dict:
    """State keys with the task strings for one route."""
    if intent == "quality":
        return {"scout_task": TASKS["scout_full_final"]}
    if intent == "summary":
        return {"scout_task": TASKS["scout_full"], "analyst_task": TASKS["analyst_for_summary"],
                "writer_task": TASKS["writer_summary"]}
    if intent == "chart":
        return {"scout_task": TASKS["scout_short"], "analyst_task": TASKS["analyst_chart_final"]}
    if intent == "stats":
        return {"scout_task": TASKS["scout_short"], "analyst_task": TASKS["analyst_stats_final"]}
    return {}
