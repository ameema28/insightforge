"""QA hygiene fixes: cleanup, logging level, figure leaks, whitespace input."""

import logging
import os
import time
from pathlib import Path

import matplotlib.pyplot as plt
import streamlit as st
from streamlit.testing.v1 import AppTest

from agents.pipeline import make_pipeline
from agents.tools import generate_chart
from agents.tracing import configure_logging
from agents.uploads import save_upload, sweep_old_uploads, touch_session
from agents.settings import upload_dir
from security.guardrails import rate_limiter

APP = str(Path(__file__).parent.parent / "app.py")


def test_chart_failure_does_not_leak_figures(sample_csv, monkeypatch):
    plt.close("all")
    # a text y column is now refused before any figure is made
    assert generate_chart(sample_csv, "Product", "Region", "bar").startswith("ERROR")
    assert plt.get_fignums() == []

    # a failure after the figure exists (here: while saving) still closes it
    def broken_savefig(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(plt, "savefig", broken_savefig)
    out = generate_chart(sample_csv, "Product", "Revenue", "bar")
    assert out.startswith("PROCESSING_ERROR")
    assert plt.get_fignums() == []
    assert generate_chart(sample_csv, "Product", "Revenue", "pie").startswith("ERROR")
    assert plt.get_fignums() == []


def test_adk_debug_logs_are_silenced():
    logging.getLogger("google_adk").setLevel(logging.DEBUG)
    configure_logging()
    assert logging.getLogger("google_adk.google.adk.models.google_llm").getEffectiveLevel() \
        == logging.WARNING


def test_sweep_idle_calls_on_expire(sample_csv):
    pipe = make_pipeline("offline")
    pipe.run("old-session", "How many rows?", sample_csv)
    expired = []
    assert pipe.sweep_idle(-1, on_expire=expired.append) == 1
    assert expired == ["old-session"]


def test_active_session_upload_survives_age_sweep():
    path = Path(save_upload("activesess", "a.csv", b"a,b\n1,2\n"))
    old = time.time() - 7200
    os.utime(path.parent, (old, old))
    touch_session("activesess")
    assert sweep_old_uploads(3600) == 0 and path.exists()
    os.utime(path.parent, (old, old))
    assert sweep_old_uploads(3600) == 1 and not path.exists()
    assert not (upload_dir() / "activesess").exists()


def test_whitespace_question_is_ignored_without_using_the_limit():
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key="sample_sample_sales.csv").click().run()
    sid = at.session_state["session_id"]
    at.chat_input[0].set_value("   \n ").run()
    assert at.session_state["messages"] == []
    assert sid not in rate_limiter.requests
    st.cache_resource.clear()


def test_expired_file_gets_a_friendly_message(tmp_path):
    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.session_state["file_path"] = str(tmp_path / "gone.csv")
    at.session_state["file_label"] = "gone.csv"
    at.chat_input[0].set_value("How many rows?").run()
    assert not at.exception
    last = at.session_state["messages"][-1]["content"]
    assert "expired" in last and at.session_state["file_path"] is None
    st.cache_resource.clear()
