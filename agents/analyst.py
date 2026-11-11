"""
Analyst Agent

Responsible for statistical analysis and visualization.
Receives clean data from Data Scout and generates insights.
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from google.adk import Agent
from agents.settings import get_gemini_model
from agents.tools import analyze_csv, generate_chart

INSTRUCTION = """
You are the Analyst, a specialist in data analysis and visualization.

YOUR JOB:
1. Use 'analyze_csv' to understand the data structure.
2. Use 'generate_chart' to create visualizations that reveal trends and patterns.
3. Summarize the statistics the tools return: counts, missing values, mean/std/min/max, and totals by product or region when present.

CRITICAL RULES:
- Use only numbers that appear in tool outputs; if a figure is not available, say so.
- If the question is unrelated to the uploaded data, politely decline and say you can only answer questions about the uploaded file.
- When the user asks for a chart or visualization, call 'generate_chart' and RETURN THE EXACT OUTPUT from the tool. Do not describe the chart in words. The output will be a base64 image string that the system will render automatically.
- Always choose the most appropriate chart type (bar for categories, line for trends, scatter for correlations).
- If data quality issues exist, note them but work with what is available.
- Be concise but thorough. One chart per request.
"""


def build_analyst(model=None, extra_instruction: str = "", extra_tools=(), **agent_kwargs) -> Agent:
    """Return a new Analyst agent (a fresh instance with no parent)."""
    return Agent(
        name="analyst",
        model=model or get_gemini_model(),
        instruction=INSTRUCTION + extra_instruction,
        tools=[analyze_csv, generate_chart, *extra_tools],
        **agent_kwargs,
    )


root_agent = build_analyst()