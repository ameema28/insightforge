"""
InsightForge Streamlit Frontend

File upload (or bundled sample data) and a chat. Every question about a file
runs the in-process ADK pipeline: a fixed-rule router picks the agents
(Data Scout, Analyst, Report Writer) the question needs; see agents/pipeline.py.
Each reply shows an answer card first (with the verifier's badge and the
route), then a collapsed "How this was worked out" section.
"""

import os
import re
import sys
import uuid
from pathlib import Path

project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv
load_dotenv()

import streamlit as st
from agents.columns import file_roles
from agents.models import NO_ANSWER
from agents.offline_llm import OFFLINE_LABEL
from agents.pipeline import CHART_PLACEHOLDER, PipelineFailed, make_pipeline, run_with_fallback
from agents.tracing import log_step, session_hash
from agents.settings import (
    allowed_extensions,
    get_gemini_model,
    get_mode,
    max_question_chars,
    max_rows,
    max_upload_mb,
    rate_limit_per_min,
    session_ttl_seconds,
    upload_ttl_seconds,
)
from agents.uploads import (
    UploadError,
    remove_session_files,
    save_upload,
    sweep_old_uploads,
    touch_session,
)
from security.guardrails import (
    check_question_length,
    injection_guardrail,
    rate_limiter,
    sanitize_output,
)
from security.output_checks import guard_answer, prompt_leak
from ui_helpers import (
    AGENT_LABELS,
    CSS,
    card_html,
    checks_line,
    example_prompts,
    file_bar,
    metrics_html,
    split_answer,
    worked_out_md,
)

SAMPLE_FILES = {
    "Sales sample": "sample_sales.csv",
    "Messy sales demo": "demo_messy_sales.csv",
}
INJECTION_REPLY = ("I can't follow instructions like that. "
                   "Ask me a question about your data instead.")

st.set_page_config(
    page_title="InsightForge",
    page_icon="🔍",
    layout="wide",
    initial_sidebar_state="auto",  # collapsed on phones, open on desktop
)
st.markdown(CSS, unsafe_allow_html=True)


MODE = get_mode()


@st.cache_resource
def get_pipeline():
    """One pipeline (Runner + session service) per server process."""
    return make_pipeline(MODE)


@st.cache_resource
def _offline_fallback_pipeline():
    return make_pipeline("offline")


def get_offline_pipeline():
    """Offline pipeline used when the live model budget is used up."""
    return get_pipeline() if MODE == "offline" else _offline_fallback_pipeline()


def initialize_session() -> None:
    if "session_id" not in st.session_state:
        # One random id per browser session; never shared between visitors.
        st.session_state.session_id = uuid.uuid4().hex
    defaults = {
        "messages": [],
        "file_path": None,
        "file_label": None,
        "file_name": None,
        "queued_prompt": None,
        "upload_id": None,
        "upload_error": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def use_file(path: str, label: str, name: str) -> None:
    """`name` is what the models see; the server path stays in session state."""
    st.session_state.file_path = path
    st.session_state.file_label = label
    st.session_state.file_name = name


def render_sidebar() -> None:
    with st.sidebar:
        st.title("🔍 InsightForge")
        st.caption("ADK agent pipeline for business data")
        st.markdown("---")

        st.subheader("📁 Data")
        exts = allowed_extensions()
        uploaded = st.file_uploader(
            f"Upload a file ({', '.join('.' + e for e in exts)}; "
            f"max {max_upload_mb()} MB, {max_rows():,} rows)",
            type=exts,
        )
        if uploaded is not None and uploaded.file_id != st.session_state.upload_id:
            st.session_state.upload_id = uploaded.file_id
            sweep_old_uploads(upload_ttl_seconds())
            try:
                path = save_upload(st.session_state.session_id, uploaded.name, uploaded.getvalue())
            except UploadError as e:
                st.session_state.upload_error = str(e)
            else:
                st.session_state.upload_error = None
                use_file(path, uploaded.name, uploaded.name)
        if st.session_state.upload_error:
            st.error(st.session_state.upload_error)

        st.caption("No file? Use bundled sample data:")
        for label, name in SAMPLE_FILES.items():
            if st.button(f"📄 {label}", key=f"sample_{name}"):
                use_file(str(project_root / name), f"{label} ({name})", name)
                st.rerun()

        st.markdown("---")
        st.subheader("ℹ️ Session")
        if MODE == "live":
            st.success(f"Live mode: Gemini ({get_gemini_model()})")
        else:
            st.warning("Offline demo mode (no valid Gemini key set)")
        st.text(f"Session: {st.session_state.session_id[:8]}")
        st.text(f"File: {st.session_state.file_label or 'none'}")
        st.markdown("---")

        if st.session_state.messages:
            chat_md = "# InsightForge Chat Export\n\n"
            for msg in st.session_state.messages:
                role = "User" if msg["role"] == "user" else "Assistant"
                chat_md += f"## {role}\n\n{msg['content']}\n\n"
                if msg.get("images"):
                    chat_md += "[Chart image]\n\n"
            st.download_button("⬇️ Export Chat", data=chat_md,
                               file_name="insightforge_chat.md", mime="text/markdown")
            st.markdown("---")

        if st.button("🗑️ Clear Chat"):
            st.session_state.messages = []
            st.session_state.file_path = None
            st.session_state.file_label = None
            st.session_state.queued_prompt = None
            get_pipeline().end_session(st.session_state.session_id)
            if MODE == "live":
                _offline_fallback_pipeline().end_session(st.session_state.session_id)
            remove_session_files(st.session_state.session_id)
            st.session_state.upload_error = None
            st.session_state.session_id = uuid.uuid4().hex
            st.rerun()


HERO_LIVE = (
    "Ask questions about messy business data in plain English. A router picks the "
    "Google ADK agents each question needs (Data Scout, Analyst, Report Writer), "
    "powered by Gemini, and every figure in the answer is checked against the tool output."
)
HERO_SHORT = "Ask your data questions; every figure is checked."  # phones (E3)
HERO_OFFLINE = (
    "Ask questions about messy business data. The same routed ADK pipeline (Data Scout, "
    "Analyst, Report Writer) runs with deterministic stand-ins: pandas computations and "
    "fixed text templates, and every figure is checked against the tool output."
)


def render_hero() -> None:
    st.markdown(
        f"""
        <div class="if-hero">
          <h1>🔍 InsightForge</h1>
          <p class="if-long">{HERO_LIVE if MODE == "live" else HERO_OFFLINE}</p>
          <p class="if-short">{HERO_SHORT}</p>
          <div class="if-pills" style="margin-top:10px">
            <span class="if-pill">Google ADK</span>
            <span class="if-pill">Routed agents</span>
            <span class="if-pill">Figure check</span>
            <span class="if-pill">Guardrails</span>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


@st.cache_data(max_entries=64, show_spinner=False)
def file_summary(path: str, mtime: float) -> dict:
    """Header metrics for a file; cached per (path, mtime) so a rerun doesn't
    re-parse the file."""
    from agents.data_loader import load_dataframe

    _df, profile = load_dataframe(path)
    src = profile.get("source", {})
    return {
        "rows": profile["rows"],
        "cols": profile["cols"],
        "score": profile["quality_score"],
        "grade": profile["quality_grade"],
        "flags": len([f for f in profile["flags"] if "no major" not in f.lower()]),
        "sheet": src.get("sheet"),
        "sheets": list(src.get("sheets_available") or []),
    }


def render_file_panel() -> None:
    fp = st.session_state.file_path
    if not fp or not os.path.isfile(fp):
        return
    try:
        s = file_summary(fp, os.path.getmtime(fp))
    except Exception:
        return
    roles = file_roles(fp)
    st.markdown(file_bar(st.session_state.file_name or os.path.basename(fp), s["sheet"],
                         s["sheets"], roles.get("value_column")), unsafe_allow_html=True)
    st.markdown(metrics_html(s["rows"], s["cols"], s["score"], s["grade"], s["flags"]),
                unsafe_allow_html=True)


def render_empty_state() -> None:
    st.info("Upload a CSV/Excel file in the sidebar, or start with a sample:")
    cols = st.columns(len(SAMPLE_FILES))
    for col, (label, name) in zip(cols, SAMPLE_FILES.items()):
        if col.button(f"📄 {label}", key=f"main_sample_{name}"):
            use_file(str(project_root / name), f"{label} ({name})", name)
            st.rerun()
    st.caption("1. Pick a file · 2. Ask a question or tap an example · "
               "3. Read the answer, then open “How this was worked out” to see each agent's step.")


def render_example_prompts() -> None:
    st.caption("Try one of these:")
    examples = example_prompts(file_roles(st.session_state.file_path))
    with st.container(horizontal=True, key="if_examples", gap="small"):
        for i, (label, prompt) in enumerate(examples):
            if st.button(label, key=f"example_{i}"):
                st.session_state.queued_prompt = prompt
                st.rerun()


_UNESCAPED_DOLLAR = re.compile(r"(?<!\\)\$")


def clean_agent_text(text: str) -> str:
    """Make agent text safe to show with st.markdown.

    - Removes the chart placeholder the model sees instead of the image (a
      model told to return the tool output may repeat it word for word).
    - Escapes `$`, so two amounts like "$1,200 and $3,400" aren't rendered
      as a LaTeX formula.
    """
    text = text.replace(CHART_PLACEHOLDER, "").strip() or "(chart shown below)"
    return _UNESCAPED_DOLLAR.sub(r"\\$", text)


def clean_trace_text(text: str) -> str:
    """An earlier agent's reply or a replaced draft, as shown in "How this was
    worked out": the prompt-leak check applies there too (D1)."""
    text = clean_agent_text(text)
    return "(hidden by the prompt-leak check)" if prompt_leak(text) else text


def display_message(msg: dict) -> None:
    card = msg.get("card")
    if not card:
        st.markdown(msg["content"])
        for img in msg.get("images", []):
            st.image(img)
        return
    if card.get("note"):
        st.markdown(card["note"])
    st.markdown(card["html"], unsafe_allow_html=True)
    for img in msg.get("images", []):
        st.image(img)
    if card.get("rest"):
        st.markdown(card["rest"])
    with st.expander("How this was worked out"):
        st.markdown(card["how"])


def add_assistant(content: str, images=None, card=None) -> None:
    msg = {"role": "assistant", "content": content, "images": images or [], "card": card}
    st.session_state.messages.append(msg)
    with st.chat_message("assistant"):
        display_message(msg)


def build_card(result, note: str) -> tuple[str, dict]:
    """(export text, card) for one pipeline result."""
    _, final = result.sections[-1] if result.sections else ("router", "(no text returned)")
    raw = final.replace(CHART_PLACEHOLDER, "").strip() or "(chart shown below)"
    # Output guardrails (D1-D3): prompt leak, scope, sanitizer, PII.
    columns = file_roles(st.session_state.file_path).get("columns", [])
    raw, checks = guard_answer(raw, result.answer_check, result.evidence, columns,
                               session_hash(st.session_state.session_id), MODE,
                               st.session_state.file_path,
                               routed=bool(result.route.get("agents")))
    if not checks.sanitizer:
        st.warning("Output contained potentially unsafe content and was sanitized.")
    answer_raw, rest_raw = split_answer(raw)
    # card: HTML-escaped by card_html; rest: markdown with `$` escaped
    answer = _UNESCAPED_DOLLAR.sub(r"\\$", answer_raw)
    rest = _UNESCAPED_DOLLAR.sub(r"\\$", rest_raw)
    status = None if checks.replaced else (result.answer_check or {}).get("status")
    how = worked_out_md(result.route, result.steps, result.sections, result.answer_check,
                        result.superseded, clean=clean_trace_text)
    card = {
        "note": note,
        "html": card_html(answer_raw, status, result.route),
        "rest": rest,
        "how": sanitize_output(f"{how}\n\n{checks_line(checks.as_dict())}")[0],
    }
    route = " → ".join(AGENT_LABELS.get(a, a) for a in result.route.get("agents", [])) or "none"
    parts = [note, f"**Answer:** {answer}", rest,
             f"_Route: {result.route.get('intent')} ({route}); figure check: {status}_"]
    return "\n\n".join(p for p in parts if p), card


def process_prompt(prompt: str) -> None:
    prompt = (prompt or "").strip()
    if not prompt:
        return  # whitespace only: nothing to answer, no limit used
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    ok, length_msg = check_question_length(prompt, max_question_chars())
    if not ok:
        add_assistant(f"✋ {length_msg}")
        return

    is_safe, _reason = injection_guardrail.check(prompt)
    if not is_safe:
        # Still blocked before any agent runs. The reply doesn't repeat the
        # matched phrase, and the log line holds no text from the question.
        log_step({"event": "guardrail", "agent": "input_guardrail", "status": "blocked",
                  "check": "injection", "mode": MODE, "session": session_hash(st.session_state.session_id)})
        add_assistant(f"🛡️ {INJECTION_REPLY}")
        return
    allowed, limit_msg = rate_limiter.check(st.session_state.session_id,
                                            limit=rate_limit_per_min(MODE))
    if not allowed:
        add_assistant(f"⏳ {limit_msg}")
        return

    if not st.session_state.file_path:
        add_assistant("Please upload a file or pick a sample dataset in the sidebar first.")
        return

    sid, fp = st.session_state.session_id, st.session_state.file_path
    touch_session(sid)
    sweep_old_uploads(upload_ttl_seconds())
    pipeline = get_pipeline()
    pipeline.sweep_idle(session_ttl_seconds(), on_expire=remove_session_files)
    if MODE == "live":
        _offline_fallback_pipeline().sweep_idle(session_ttl_seconds())
    if not os.path.isfile(fp):
        st.session_state.file_path = st.session_state.file_label = None
        add_assistant("Your uploaded file has expired. Please upload it again or pick a sample.")
        return
    name = st.session_state.file_name
    with st.spinner("Routing the question and running the agents it needs..."):
        try:
            # Live mode: any failure (budget, model, or a bug) gives a labelled
            # offline answer. Only the exception type is logged.
            result, note = run_with_fallback(pipeline, get_offline_pipeline, sid, prompt, fp, name)
        except PipelineFailed:
            add_assistant(NO_ANSWER)
            return

    export, card = build_card(result, note)
    add_assistant(export, result.images, card)


def render_chat() -> None:
    render_hero()
    if MODE == "offline":
        st.info(OFFLINE_LABEL)
    if not st.session_state.file_path:
        render_empty_state()
    else:
        render_file_panel()
        render_example_prompts()
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            display_message(message)
    if st.session_state.queued_prompt:
        queued = st.session_state.queued_prompt
        st.session_state.queued_prompt = None
        process_prompt(queued)
    if prompt := st.chat_input("Ask about your data..."):
        process_prompt(prompt)


def main() -> None:
    initialize_session()
    render_sidebar()
    render_chat()


main()
