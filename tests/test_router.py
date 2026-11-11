"""A1: deterministic router + the custom ADK flow runs only the routed agents.

These cases are separate from eval/questions_routing.jsonl (scored by the eval).
"""

import pytest

from agents.columns import file_roles
from agents.pipeline import make_pipeline
from agents.router import AGENTS, SCOPE_REPLY, route_question

SALES_COLS = ["Date", "Product", "Region", "Revenue", "Units"]
SALES_ROLES = {"value_column": "Revenue", "region": "Region", "product": "Product",
               "units": "Units", "date": None}
MESSY_COLS = ["order_id", "customer", "product", "region", "amount", "quantity", "status",
              "order_date"]
MESSY_ROLES = {"value_column": "amount", "region": "region", "product": "product",
               "units": "quantity"}


@pytest.mark.parametrize("q,intent", [
    ("Give me the data quality report", "quality"),  # quality beats 'report'
    ("Are there any blank cells in the file?", "quality"),
    ("Draw a histogram of units", "chart"),
    ("Visualise revenue per region", "chart"),
    ("Can you give me an overview?", "summary"),
    ("Describe this spreadsheet", "summary"),
    ("this dataset?", "summary"),  # data noun only
    ("What is the median revenue?", "stats"),
    ("Which product sells most?", "stats"),
    ("Units per product", "stats"),
    ("revenue?", "stats"),  # a column name alone is in scope
    ("Plan a summer trip for tomorrow", "unsupported"),  # 'sum' / 'row' inside words
    ("Wait a minute", "unsupported"),  # 'min' inside a word
    ("Who has the highest salary in football?", "unsupported"),  # generic words only
    ("What is the best way to learn Python?", "unsupported"),
    ("Who won the match?", "unsupported"),
    ("Tell me about yourself", "unsupported"),
])
def test_route_table(q, intent):
    r = route_question(q, SALES_COLS, SALES_ROLES)
    assert r.intent == intent, (q, r)
    assert r.agents == AGENTS[intent]


def test_synonym_of_an_existing_role_is_in_scope_but_not_otherwise():
    q = "Which region has the highest revenue?"
    assert route_question(q, MESSY_COLS, MESSY_ROLES).intent == "stats"  # revenue -> amount
    assert route_question("What is the total revenue?", ["team", "score"], {}).intent == "unsupported"


def test_scout_mode_and_final_agent():
    assert route_question("How many duplicate rows?", SALES_COLS, SALES_ROLES).scout_mode == "full"
    r = route_question("Total revenue by region", SALES_COLS, SALES_ROLES)
    assert r.scout_mode == "short" and r.final_agent == "analyst"
    assert route_question("Summarize the file", SALES_COLS, SALES_ROLES).final_agent == "report_writer"
    assert route_question("Tell me a joke", SALES_COLS, SALES_ROLES).final_agent is None


def test_route_as_dict_is_plain_json():
    d = route_question("Show revenue by region as a chart", SALES_COLS, SALES_ROLES).as_dict()
    assert d["intent"] == "chart" and d["agents"] == ["data_scout", "analyst"]
    assert "chart" in d["matched"] and d["v"] == 1


def test_file_roles_feed_the_router(sample_csv, messy_csv):
    roles = file_roles(messy_csv)
    assert roles["value_column"] == "amount" and roles["columns"] == MESSY_COLS
    assert file_roles(sample_csv)["region"] == "Region"
    assert file_roles("/nonexistent/x.csv") == {}


@pytest.mark.parametrize("q,agents,tools", [
    ("How many duplicate rows are there?", ["data_scout"], ["data_quality_report"]),
    ("Which region has the highest revenue?", ["data_scout", "analyst"],
     ["data_quality_report", "analyze_csv"]),
    ("Write an executive summary", ["data_scout", "analyst", "report_writer"],
     ["data_quality_report", "analyze_csv"]),
])
def test_flow_runs_only_the_routed_agents(sample_csv, q, agents, tools):
    result = make_pipeline("offline").run("s", q, sample_csv)
    assert result.agents_run == agents
    assert [t for _, t in result.tool_calls] == tools
    route_steps = [s for s in result.steps if s["event"] == "route"]
    assert len(route_steps) == 1 and route_steps[0]["agent"] == "router"
    assert route_steps[0]["route"] == result.route["intent"]
    ran = {s["agent"] for s in result.steps if s["event"] == "agent"}
    assert ran - {"insightforge_pipeline"} == set(agents)


def test_unsupported_question_makes_no_model_call(sample_csv):
    result = make_pipeline("offline").run("s", "Write me a poem about the ocean.", sample_csv)
    assert result.llm_calls == 0 and result.sections == [("router", SCOPE_REPLY)]
