"""Polish batch, group E: UI / mobile and the per-mode question limit."""

import re
import tomllib
from pathlib import Path

import pytest
import streamlit as st
from streamlit import config as st_config
from streamlit.testing.v1 import AppTest

import ui_helpers as ui
from agents.settings import rate_limit_per_min
from security.guardrails import RateLimiter

ROOT = Path(__file__).parent.parent
APP = str(ROOT / "app.py")


def _phone_css() -> str:
    return ui.CSS.split("@media (max-width: 640px) {", 1)[1]


def test_e1_main_sample_buttons_only_before_a_file(monkeypatch):
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    main = [b.key for b in at.button if b.key and b.key.startswith("main_sample_")]
    side = [b.key for b in at.sidebar.button if b.key and b.key.startswith("sample_")]
    assert main and side
    at.button(key="sample_sample_sales.csv").click().run()
    assert not [b for b in at.button if b.key and b.key.startswith("main_sample_")]
    assert [b for b in at.sidebar.button if b.key and b.key.startswith("sample_")]
    st.cache_resource.clear()


def test_e2_example_row_starts_at_the_first_button():
    css = _phone_css()
    rule = re.search(r"\.st-key-if_examples \{([^}]*)\}", css).group(1)
    for decl in ("flex-wrap: nowrap !important", "overflow-x: auto",
                 "justify-content: flex-start !important", "max-width: 100% !important",
                 "min-width: 0 !important", "margin-left: 0 !important"):
        assert decl in rule, decl
    assert "white-space: nowrap" in css  # full labels, scroll sideways


def test_e3_phone_hero_is_one_line():
    css = _phone_css()
    assert ".if-hero .if-long { display: none; }" in css
    assert re.search(r"\.if-hero \.if-short \{ display: block; white-space: nowrap;", css)
    assert ".if-hero .if-short { display: none; }" in ui.CSS.split("@media", 1)[0]
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    hero = next(m.value for m in at.markdown if '<div class="if-hero">' in m.value)
    assert '<p class="if-long">' in hero and '<p class="if-short">' in hero
    st.cache_resource.clear()


def test_e4_theme_locked_and_menu_hidden():
    cfg = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    assert cfg["theme"]["base"] == "dark"
    assert cfg["client"]["toolbarMode"] == "minimal"
    assert "minimal" in st_config.get_config_options()["client.toolbarMode"].description


@pytest.mark.parametrize("mode,limit", [("offline", 10), ("live", 3)])
def test_e5_default_limit_by_mode(monkeypatch, mode, limit):
    monkeypatch.delenv("RATE_LIMIT_PER_MIN", raising=False)
    assert rate_limit_per_min(mode) == limit
    clock = [0.0]
    limiter = RateLimiter(max_requests=99, window_seconds=60, clock=lambda: clock[0])
    for _ in range(limit):
        assert limiter.check("s", limit=rate_limit_per_min(mode))[0]
    ok, msg = limiter.check("s", limit=rate_limit_per_min(mode))
    assert not ok and f"{limit} questions in the last minute" in msg
    clock[0] = 61.0
    assert limiter.check("s", limit=rate_limit_per_min(mode))[0]


def test_e5_env_overrides_both(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "5")
    assert rate_limit_per_min("offline") == 5 and rate_limit_per_min("live") == 5


def test_e5_offline_app_allows_ten_then_refuses(monkeypatch):
    monkeypatch.delenv("RATE_LIMIT_PER_MIN", raising=False)
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()
    for i in range(11):
        at.chat_input[0].set_value(f"How many rows? ({i})").run()
    replies = [m["content"] for m in at.session_state["messages"] if m["role"] == "assistant"]
    assert not any("questions in the last minute" in r for r in replies[:10])
    assert "You've asked 10 questions in the last minute" in replies[10]
    st.cache_resource.clear()
