"""P6/P9/M11/M12a: answer card, worked-out section, file-driven examples, theme-safe CSS."""

import re
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import ui_helpers as ui
from agents.columns import file_roles
from eval.fixture_data import materialize

APP = str(Path(__file__).parent.parent / "app.py")


def test_split_answer():
    assert ui.split_answer("Answer: East leads.\n- a\n- b") == ("East leads.", "- a\n- b")
    assert ui.split_answer("**Answer:** East leads.") == ("East leads.", "")
    assert ui.split_answer("No prefix here\nmore") == ("No prefix here", "more")
    assert ui.split_answer("") == ("", "")


def test_escape_dollars_only_outside_code_spans():
    esc = ui.escape_dollars
    assert esc("East $1,200 and West $3,400") == r"East \$1,200 and West \$3,400"
    assert esc("amount `$2307.51` is text") == "amount `$2307.51` is text"  # no literal backslash
    assert esc("`$5` costs $5") == r"`$5` costs \$5"
    assert esc("```\nprice = $9\n```\nthen $9") == "```\nprice = $9\n```\nthen \\$9"
    assert esc(r"already \$7 and $8") == r"already \$7 and \$8"  # no double escape
    assert esc("an unclosed ` tick $4") == r"an unclosed ` tick \$4"  # strict: still escaped
    assert esc("") == "" and esc(None) == ""


def test_card_escapes_html_and_dollars_and_shows_badge_and_route():
    route = {"intent": "stats", "agents": ["data_scout", "analyst"]}
    html = ui.card_html("<script>x</script> **East** $1,600", "verified", route)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<b>East</b>" in html and "&#36;1,600" in html and "$" not in html
    assert "All figures found in tool output" in html and ui.BADGE_HELP[:20] in html
    assert "Data Scout → Analyst" in html and "Route: figures" in html
    assert "Some figures could not be verified" in ui.card_html("x", "unverified", route)
    assert "if-badge" not in ui.card_html("x", "no_figures", route)
    off = ui.card_html("Out of scope", "no_figures", {"intent": "unsupported", "agents": []})
    assert "No agents (off-topic question)" in off


def test_worked_out_lists_agents_tools_timings_and_calls():
    steps = [
        {"event": "model", "agent": "data_scout", "tool": None, "duration_ms": 3},
        {"event": "tool", "agent": "data_scout", "tool": "data_quality_report", "duration_ms": 12,
         "status": "ok", "error_type": None},
        {"event": "model", "agent": "data_scout", "tool": None, "duration_ms": 2},
        {"event": "agent", "agent": "data_scout", "tool": None, "duration_ms": 20},
        {"event": "model", "agent": "analyst", "tool": None, "duration_ms": 2},
        {"event": "agent", "agent": "analyst", "tool": None, "duration_ms": 9},
    ]
    md = ui.worked_out_md({"intent": "stats", "agents": ["data_scout", "analyst"],
                           "matched": ["highest"], "ms": 1},
                          steps, [("data_scout", "Rows: 10"), ("analyst", "Answer: x")],
                          {"status": "verified", "checked": 2, "retried": True},
                          [("analyst", "Answer: wrong 1,650")])
    assert "**Router** · intent *figures* (matched: highest) · 1 ms · 0 model calls" in md
    assert "**Data Scout** · 2 model calls · 20 ms" in md
    assert "tool `data_quality_report` · 12 ms · ok" in md and "> Rows: 10" in md
    assert "**Analyst** · 1 model call · 9 ms" in md and "(its reply is the answer above)" in md
    assert "**Verifier** · verified · 2 figures checked · the final step was retried once" in md
    assert "wrong 1,650" in md and "Model calls for this question: 3." in md


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    folder = tmp_path_factory.mktemp("fx")
    return {"churn": str(materialize("fixture:churn.csv", folder)),
            "store": str(materialize("fixture:superstore.xlsx", folder))}


def test_example_buttons_come_from_the_files_columns(sample_csv, messy_csv, fx):
    labels = lambda p: [lbl for lbl, _ in ui.example_prompts(file_roles(p))]  # noqa: E731
    assert "🏆 Top Region by Revenue" in labels(sample_csv)
    assert "🏆 Top region by amount" in labels(messy_csv)
    assert "📈 Sales by Category" in labels(fx["store"])
    assert "🏆 Top Region by Sales" in labels(fx["store"])
    churn = dict(ui.example_prompts(file_roles(fx["churn"])))
    assert churn["📉 Churn rate by Contract"] == "What is the Churn rate by Contract?"
    assert all("amount by product" not in q for _, q in ui.example_prompts(file_roles(fx["store"])))


def test_no_value_column_offers_counts(tmp_path):
    f = tmp_path / "t.csv"
    f.write_text("team,city\n" + "\n".join(f"T{i % 3},C{i % 4}" for i in range(30)) + "\n")
    labels = [lbl for lbl, _ in ui.example_prompts(file_roles(str(f)))]
    assert labels[1].startswith("🔢 Rows by")


def test_metric_grid_and_file_bar():
    html = ui.metrics_html(8999, 21, 92.4, "A (excellent)", 2)
    assert html.count('class="if-metric"') == 4 and "8,999" in html
    bar = ui.file_bar("Sample - Superstore.xlsx", "Orders", ["Orders", "Returns"], "Sales")
    assert "Sheet used: Orders (first of 2 sheets)" in bar and "Value column: Sales" in bar
    assert "Value column: none found" in ui.file_bar("x.csv", None, [], None)


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_custom_css_has_no_light_background_without_dark_rule():
    """M11: every custom background is translucent or dark, so text stays readable
    in both themes (the old metric cards were #f6f8fa: white on white in dark mode)."""
    css_sources = [ui.CSS] + re.findall(r"<style>.*?</style>", Path(APP).read_text(encoding="utf-8"),
                                        re.S)
    has_dark_rule = any("prefers-color-scheme: dark" in c for c in css_sources)
    for css in css_sources:
        for value in re.findall(r"background(?:-color)?\s*:\s*([^;]+);", css):
            for hexc in re.findall(r"#[0-9a-fA-F]{3,6}\b", value):
                assert _luminance(hexc) < 0.6 or has_dark_rule, (value, hexc)
            for alpha in re.findall(r"rgba\([^)]*,\s*([\d.]+)\)", value):
                assert float(alpha) <= 0.3, value


def test_mobile_rules_present():
    css = ui.CSS
    assert "@media (max-width: 640px)" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in css  # 2x2 metrics
    assert ".st-key-if_examples { flex-wrap: nowrap !important; overflow-x: auto" in css


def test_theme_config_defaults_to_dark():
    cfg = (Path(APP).parent / ".streamlit" / "config.toml").read_text(encoding="utf-8")
    assert re.search(r'^base = "dark"$', cfg, re.M)


@pytest.fixture
def at():
    st.cache_resource.clear()
    app = AppTest.from_file(APP, default_timeout=60).run()
    yield app
    st.cache_resource.clear()


def test_empty_state_then_file_panel_and_examples(at):
    assert not at.expander  # nothing to expand before the first question (P7)
    at.button(key="main_sample_demo_messy_sales.csv").click().run()
    md = "\n".join(m.value for m in at.markdown)
    assert "Value column: amount" in md and 'class="if-metrics"' in md
    labels = [b.label for b in at.button if (b.key or "").startswith("example_")]
    assert labels[:3] == ["📊 Data quality", "🏆 Top region by amount", "📈 amount by product"]
    assert not at.expander


def test_answer_card_comes_first_then_worked_out_section(at):
    at.button(key="sample_demo_messy_sales.csv").click().run()
    at.chat_input[0].set_value("Which region has the highest revenue?").run()
    assert not at.exception
    msg = at.session_state["messages"][-1]
    assert msg["card"]["html"].startswith('<div class="if-card"><div class="if-answer">East has')
    assert "All figures found in tool output" in msg["card"]["html"]
    assert "Data Scout → Analyst" in msg["card"]["html"]
    assert [e.label for e in at.expander] == ["How this was worked out"]
    chat = at.chat_message[-1]
    values = [m.value for m in chat.markdown]
    assert values[0].startswith('<div class="if-card">')  # answer card first
