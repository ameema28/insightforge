"""M14: readable offline output on 4 file shapes, using each file's own column names.

Fails if any reply contains a literal backslash-n, a Python dict/list repr,
an ID-like column as a chart axis, or a chart with more than 16 bars.
"""

import re
import uuid

import pytest

from agents.columns import file_roles
from agents.pipeline import make_pipeline
from eval.fixture_data import materialize
from tests.test_offline_output_clean import find_raw_tool_text


def questions_for(roles: dict) -> list[str]:
    value = roles.get("value_column")
    groups = roles.get("groups") or []
    g1, g2 = groups[0], groups[1] if len(groups) > 1 else groups[0]
    flags = [f for f in roles.get("flags") or [] if f not in (roles.get("measures") or [])]
    middle = (f"What is the {flags[-1]} rate by {g1}?" if flags and "churn" in flags[-1].lower()
              else f"Which {g1} has the highest {value}?")
    return [
        "What is the data quality of this file?",
        middle,
        f"Show {value} by {g2} as a bar chart",
        "Write an executive summary",
        "What's the weather in Paris?",
    ]


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    from pathlib import Path

    root = Path(__file__).parent.parent
    folder = tmp_path_factory.mktemp("fx")
    return {
        "sample_sales.csv": str(root / "sample_sales.csv"),
        "demo_messy_sales.csv": str(root / "demo_messy_sales.csv"),
        "superstore.xlsx": str(materialize("fixture:superstore.xlsx", folder)),
        "churn.csv": str(materialize("fixture:churn.csv", folder)),
    }


PLOTTED = re.compile(r"Plotted values \(.+?\): (.+)$", re.M)


@pytest.mark.parametrize("name", ["sample_sales.csv", "demo_messy_sales.csv", "superstore.xlsx",
                                  "churn.csv"])
def test_offline_replies_are_readable(files, name):
    pipe = make_pipeline("offline")
    roles = file_roles(files[name])
    for q in questions_for(roles):
        result = pipe.run(uuid.uuid4().hex, q, files[name])
        for agent, text in result.sections:
            assert not find_raw_tool_text(text), (name, q, agent, text)
        for (_, tool), args in zip(result.tool_calls, result.tool_args):
            if tool == "generate_chart":
                assert args["x_column"] not in roles["ids"], (name, q, args)
                assert args["y_column"] not in roles["ids"], (name, q, args)
        for ev in result.evidence:
            m = PLOTTED.search(ev)
            if m:
                assert len(m.group(1).split("; ")) <= 16, (name, q)
        if result.route["intent"] != "unsupported":
            assert result.sections[-1][1].startswith("Answer: "), (name, q)
            assert result.answer_check["status"] in ("verified", "no_figures"), (name, q)
