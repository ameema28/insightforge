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
