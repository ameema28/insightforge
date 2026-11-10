"""Per-browser-session isolation (item 3)."""

from pathlib import Path

import streamlit as st
from streamlit.testing.v1 import AppTest

from agents.pipeline import APP_NAME
from agents.settings import get_int, session_ttl_seconds

APP = str(Path(__file__).parent.parent / "app.py")


def _ask(at, q):
    at.button(key="sample_sample_sales.csv").click().run()
    at.chat_input[0].set_value(q).run()
    assert not at.exception


def test_two_browsers_get_separate_ids_and_adk_sessions():
    st.cache_resource.clear()
    a = AppTest.from_file(APP, default_timeout=60).run()
    b = AppTest.from_file(APP, default_timeout=60).run()
    sid_a, sid_b = a.session_state["session_id"], b.session_state["session_id"]
    assert sid_a != sid_b and len(sid_a) == 32

    _ask(a, "What is the data quality of this file?")
    _ask(b, "Show revenue by product as a bar chart")

    # Same process-wide pipeline (like one Cloud Run instance), separate sessions.
    pipe = _pipeline_from(a)
    assert pipe is _pipeline_from(b)
    sess_a = pipe.session_service.get_session_sync(app_name=APP_NAME, user_id=sid_a, session_id=sid_a)
    sess_b = pipe.session_service.get_session_sync(app_name=APP_NAME, user_id=sid_b, session_id=sid_b)
    text_a = str([e.content for e in sess_a.events])
    text_b = str([e.content for e in sess_b.events])
    assert "data quality" in text_a and "bar chart" not in text_a
    assert "bar chart" in text_b and "data quality of this file" not in text_b
    # Chat history is per browser too.
    assert len(a.session_state["messages"]) == 2 and len(b.session_state["messages"]) == 2
    st.cache_resource.clear()


def _pipeline_from(at):
    """The cached pipeline instance the app used."""
    import gc

    from agents.pipeline import InsightForgePipeline

    sid = at.session_state["session_id"]
    for obj in gc.get_objects():
        if isinstance(obj, InsightForgePipeline) and obj.has_session(sid):
            return obj
    raise AssertionError("pipeline not found")


def test_clear_chat_ends_session_and_issues_new_id():
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    _ask(at, "How many rows?")
    old = at.session_state["session_id"]
    pipe = _pipeline_from(at)
    clear = next(b for b in at.button if "Clear Chat" in b.label)
    clear.click().run()
    assert at.session_state["session_id"] != old
    assert not pipe.has_session(old)
    assert at.session_state["messages"] == []
    st.cache_resource.clear()


def test_int_settings(monkeypatch):
    monkeypatch.setenv("X_INT", "7")
    assert get_int("X_INT", 3) == 7
    monkeypatch.setenv("X_INT", "abc")
    assert get_int("X_INT", 3) == 3
    monkeypatch.setenv("X_INT", "0")
    assert get_int("X_INT", 3) == 3
    monkeypatch.setenv("SESSION_TTL_MIN", "5")
    assert session_ttl_seconds() == 300
