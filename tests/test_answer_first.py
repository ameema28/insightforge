"""P2 answer-first, P4 no repetition, M10 chart route states the top item.

Offline mode runs the real router, agents and tools with deterministic
stand-in models; the live path is checked with scripted models.
"""

import hashlib
import re
import uuid

import pytest

from agents.data_loader import load_dataframe
from agents.pipeline import InsightForgePipeline, make_pipeline
from agents.pipeline_prompts import TASKS, tasks_for
from agents.tools import fmt_num
from eval.fixture_data import materialize
from tests.conftest import ScriptedLlm, fn_call, text

APPROVED_TASK_SHA256 = "e67dddaf36f87f717b596745a13ef84ef7d6006e6158e0dd1843c167db3da65b"

QUESTIONS = [
    "What is the data quality of this file?",
    "How many duplicate rows are there?",
    "How many rows does this file have?",
    "Which region has the highest revenue?",
    "Show revenue by region as a bar chart",
    "Write an executive summary of this data",
]


@pytest.fixture(scope="module")
def pipe():
    return make_pipeline("offline")


@pytest.fixture(scope="module")
def files(tmp_path_factory, request):
    from pathlib import Path

    root = Path(__file__).parent.parent
    folder = tmp_path_factory.mktemp("fx")
    return {
        "sample": str(root / "sample_sales.csv"),
        "messy": str(root / "demo_messy_sales.csv"),
        "churn": str(materialize("fixture:churn.csv", folder)),
        "store": str(materialize("fixture:superstore.xlsx", folder)),
    }


def test_task_strings_are_pinned():
    blob = "\n".join(f"{k}={v}" for k, v in sorted(TASKS.items()))
    assert hashlib.sha256(blob.encode()).hexdigest() == APPROVED_TASK_SHA256


def test_tasks_per_route():
    assert set(tasks_for("quality")) == {"scout_task"}
    assert set(tasks_for("summary")) == {"scout_task", "analyst_task", "writer_task"}
    assert tasks_for("stats")["scout_task"] == TASKS["scout_short"]
    assert tasks_for("chart")["analyst_task"] == TASKS["analyst_chart_final"]
    assert tasks_for("unsupported") == {}


@pytest.mark.parametrize("name", ["sample", "messy", "churn", "store"])
@pytest.mark.parametrize("question", QUESTIONS)
def test_final_reply_starts_with_one_answer_line(pipe, files, name, question):
    result = pipe.run(uuid.uuid4().hex, question, files[name])
    final = result.sections[-1][1]
    assert final.startswith("Answer: "), final
    assert final.count("Answer:") == 1
    # a question the file can't answer (A4) is answered by the router, no agent runs
    assert result.sections[-1][0] == (result.route["agents"] or ["router"])[-1]
    # only the final agent writes an Answer line
    assert all("Answer:" not in t for _, t in result.sections[:-1])


@pytest.mark.parametrize("question,full", [
    ("What is the data quality of this file?", True),
    ("Write an executive summary of this data", True),
    ("Which region has the highest revenue?", False),
    ("Show amount by region as a bar chart", False),
])
def test_scout_prints_its_full_profile_only_for_quality_and_summary(pipe, messy_csv, question,
                                                                    full):
    scout = dict(pipe.run(uuid.uuid4().hex, question, messy_csv).sections)["data_scout"]
    assert ("Flag:" in scout) is full
    if not full:
        assert scout.count("\n") == 0 and scout.startswith("Rows: 270 | Columns: 8")


def test_summary_has_three_short_sections_and_copies_no_earlier_lines(pipe, messy_csv):
    result = pipe.run("s", "Write an executive summary of this data", messy_csv)
    sections = dict(result.sections)
    writer = sections["report_writer"]
    for head in ("**Key findings**", "**Risks**", "**Recommendations**"):
        assert head in writer
        block = writer.split(head, 1)[1].split("**", 1)[0]
        limit = 4 if head == "**Risks**" else 3  # C4: up to 4 risks
        assert 1 <= len(re.findall(r"^- ", block, re.M)) <= limit
    earlier = {line for k in ("data_scout", "analyst") for line in sections[k].splitlines()
               if line.startswith("- ")}
    assert not earlier & set(writer.splitlines())


def test_clean_file_states_zero_missing_cells(pipe, sample_csv):
    result = pipe.run("s", "How many missing values are in the file?", sample_csv)
    assert result.sections[-1][1].startswith("Answer: There are no missing values (0 missing cells).")
    assert result.answer_check["status"] == "verified"


def _top_region(messy_csv):
    df = load_dataframe(messy_csv)[0]
    totals = df.groupby("region")["amount"].sum().sort_values(ascending=False)
    return totals.index[0], fmt_num(totals.iloc[0])


@pytest.mark.parametrize("question", ["Show amount by region as a bar chart",
                                      "Which region has the highest revenue?"])
def test_m10_offline_answer_names_top_region_and_total(pipe, messy_csv, question):
    region, total = _top_region(messy_csv)
    answer = pipe.run(uuid.uuid4().hex, question, messy_csv).sections[-1][1].splitlines()[0]
    assert answer == f"Answer: {region} has the highest total amount ({total})."


def _answer_from_tool_text(req):
    """A scripted 'model' that states the top item from the latest tool result text."""
    last = str(req.contents[-1])
    m = (re.search(r"Plotted values \((.+?) by (.+?), largest first\): (.+?): ([\d,.]+)", last)
         or None)
    if m:
        return text(f"Answer: {m.group(3)} has the highest {m.group(1)} ({m.group(4)}).")
    m = re.search(r"Top (\w+) by (total \w+): (.+?) \(([\d,.]+)\)", last)
    return text(f"Answer: {m.group(3)} has the highest {m.group(2)} ({m.group(4)}).")


@pytest.mark.parametrize("question,tool,args", [
    ("Show amount by region as a bar chart", "generate_chart",
     {"x_column": "region", "y_column": "amount"}),
    ("Which region has the highest revenue?", "analyze_csv", {}),
])
def test_m10_live_tool_text_lets_the_model_name_the_top_region(messy_csv, question, tool, args):
    models = {
        "data_scout": ScriptedLlm(script=[fn_call("data_quality_report", file_path="f"),
                                          text("Rows: 270")], requests=[]),
        "analyst": ScriptedLlm(script=[fn_call(tool, file_path="f", **args),
                                       _answer_from_tool_text], requests=[]),
        "report_writer": ScriptedLlm(script=[text("unused")], requests=[]),
    }
    result = InsightForgePipeline(models=models).run("s", question, messy_csv)
    region, total = _top_region(messy_csv)
    assert result.agents_run == ["data_scout", "analyst"]
    assert result.sections[-1][1] == f"Answer: {region} has the highest total amount ({total})."
