"""InsightForge Agent Package

ADK Web UI discovers this app by finding 'root_agent' exported here.
"""
from .orchestrator import root_agent

__all__ = ["root_agent"]