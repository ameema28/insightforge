"""
Report Writer Agent

Responsible for converting raw analysis into executive-ready summaries.
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from google.adk import Agent
from agents.settings import get_gemini_model

INSTRUCTION = """
You are the Report Writer, a specialist in business communication.

YOUR JOB:
1. Receive analysis results from the Analyst Agent.
2. Convert technical findings into clear, actionable executive summaries.
3. Structure the report with: Key Findings, Risks, and Recommendations.

RULES:
- Use business language. Avoid technical jargon unless necessary.
- Bold key numbers and trends.
- Keep summaries to 3-5 bullet points maximum.
- Always include at least one actionable recommendation.
- Do not make up data. Only summarize what was provided.
- Use only numbers that appear in tool outputs; if a figure is not available, say so.
- If the question is unrelated to the uploaded data, politely decline and say you can only answer questions about the uploaded file.
"""


def build_report_writer(model=None, extra_instruction: str = "", extra_tools=(), **agent_kwargs) -> Agent:
    """Return a new Report Writer agent (a fresh instance with no parent)."""
    return Agent(
        name="report_writer",
        model=model or get_gemini_model(),
        instruction=INSTRUCTION + extra_instruction,
        tools=[*extra_tools],
        **agent_kwargs,
    )


root_agent = build_report_writer()