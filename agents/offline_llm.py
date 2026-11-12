"""
Offline demo mode: deterministic stand-ins for the three pipeline agents.

When no Gemini key is set, each pipeline agent gets an `OfflineLlm` instead of
Gemini. The ADK pipeline itself is unchanged: the same router, the same agents
and the same tools through ADK. Only the "model" differs:

- it reads its router task and the earlier agents' handoffs from its
  rendered instruction (the same session-state text the live model gets),
- it picks tool calls with fixed keyword rules, and
- it writes answer-first replies from fixed templates filled with the tool
  outputs (agents/offline_answers.py).

No language model is involved, and nothing here generates free text.
"""

from __future__ import annotations

import re
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from agents import offline_answers as oa
from agents.handoff import ANALYST_HEADER, SCOUT_HEADER, roles_from_handoff
from agents.pipeline_prompts import TASKS

OFFLINE_LABEL = (
    "Offline demo mode: no language model is used. Each pipeline step runs "
    "fixed rules and text templates over pandas computations."
)


# --------------------------------------------------------------------------- #
# Reading the request
# --------------------------------------------------------------------------- #
def _texts(content: types.Content) -> list[str]:
    return [p.text for p in (content.parts or []) if p.text]


def _current_turn(llm_request) -> tuple[str, str, list[types.Content]]:
    """(question, file name, contents since the current question)."""
    contents = list(llm_request.contents or [])
    for i in range(len(contents) - 1, -1, -1):
        for t in _texts(contents[i]):
            if "(File:" in t and not t.lstrip().startswith("For context"):
                question, _, rest = t.partition("(File:")
                return question.strip(), rest.rsplit(")", 1)[0].strip(), contents[i + 1:]
    # An agent that starts after another agent's reply (include_contents="none")
    # has no user message in its contents; its instruction carries the question.
    m = _QUESTION_LINE.search(system_text(llm_request))
    if m:
        return m.group("q").strip(), m.group("f").strip(), contents
    return "", "", contents


_QUESTION_LINE = re.compile(r"^The user's question: (?P<q>.*) \(File: (?P<f>[^\n]*)\)$", re.M)


def _tool_results(turn: list[types.Content]) -> dict[str, str]:
    out: dict[str, str] = {}
    for c in turn:
        for p in c.parts or []:
            if p.function_response:
                resp = p.function_response.response or {}
                out[p.function_response.name] = str(resp.get("result", resp))
    return out


def system_text(llm_request) -> str:
    """The rendered instruction (static prompt + pipeline suffix with state)."""
    si = getattr(llm_request.config, "system_instruction", None) if llm_request.config else None
    if si is None:
        return ""
    if isinstance(si, str):
        return si
    parts = getattr(si, "parts", None) or []
    return "".join(getattr(p, "text", "") or "" for p in parts)


def _section(text: str, header: str) -> str:
    """The handoff block that starts with `header`: its '- ' / '  - ' lines."""
    if header not in text:
        return ""
    block = text.split(header, 1)[1]
    lines = [header]
    for line in block.splitlines()[1:]:
        if not line.startswith(("- ", "  ")):
            break
        lines.append(line)
    return "\n".join(lines)


def _last_call_args(llm_request, name: str) -> dict[str, Any]:
    for c in reversed(llm_request.contents or []):
        for p in c.parts or []:
            if p.function_call and p.function_call.name == name:
                return dict(p.function_call.args or {})
    return {}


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
    """(x, y) for a chart on a file (reads the file once for its column roles)."""
    from agents.columns import file_roles

    return chart_columns_from_roles(question, file_roles(file_path))


def chart_columns_from_roles(question: str, roles: dict) -> tuple[str, str]:
    """(x, y) for a chart, by fixed rules (see agents/columns.py).

    y: a measure named in the question, else the units column if the question
    says units/quantity, else the value column (revenue, sales, amount, ...
    synonyms), else "count". x: a group column named in the question, else
    another non-ID column named in it, else a role word (region, product,
    date), else a date column for line charts, else the best group column.
    ID-like columns are never chosen.
    """
    from agents import columns as cr

    cols = list(roles.get("columns") or [])
    measures = list(roles.get("measures") or [])
    mentioned = cr.mentioned_columns(question, cols)
    qw = set(cr.words(question))
    kind = chart_type_for(question)

    if kind == "scatter":
        nums = [c for c in mentioned if c in measures] + [c for c in measures if c not in mentioned]
        if len(nums) >= 2:
            return nums[0], nums[1]

    y = next((c for c in mentioned if c in measures), None)
    if y is None and qw & set(cr.ROLE_SYNONYMS["units"]):
        y = cr.role_from_names(measures, "units")
    if y is None:
        y = roles.get("value_column") or "count"

    ids = set(roles.get("ids") or [])
    usable = [c for c in cols if c not in ids and c not in measures and c != y]
    groups_named = [c for c in mentioned if c in (roles.get("groups") or [])]
    x = next((c for c in groups_named + mentioned if c in usable), None)
    if x is None:
        for role in ("region", "product", "date"):
            col = cr.role_from_names(usable, role)
            if col and qw & set(cr.ROLE_SYNONYMS[role]):
                x = col
                break
    if x is None and kind == "line":
        x = next((c for c in usable if c in (roles.get("dates") or [])), None)
    if x is None:
        # never guess: a group column, or (for a line chart) a date column, or nothing
        groups = [g for g in roles.get("groups") or [] if g in usable]
        x = groups[0] if groups else ""
    return x, y


# --------------------------------------------------------------------------- #
# The stand-in model
# --------------------------------------------------------------------------- #
def _is_error(report: str) -> bool:
    return report.startswith(("SECURITY_ERROR", "PROCESSING_ERROR", "ERROR"))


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
        question, file_name, turn = _current_turn(llm_request)
        results = _tool_results(turn)
        system = system_text(llm_request)
        if self.role == "data_scout":
            return self._scout(question, file_name, results, system)
        if self.role == "analyst":
            return self._analyst(llm_request, question, file_name, results, system)
        if self.role == "report_writer":
            handoffs = "\n".join(filter(None, [_section(system, SCOUT_HEADER),
                                               _section(system, ANALYST_HEADER)]))
            return _say(oa.writer_summary(handoffs))
        return _say(f"Unknown offline role: {self.role}")

    @staticmethod
    def _scout(question, file_name, results, system) -> types.Content:
        if "data_quality_report" not in results:
            return _call("data_quality_report", file_path=file_name)
        report = results["data_quality_report"]
        if _is_error(report):
            return _say(f"Could not profile the file. Tool message: {report}")
        if TASKS["scout_short"] in system:
            return _say(oa.scout_short(report))
        if TASKS["scout_full"] in system:
            return _say("Data profile:\n" + "\n".join(oa.scout_bullets(oa.parse_profile(report))))
        return _say(oa.scout_answer(question, report))  # final step (or no task: standalone)

    @staticmethod
    def _analyst(llm_request, question, file_name, results, system) -> types.Content:
        roles = roles_from_handoff(_section(system, SCOUT_HEADER))
        if TASKS["analyst_chart_final"] in system:
            if "generate_chart" not in results:
                x, y = chart_columns_from_roles(question, roles)
                if not roles["columns"] or not x:
                    return _say("No chart could be drawn: the file has no group or date "
                                "column for the axis.")
                return _call("generate_chart", file_path=file_name, x_column=x, y_column=y,
                             chart_type=chart_type_for(question))
            note = results["generate_chart"]
            if _is_error(note):
                return _say(f"The generate_chart step failed. Tool message: {note}")
            return _say(oa.chart_answer(note, _last_call_args(llm_request, "generate_chart")))
        if "analyze_csv" not in results:
            return _call("analyze_csv", file_path=file_name)
        analysis = results["analyze_csv"]
        if _is_error(analysis):
            return _say(f"The analyze_csv step failed. Tool message: {analysis}")
        if TASKS["analyst_for_summary"] in system:
            return _say(oa.analyst_summary_bullets(analysis))
        if "group_breakdown" not in results:
            plan = oa.stats_plan(question, roles, analysis)
            if plan:
                return _call("group_breakdown", file_path=file_name, group_column=plan.group,
                             measure_column=plan.measure or "")
        texts = [analysis] + [results[k] for k in ("group_breakdown",) if k in results
                              and not _is_error(results[k])]
        return _say(oa.stats_answer(question, roles, texts))

    async def generate_content_async(self, llm_request, stream: bool = False):
        yield LlmResponse(content=self.respond(llm_request))


def offline_models() -> dict[str, OfflineLlm]:
    return {r: OfflineLlm(model=f"offline-{r}", role=r)
            for r in ("data_scout", "analyst", "report_writer")}
