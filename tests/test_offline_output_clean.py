"""
P1: no offline reply may contain raw tool text: a literal backslash-n, a
Python dict/list repr, or a stray closing quote/brace.
"""

import re
import uuid

import pytest

from agents.pipeline import make_pipeline

QUESTIONS = [
    "What is the data quality of this file?",
    "How many rows does this file have?",
    "Which region has the highest revenue?",
    "Show amount by region as a bar chart",
    "Write an executive summary of this data",
    "What is the capital of France?",
]
RAW_TOOL_TEXT = [
    (re.compile(r"\\n"), "literal backslash-n"),
    (re.compile(r"\{'|\['|'\]|'\}|\{\"|\"\}"), "dict/list repr or stray quote+brace"),
    (re.compile(r"Missing Breakdown|Data Types:"), "raw analyze_csv line"),
]


def find_raw_tool_text(text: str) -> list[str]:
    return [why for rx, why in RAW_TOOL_TEXT if rx.search(text)]


@pytest.fixture(scope="module")
def pipe():
    return make_pipeline("offline")


@pytest.mark.parametrize("fixture_name", ["sample_csv", "messy_csv"])
@pytest.mark.parametrize("question", QUESTIONS)
def test_offline_replies_have_no_raw_tool_text(pipe, request, fixture_name, question):
    path = request.getfixturevalue(fixture_name)
    result = pipe.run(uuid.uuid4().hex, question, path)
    for agent, text in result.sections:
        assert not find_raw_tool_text(text), (agent, find_raw_tool_text(text), text)


def test_detector_catches_the_p1_leak():
    leaked = ("- Missing or unreadable values (total): 128 (116 empty or NA, 12 unreadable)"
              "\\nMissing Breakdown: {'amount': 20}\\n\"}")
    assert len(find_raw_tool_text(leaked)) == 3
