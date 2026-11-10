"""
Root agent re-export for CLI usage.

Run with:
    adk run root_agent
"""
from agents.orchestrator import root_agent

__all__ = ["root_agent"]