"""
Deterministic answer parts, built by code from the tool results (no model).

- headline(): the answer-card line for the quality, figures and chart
  routes (A1). Live and offline mode use the same code, so the headline is
  always the direct calculation; the model's text goes below it.
- not_available(): when the column a question needs doesn't exist (no
  numeric value column, no group column, no Yes/No column), say what is
  missing and list questions this file CAN answer, instead of guessing (A4).
- tidy(): wording clean-up of a final reply (A5): real line breaks instead
  of literal "\\n", no Markdown bold/italics around figures, no status or
  filler lines.

Figures come from the tools' printed text (agents/offline_answers.py
templates over agents/tools.py output). When the live model skipped a tool
the headline needs, the tool function is called here directly (code, not a
model call) and its output is added to the evidence the Verifier checks.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Optional

from agents import offline_answers as oa
from agents.columns import mentioned_columns, words

NOT_AVAILABLE_PREFIX = "This file has no "
COUNT_WORDS = {"count", "rows", "row", "records", "record", "many", "number"}
VALUE_WORDS = {"total", "sum", "average", "mean", "avg"}
FILLER_RE = re.compile(
    r"successfully (?:generated|completed|reviewed|created)|no further (?:steps|action)"
    r"|let me know if|hope this helps|feel free to", re.I)
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|_)(\$?-?[\d][\d,]*(?:\.\d+)?%?)\1")


# --------------------------------------------------------------------------- #
# Wording
# --------------------------------------------------------------------------- #
def tidy(text: str) -> str:
    """Final-reply clean-up (A5). Never changes a figure."""
    t = (text or "").replace("\\n", "\n")
    t = _EMPHASIS_RE.sub(r"\2", t)
    kept = [line for line in t.splitlines()
            if not (FILLER_RE.search(line) and not re.search(r"\d", line))]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def body_of(reply: str) -> str:
    """A reply without its own first 'Answer:' line (the headline replaces it)."""
    lines = (reply or "").strip().splitlines()
    for i, line in enumerate(lines):
        if line.strip():
            if re.match(r"^\W*answer\s*:", line.strip(), re.I):
                return "\n".join(lines[i + 1:]).strip()
            return "\n".join(lines[i:]).strip()
    return ""


def compose(headline_text: str, reply: str) -> str:
    """'Answer: <computed headline>' + the model's explanation below it."""
    body = tidy(body_of(reply))
    return "\n".join(p for p in (f"Answer: {headline_text}", body) if p)


# --------------------------------------------------------------------------- #
# Evidence lookups
# --------------------------------------------------------------------------- #
def _texts(evidence) -> list[str]:
    return [e for e in evidence or [] if isinstance(e, str)]


def report_text(evidence) -> Optional[str]:
    return next((t for t in _texts(evidence) if "DATA QUALITY SCORE:" in t), None)


def analysis_texts(evidence) -> list[str]:
    return [t for t in _texts(evidence)
            if t.startswith("DATA SCOUT REPORT\n") or "-LEVEL BREAKDOWN (" in t
            or "RATE BREAKDOWN:" in t]


def chart_text(evidence) -> Optional[str]:
    return next((t for t in _texts(evidence) if "Plotted values (" in t), None)


def _context(file_path: str, file_name: Optional[str]):
    """A tool_context stand-in: the tools read only this file and show its name."""
    return SimpleNamespace(state={"file_path": file_path, "file_name": file_name})


def _run_tool(fn, file_path: str, file_name: Optional[str], **args) -> str:
    from security.guardrails import injection_guardrail

    out = fn(file_name or "", tool_context=_context(file_path, file_name), **args)
    return injection_guardrail.redact(out)[0]


TOOL_ERRORS = ("SECURITY_ERROR", "PROCESSING_ERROR", "ERROR")
READ_FAILED = "The file could not be read"
CHART_PLACEHOLDER = "Chart generated and shown to the user. (Image omitted from model context.)"

# The tool each agent must run on each route for the answer to be checkable
# (L1/L2). The Writer has no tools.
REQUIRED_TOOLS: dict[str, dict[str, str]] = {
    "quality": {"data_scout": "data_quality_report"},
    "stats": {"data_scout": "data_quality_report", "analyst": "analyze_csv"},
    "chart": {"data_scout": "data_quality_report", "analyst": "generate_chart"},
    "summary": {"data_scout": "data_quality_report", "analyst": "analyze_csv"},
}
# Tools the flow runs in code when the agent skipped them. A chart is not
# drawn by code: a skipped generate_chart leaves the answer unverifiable.
BACKSTOP_TOOLS = ("data_quality_report", "analyze_csv")


def run_backstop(tool: str, file_path: str, file_name: Optional[str],
                 state: dict) -> tuple[str, dict]:
    """(tool output, state it wrote) for a route tool the agent skipped (L1).

    The tool function runs in code (no model call) with a stand-in context
    whose state starts from `state`, so scout_result / analyst_result are
    written the same way an ADK tool call writes them."""
    from agents import tools
    from security.guardrails import injection_guardrail

    ctx = SimpleNamespace(state={**state, "file_path": file_path, "file_name": file_name})
    out = getattr(tools, tool)(file_name or "", tool_context=ctx)
    written = {k: v for k, v in ctx.state.items() if k not in ("file_path", "file_name")}
    return injection_guardrail.redact(out)[0], written


def _failed(text: Optional[str]) -> Optional[str]:
    """'The file could not be read: <tool message>' when a tool output is an error."""
    if text and text.startswith(TOOL_ERRORS):
        reason = text.split(":", 1)[1].strip() if ":" in text else text
        return f"{READ_FAILED}: {reason.splitlines()[0] if reason else 'unknown error'}"
    return None


def _first_line(reply: str) -> str:
    first = (reply or "").strip().splitlines()[0] if (reply or "").strip() else ""
    return re.sub(r"^Answer:\s*", "", first).strip()


# --------------------------------------------------------------------------- #
# Headlines
# --------------------------------------------------------------------------- #
def headline(intent: str, question: str, roles: dict, evidence, file_path: str,
             file_name: Optional[str] = None, chart: Optional[dict] = None
             ) -> tuple[Optional[str], list[str]]:
    """(headline, extra tool outputs computed here) for a route; (None, [])
    for routes that keep the model's own headline (summary)."""
    from agents import tools

    extra: list[str] = []
    if intent == "quality":
        report = report_text(evidence)
        if report is None:
            report = _run_tool(tools.data_quality_report, file_path, file_name)
            if _failed(report):
                return _failed(report), extra
            extra.append(report)
        return _first_line(oa.scout_answer(question, report)), extra
    if intent == "stats":
        texts = analysis_texts(evidence)
        if not any(t.startswith("DATA SCOUT REPORT\n") for t in texts):
            computed = _run_tool(tools.analyze_csv, file_path, file_name)
            if _failed(computed):
                return _failed(computed), extra
            extra.append(computed)
            texts = [computed, *texts]
        plan = oa.stats_plan(question, roles, "\n".join(texts))
        if plan:
            computed = _run_tool(tools.group_breakdown, file_path, file_name,
                                 group_column=plan.group, measure_column=plan.measure or "")
            if not computed.startswith(("ERROR", "SECURITY_ERROR", "PROCESSING_ERROR")):
                extra.append(computed)
                texts.append(computed)
        return _first_line(oa.stats_answer(question, roles, texts)), extra
    if intent == "chart":
        note = chart_text(evidence)
        if note is None or not chart:
            return "No chart could be drawn from this file for that question.", extra
        args = {"chart_type": chart.get("type", "bar"), "x_column": chart.get("x"),
                "y_column": chart.get("y") or "count"}
        return _first_line(oa.chart_answer(note, args)), extra
    return None, extra


# --------------------------------------------------------------------------- #
# Spelling variants (C2)
# --------------------------------------------------------------------------- #
def variant_note(intent: str, question: str, roles: dict, scout: Optional[dict],
                 analyst: Optional[dict], final: str) -> str:
    """'Note: <col> has spelling variants (e.g. HEADSET / Headset); totals are
    per spelling.' for the group column(s) this answer is about. The data is
    never merged. Empty when there is nothing to note."""
    variants = (scout or {}).get("variants") or {}
    if not variants or intent not in ("stats", "chart", "summary"):
        return ""
    analyst = analyst or {}
    used: list[str] = []
    if intent == "chart":
        used = [(analyst.get("chart") or {}).get("x")]
    else:
        group = oa._group_from_question(question, roles) if intent == "stats" else None
        if group:
            used = [group]
        else:  # the groups whose top item the answer names
            used = [b["group"] for b in analyst.get("breakdowns") or []
                    if b.get("top") and b["top"] in (final or "")]
    notes = []
    for col in dict.fromkeys(c for c in used if c in variants):
        shown = " / ".join(variants[col][:2])
        notes.append(f"Note: {col} has spelling variants (e.g. {shown}); totals are per spelling.")
    return "\n".join(notes)


# --------------------------------------------------------------------------- #
# Not available (A4)
# --------------------------------------------------------------------------- #
def suggestions(roles: dict, limit: int = 3) -> list[str]:
    """Questions this file can answer, from its detected columns."""
    groups = list(roles.get("groups") or [])
    value = roles.get("value_column")
    measures = list(roles.get("measures") or [])
    flags = [f for f in roles.get("flags") or [] if f not in measures]
    out = ["What is the data quality of this file?"]
    if groups and value:
        out.append(f"Which {groups[0]} has the highest {value}?")
    if groups and flags:
        out.append(f"What is the {flags[-1]} rate by {groups[0]}?")
    if groups:
        out.append(f"How many rows are there by {groups[0]}?")
    if measures:
        out.append(f"What is the average {measures[0]}?")
    out.append("Write an executive summary of this data")
    return list(dict.fromkeys(out))[:limit]


def _message(missing: str, roles: dict) -> str:
    cols = [str(c) for c in roles.get("columns") or []]
    shown = ", ".join(cols[:8]) + (f", ... ({len(cols)} in total)" if len(cols) > 8 else "")
    lines = [f"Answer: {NOT_AVAILABLE_PREFIX}{missing}, so I can't answer that without "
             "guessing a column.",
             f"Its columns: {shown or 'none'}.", "Questions this file can answer:"]
    lines += [f"- {q}" for q in suggestions(roles)]
    return "\n".join(lines)


def not_available(intent: str, question: str, roles: dict) -> Optional[str]:
    """A plain 'not available' reply when the needed column doesn't exist."""
    from agents.offline_llm import chart_columns_from_roles

    if not roles or not roles.get("columns"):
        return None
    if intent in ("stats", "chart") and roles.get("rows") == 0:
        return _message("data rows (only a header row)", roles)
    q = set(words(question))
    if intent == "stats":
        group = oa._group_from_question(question, roles)
        if q & oa.RATE:
            if not oa._flag_from_question(question, roles):
                return _message("Yes/No (or 0/1) column to compute a rate from", roles)
            if group is None and q & {"by", "per", "which"}:
                return _message("group column (text with a few repeated values) to split "
                                "the rate by", roles)
            return None
        superlative = bool(q & (oa.HIGH | oa.LOW))
        if group is None and ("which" in q or (superlative and q & {"by", "per"})):
            return _message("group column (text with a few repeated values, like a region "
                            "or category)", roles)
        mentioned = mentioned_columns(question, roles.get("columns") or [])
        named = [c for c in roles.get("measures") or [] if c in mentioned]
        if (superlative or q & VALUE_WORDS) and not (q & COUNT_WORDS) \
                and not named and not roles.get("value_column"):
            if group is None and not roles.get("measures"):
                return _message("numeric value column (like amount, sales or price)", roles)
            if group is not None:
                return _message("numeric value column (like amount, sales or price) to "
                                f"compare {group} by", roles)
        return None
    if intent == "chart":
        x, _y = chart_columns_from_roles(question, roles)
        if not x:
            return _message("column to put on the chart's axis (a group column with a few "
                            "repeated values, or a date column)", roles)
    return None
