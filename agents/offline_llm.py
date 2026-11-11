"""
Offline demo mode: deterministic stand-ins for the three pipeline agents.

When no Gemini key is set, each pipeline agent gets an `OfflineLlm` instead of
Gemini. The ADK pipeline itself is unchanged: the same agents run in the same
order and call the same tools through ADK. Only the "model" differs:

- it picks tool calls with fixed keyword rules, and
- it writes replies from fixed templates filled with the tool outputs
  (pandas computations).

No language model is involved, and nothing here generates free text.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

OFFLINE_LABEL = (
    "Offline demo mode: no language model is used. Each pipeline step runs "
    "fixed rules and text templates over pandas computations."
)

CHART_WORDS = ("chart", "graph", "plot", "visualize", "visualise", "histogram", "scatter")
DATA_WORDS = (
    "data", "file", "dataset", "table", "quality", "score", "grade", "missing", "null",
    "duplicate", "row", "column", "schema", "type", "profile", "clean", "summary",
    "summarize", "summarise", "overview", "report", "executive", "insight", "trend",
    "total", "sum", "average", "mean", "median", "min", "max", "count", "how many",
    "revenue", "sales", "amount", "price", "units", "quantity", "product", "region",
    "customer", "order", "status", "breakdown", "top", "best", "worst", "highest", "lowest",
) + CHART_WORDS
OUT_OF_SCOPE = (
    "Out of scope: offline demo mode only answers questions about the loaded "
    "file's data (quality, size, totals, breakdowns, charts)."
)

# --------------------------------------------------------------------------- #
# Reading the request
# --------------------------------------------------------------------------- #
def _texts(content: types.Content) -> list[str]:
    return [p.text for p in (content.parts or []) if p.text]


def _current_turn(llm_request) -> tuple[str, str, list[types.Content]]:
    """(question, file_path, contents since the current question)."""
    contents = list(llm_request.contents or [])
    for i in range(len(contents) - 1, -1, -1):
        for t in _texts(contents[i]):
            if "(File:" in t and not t.lstrip().startswith("For context"):
                question, _, rest = t.partition("(File:")
                return question.strip(), rest.rsplit(")", 1)[0].strip(), contents[i + 1:]
    return "", "", contents


def _tool_results(turn: list[types.Content]) -> dict[str, str]:
    out: dict[str, str] = {}
    for c in turn:
        for p in c.parts or []:
            if p.function_response:
                resp = p.function_response.response or {}
                out[p.function_response.name] = str(resp.get("result", resp))
    return out


_DATA_WORD_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in DATA_WORDS) + r")(?:s|es)?\b", re.I
)


def in_scope(question: str, columns: Optional[list[str]] = None) -> bool:
    """Whole-word match on data vocabulary (so 'summer' doesn't match 'sum')."""
    if _DATA_WORD_RE.search(question or ""):
        return True
    q = (question or "").lower()
    return any(re.search(rf"\b{re.escape(c.lower())}\b", q) for c in (columns or []))


# --------------------------------------------------------------------------- #
# Chart column choice (fixed rules)
# --------------------------------------------------------------------------- #
def chart_type_for(question: str) -> str:
    from agents.columns import words

    w = set(words(question))
    if w & {"line", "trend", "trends", "over"}:
        return "line"
    if w & {"scatter", "correlation", "vs", "versus"}:
        return "scatter"
    return "bar"


def choose_chart_columns(question: str, file_path: str) -> tuple[str, str]:
    """(x, y) for a chart, by fixed rules (see agents/columns.py).

    y: a measure named in the question, else the value column (revenue,
    sales, amount, ... synonyms), else "count". x: a non-ID column named in
    the question, else a role word (region, product, date), else the best
    group column. ID-like columns are never chosen.
    """
    import pandas as pd

    from agents import columns as cr
    from agents.data_loader import load_dataframe

    df, _ = load_dataframe(file_path)
    measures = cr.measure_columns(df)
    mentioned = cr.mentioned_columns(question, df.columns)
    qw = set(cr.words(question))
    kind = chart_type_for(question)

    if kind == "scatter":
        nums = [c for c in mentioned if c in measures] + [c for c in measures if c not in mentioned]
        if len(nums) >= 2:
            return nums[0], nums[1]

    y = next((c for c in mentioned if c in measures), None)
    if y is None and qw & set(cr.ROLE_SYNONYMS["units"]):
        y = cr.role_column(df, "units")
    if y is None:
        y = cr.value_column(df) or "count"

    usable = [c for c in df.columns if not cr.is_id_like(df, c) and c not in measures and c != y]
    x = next((c for c in mentioned if c in usable), None)
    if x is None:
        for role in ("region", "product", "date"):
            col = cr.role_column(df, role)
            if col in usable and qw & set(cr.ROLE_SYNONYMS[role]):
                x = col
                break
    if x is None and kind == "line":
        x = next((c for c in usable if pd.api.types.is_datetime64_any_dtype(df[c])), None)
    if x is None:
        groups = cr.group_columns(df)
        x = groups[0] if groups else (usable[0] if usable else df.columns[0])
    return x, y


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #
def _is_error(report: str) -> bool:
    return report.startswith(("SECURITY_ERROR", "PROCESSING_ERROR", "ERROR"))


def scout_reply(report: str) -> str:
    if _is_error(report):
        return f"Could not profile the file. Tool message: {report}"
    score = re.search(r"DATA QUALITY SCORE:\s*(.+)", report)
    size = re.search(r"Rows:\s*([\d,]+)\s*\|\s*Columns:\s*(\d+)", report)
    flags = re.findall(r"^\s*-\s+(.+)$", report.split("FLAGS", 1)[-1], flags=re.M)
    lines = ["Data profile (robust loader):"]
    if score:
        lines.append(f"- Data quality score: {score.group(1).strip()}")
    if size:
        lines.append(f"- Rows: {size.group(1)} | Columns: {size.group(2)}")
    lines += [f"- Flag: {f.strip()}" for f in flags]
    return "\n".join(lines)


def analyst_reply(tool: str, report: str, args: dict[str, Any]) -> str:
    if _is_error(report):
        return f"The {tool} step failed. Tool message: {report}"
    if tool == "generate_chart":
        return (f"Chart: {args.get('y_column')} by {args.get('x_column')} "
                f"({args.get('chart_type', 'bar')} chart), shown below.")
    keep = []
    for line in report.splitlines():
        s = line.strip()
        if not s or set(s) <= set("=-") or s.startswith(("Data Types:", "Missing Breakdown:",
                                                          "DATA SCOUT REPORT", "File:")):
            continue
        keep.append(f"- {s}" if not s.isupper() else f"\n{s.title()}:")
    return "Statistics (pandas):\n" + "\n".join(keep)


_SAID_RE = re.compile(r"^\[(\w+)\] said: ", re.S)


def _agent_replies(turn: list[types.Content]) -> str:
    """Text of the earlier agents' replies only.

    ADK shows other agents' events to this agent as "For context:" text
    parts. Their tool results arrive there as a Python dict repr
    ("[analyst] `analyze_csv` tool returned result: {'result': '...\\n...'}"),
    with escaped newlines; parsing that would leak raw tool text into the
    summary. Only "[agent] said: ..." parts are used.
    """
    out = []
    for c in turn:
        for t in _texts(c):
            m = _SAID_RE.match(t)
            if m:
                out.append(t[m.end():])
    return "\n".join(out)


def writer_reply(turn: list[types.Content]) -> str:
    context = _agent_replies(turn)
    if OUT_OF_SCOPE in context:
        return OUT_OF_SCOPE
    picks = []
    for label, pattern in [
        ("Data quality score", r"Data quality score:\s*([^\n]+)"),
        ("Size", r"(Rows:\s*[\d,]+\s*\|\s*Columns:\s*\d+)"),
        ("Missing or unreadable values (total)", r"Missing Values \(Total\):\s*([^\n]+)"),
    ]:
        m = re.search(pattern, context)
        if m:
            picks.append(f"- {label}: {m.group(1).strip()}")
    picks += [f"- {m.group(1).strip()}"
              for m in re.finditer(r"^- (Top [^:\n]+ by [^:\n]+:[^\n]+)$", context, re.M)]
    picks += [f"- Flag: {f.strip()}" for f in re.findall(r"Flag:\s*([^\n]+)", context)]
    chart = re.search(r"(Chart: [^\n]+)", context)
    if chart:
        picks.append(f"- {chart.group(1).strip()}")
    if not picks:
        return "Template summary: no figures were produced by the earlier steps."
    return ("Template summary (fixed wording; figures copied from the steps above):\n"
            + "\n".join(dict.fromkeys(picks)))


# --------------------------------------------------------------------------- #
# The stand-in model
# --------------------------------------------------------------------------- #
def _call(name: str, **args: Any) -> types.Content:
    return types.Content(role="model", parts=[
        types.Part(function_call=types.FunctionCall(name=name, args=args))])


def _say(text: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=text)])


class OfflineLlm(BaseLlm):
    """Deterministic stand-in for one pipeline agent (no network, no LLM)."""

    model: str = "offline"
    role: str

    def respond(self, llm_request) -> types.Content:
        question, file_path, turn = _current_turn(llm_request)
        results = _tool_results(turn)
        if not in_scope(question):
            return _say(OUT_OF_SCOPE)
        if self.role == "data_scout":
            if "data_quality_report" not in results:
                return _call("data_quality_report", file_path=file_path)
            return _say(scout_reply(results["data_quality_report"]))
        if self.role == "analyst":
            if any(w in question.lower() for w in CHART_WORDS):
                if "generate_chart" not in results:
                    try:
                        x, y = choose_chart_columns(question, file_path)
                    except Exception as e:  # unreadable file: report, don't crash
                        return _say(f"The chart step failed: {type(e).__name__}.")
                    return _call("generate_chart", file_path=file_path, x_column=x,
                                 y_column=y, chart_type=chart_type_for(question))
                args = _last_call_args(llm_request, "generate_chart")
                return _say(analyst_reply("generate_chart", results["generate_chart"], args))
            if "analyze_csv" not in results:
                return _call("analyze_csv", file_path=file_path)
            return _say(analyst_reply("analyze_csv", results["analyze_csv"], {}))
        if self.role == "report_writer":
            return _say(writer_reply(turn))
        return _say(f"Unknown offline role: {self.role}")

    async def generate_content_async(self, llm_request, stream: bool = False):
        yield LlmResponse(content=self.respond(llm_request))


def _last_call_args(llm_request, name: str) -> dict[str, Any]:
    for c in reversed(llm_request.contents or []):
        for p in c.parts or []:
            if p.function_call and p.function_call.name == name:
                return dict(p.function_call.args or {})
    return {}


def offline_models() -> dict[str, OfflineLlm]:
    return {r: OfflineLlm(model=f"offline-{r}", role=r)
            for r in ("data_scout", "analyst", "report_writer")}
