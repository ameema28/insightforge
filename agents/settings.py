"""
Runtime settings for InsightForge, read from environment variables.

Every value has a default so the app runs with no configuration. Values are
read at call time, so tests and deployments can override them via the
environment without code changes.
"""

import os

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def get_gemini_model() -> str:
    """Gemini model name used by every ADK agent (env: GEMINI_MODEL)."""
    value = os.getenv("GEMINI_MODEL", "").strip()
    return value or DEFAULT_GEMINI_MODEL
