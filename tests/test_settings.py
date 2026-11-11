"""Tests for the GEMINI_MODEL setting (item 12)."""

import re
from pathlib import Path

from agents.settings import DEFAULT_GEMINI_MODEL, get_gemini_model

AGENTS_DIR = Path(__file__).parent.parent / "agents"


def test_default_model_when_unset(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert get_gemini_model() == DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"


def test_blank_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "   ")
    assert get_gemini_model() == DEFAULT_GEMINI_MODEL


def test_env_override(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")
    assert get_gemini_model() == "gemini-test-model"


def test_no_hard_coded_model_strings_in_agents():
    """Only settings.py may contain a Gemini model literal."""
    offenders = []
    for path in AGENTS_DIR.glob("*.py"):
        if path.name == "settings.py":
            continue
        if re.search(r"""["']gemini-[\w.\-]+["']""", path.read_text(encoding="utf-8")):
            offenders.append(path.name)
    assert offenders == []
