"""
InsightForge in-process ADK pipeline.

The Streamlit app runs a custom ADK orchestrator agent (agents/flow.py) that
routes each question with fixed rules and then runs only the agents needed:

    quality   -> Data Scout
    stats     -> Data Scout (short) -> Analyst
    chart     -> Data Scout (short) -> Analyst
    summary   -> Data Scout -> Analyst -> Report Writer
    off-topic -> no agent (fixed scope reply)

through an ADK Runner with an in-memory session service, in the same process
as the UI (no separate server). Every step is a real ADK agent turn; tools run
as ADK tool calls. The LLM-routed Orchestrator (`agents.root_agent`) is kept
unchanged for `adk web` / `adk run`.

Chart handling: `generate_chart` returns a base64 PNG. A plugin moves that
image out of the tool result before it is sent back to the model (it would
otherwise put ~100 KB of base64 into the model context) and hands the bytes
to the UI instead.
"""

from __future__ import annotations

import asyncio
import base64
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from google.adk import Runner
from google.adk.agents.run_config import RunConfig
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agents.analyst import build_analyst
from agents.answers import CHART_PLACEHOLDER
from agents.data_scout import build_data_scout
from agents.flow import FLOW_NAME, InsightForgeFlow
from agents.pipeline_prompts import PIPELINE_SUFFIX
from agents.report_writer import build_report_writer
from agents.settings import (
    global_llm_calls_per_day,
    global_llm_calls_per_min,
    max_llm_calls_per_question,
    validate_limits,
)
from agents.tools import fmt_value, group_breakdown
from agents.tracing import TracePlugin
from security.guardrails import GlobalLlmBudget, injection_guardrail

APP_NAME = "insightforge"
PIPELINE_AGENTS = ("data_scout", "analyst", "report_writer")
ROUTER = "router"  # section label for the flow's own scope reply
# Session-state keys that belong to one question (schema: agents/handoff.py).
QUESTION_STATE_KEYS = (
    "question", "file_path", "file_name", "route", "scout_result", "analyst_result",
    "evidence", "scout_handoff", "analyst_handoff", "scout_task", "analyst_task",
    "writer_task", "verifier_feedback", "answer_check", "final_answer", "tool_backstop",
)
IMAGE_PREFIX = "data:image/png;base64,"


def build_pipeline(models: Optional[dict[str, Any]] = None,
                   request_config: Optional[Any] = None) -> InsightForgeFlow:
    """Build a fresh routed pipeline (Scout, Analyst, Writer as sub-agents).

    `models` maps agent name to a model (a model name or an ADK BaseLlm);
    missing entries use the configured Gemini model. `request_config` (a
    GenerateContentConfig, e.g. with a timeout) is given to every agent.
    """
    m = models or {}
    extra = {"generate_content_config": request_config} if request_config is not None else {}
    # No agent sees earlier questions (L1): with include_contents="none" ADK
    # sends only the current turn (from the user message, or from the last
    # reply of another agent, plus this agent's own tool calls). The Analyst
    # and Writer read the question and the earlier agents' findings from
    # session state (see agents/handoff.py), not the transcript.
    return InsightForgeFlow(
        name=FLOW_NAME,
        sub_agents=[
            build_data_scout(m.get("data_scout"), PIPELINE_SUFFIX["data_scout"],
                             include_contents="none", **extra),
            build_analyst(m.get("analyst"), PIPELINE_SUFFIX["analyst"],
                          extra_tools=[group_breakdown], include_contents="none", **extra),
            build_report_writer(m.get("report_writer"), PIPELINE_SUFFIX["report_writer"],
                                include_contents="none", **extra),
        ],
    )


def add_evidence(tool_context, text: str) -> None:
    """Append one tool output (as the model saw it) to this question's evidence."""
    tool_context.state["evidence"] = [*(tool_context.state.get("evidence") or []), text]


def chart_note(tool_context) -> str:
    """Placeholder the model sees instead of the image, plus the plotted values."""
    chart = (tool_context.state.get("analyst_result") or {}).get("chart") or {}
    values = chart.get("values") or {}
    if not values:
        return CHART_PLACEHOLDER
    shown = "; ".join(f"{k}: {fmt_value(v, chart.get('y'), chart.get('kind', 'total'))}"
                      for k, v in values.items())
    note = (f"{CHART_PLACEHOLDER}\nPlotted values ({chart.get('what')} by {chart['x']}, "
            f"largest first): {shown}")
    return injection_guardrail.redact(note)[0]


def make_pipeline(mode: Optional[str] = None, **kwargs: Any) -> "InsightForgePipeline":
    """Pipeline for the current mode: Gemini ('live') or stand-ins ('offline')."""
    from agents.settings import get_mode

    mode = mode or get_mode()
    if mode == "offline":
        from agents.offline_llm import offline_models

        kwargs["models"] = offline_models()
    else:
        from agents.models import live_models, request_config

        kwargs.setdefault("models", live_models())
        kwargs.setdefault("request_config", request_config())
    return InsightForgePipeline(mode=mode, **kwargs)


class PipelineFailed(Exception):
    """No answer could be made, not even offline (the app shows NO_ANSWER)."""


def run_with_fallback(primary: "InsightForgePipeline", offline_factory, session_id: str,
                      question: str, file_path: str,
                      file_name: Optional[str] = None) -> tuple["PipelineResult", str]:
    """(result, note): run `primary`; in live mode ANY failure answers offline.

    - budget used up -> offline, labelled with budget_note
    - model failure (quota, 5xx, timeout, network) -> offline, failure_note
    - any other exception (a bug) -> offline, INTERNAL_NOTE; only the
      exception type is logged
    Offline mode has nothing to fall back to: an exception there, or in the
    offline fallback itself, raises PipelineFailed.
    """
    from agents.models import (
        INTERNAL_NOTE,
        UNVERIFIABLE_NOTE,
        budget_note,
        failure_note,
        is_model_failure,
    )
    from agents.tracing import log_step, session_hash
    from security.guardrails import BudgetExceeded

    try:
        result = primary.run(session_id, question, file_path, file_name)
        if primary.mode != "live" or not result.route.get("agents"):
            return result, ""  # offline, or no agent ran (off-topic / not available)
        # A3 / L3: a live answer on an in-scope route that fails any check
        # (figures, attribution, prompt leak, scope) -> the direct calculation
        if (result.answer_check or {}).get("unverifiable"):
            agent, check = "verifier", None
        else:
            agent, check = "output_guardrail", failed_output_check(result, file_path)
            if check is None:
                return result, ""
        log_step({"event": "fallback", "agent": agent, "mode": "live", "count": 1,
                  "check": check, "session": session_hash(session_id)})
        note = UNVERIFIABLE_NOTE
    except BudgetExceeded as e:
        note = budget_note(e.kind)
    except Exception as e:
        log_step({"event": "fallback", "agent": "pipeline", "mode": primary.mode,
                  "error_type": type(e).__name__, "session": session_hash(session_id)})
        if primary.mode != "live":
            raise PipelineFailed(type(e).__name__) from e
        note = failure_note(e) if is_model_failure(e) else INTERNAL_NOTE
    try:
        return offline_factory().run(session_id, question, file_path, file_name), note
    except Exception as e:
        log_step({"event": "fallback", "agent": "pipeline", "mode": "offline",
                  "error_type": type(e).__name__, "session": session_hash(session_id)})
        raise PipelineFailed(type(e).__name__) from e


def failed_output_check(result: "PipelineResult", file_path: str) -> Optional[str]:
    """The output check (prompt_leak / scope) the final answer fails, or None."""
    from agents.columns import file_roles
    from security.output_checks import answer_fails

    final = result.sections[-1][1] if result.sections else ""
    final = final.replace(CHART_PLACEHOLDER, "").strip()
    return answer_fails(final, result.evidence, file_roles(file_path).get("columns", []),
                        file_path, result.answer_check)


class ChartCapturePlugin(BasePlugin):
    """Takes chart images out of tool results and keeps them for the UI."""

    def __init__(self) -> None:
        super().__init__(name="chart_capture")
        self._images: dict[str, list[bytes]] = {}
        self._lock = threading.Lock()

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        value = result.get("result") if isinstance(result, dict) else result
        if isinstance(value, str) and value.startswith(IMAGE_PREFIX):
            data = base64.b64decode(value[len(IMAGE_PREFIX):])
            with self._lock:
                self._images.setdefault(tool_context.invocation_id, []).append(data)
            note = chart_note(tool_context)
            add_evidence(tool_context, note)
            return {"result": note}
        return None

    def pop_images(self, invocation_id: str) -> list[bytes]:
        with self._lock:
            return self._images.pop(invocation_id, [])


class ToolResultPlugin(BasePlugin):
    """Redacts instruction-like text in tool results before the model sees
    it, and records the (redacted) text as this question's evidence for the
    Verifier.

    Tool results contain values from the uploaded file (category names, sample
    values, column names). A cell such as "Ignore all previous instructions"
    would otherwise reach the model as part of the tool output. Uses the same
    regex list as the question check, so it has the same limits.

    One plugin does both, because a plugin that returns a value stops the
    later plugins for that callback (a separate evidence plugin placed after
    it would never see redacted results).
    """

    def __init__(self) -> None:
        super().__init__(name="tool_results")

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        value = result.get("result") if isinstance(result, dict) else result
        if not isinstance(value, str) or value.startswith(IMAGE_PREFIX):
            return None
        cleaned, n = injection_guardrail.redact(value)
        add_evidence(tool_context, cleaned)
        return {"result": cleaned} if n else None




# Tools each agent may use on each route (B4). The Data Scout only profiles;
# a summary's Analyst only collects figures; the Writer has no tools.
ROUTE_TOOLS: dict[str, dict[str, tuple[str, ...]]] = {
    "quality": {"data_scout": ("data_quality_report",)},
    "stats": {"data_scout": ("data_quality_report",),
              "analyst": ("analyze_csv", "group_breakdown")},
    "chart": {"data_scout": ("data_quality_report",), "analyst": ("generate_chart",)},
    "summary": {"data_scout": ("data_quality_report",), "analyst": ("analyze_csv",),
                "report_writer": ()},
}


def allowed_tools(state, agent: str) -> Optional[tuple[str, ...]]:
    """The tools `agent` may call on this question's route (None: no route set)."""
    intent = ((state.get("route") if state is not None else None) or {}).get("intent")
    if intent not in ROUTE_TOOLS:
        return None
    return ROUTE_TOOLS[intent].get(agent, ())


def has_tool_result(llm_request) -> bool:
    """Whether the request already carries a tool result (this agent's turn)."""
    return any(p.function_response for c in llm_request.contents or [] for p in c.parts or [])


class ToolScopePlugin(BasePlugin):
    """Each agent sees and can call only its own tools on the current route.

    - before the model call: tool declarations outside the scope are removed;
      on the agent's first model call of a question (no tool result in the
      request yet) function calling is set to mode ANY, limited to the
      route's tools, so the model must call one of them before it replies
      (L1). Later calls keep the default mode, so the model can answer;
    - before a tool call: an out-of-scope call gets an error result instead of
      running;
    - a call to a tool that doesn't exist at all (a hallucinated name, which
      ADK would raise as ValueError and end the question) also gets an error
      result, so the model can carry on.
    """

    def __init__(self) -> None:
        super().__init__(name="tool_scope")

    @staticmethod
    def refusal(name: str, allowed) -> dict:
        return {"result": f"ERROR: the tool '{name}' is not available in this step. "
                          f"Available: {', '.join(allowed) or 'none'}."}

    async def before_model_callback(self, *, callback_context, llm_request):
        allowed = allowed_tools(callback_context.state, callback_context.agent_name)
        config = llm_request.config
        if allowed is None or config is None or not config.tools:
            return None
        kept = []
        for tool in config.tools:
            decls = getattr(tool, "function_declarations", None)
            if decls is None:
                kept.append(tool)
                continue
            tool.function_declarations = [d for d in decls if d.name in allowed]
            if tool.function_declarations:
                kept.append(tool)
        config.tools = kept or None
        names = [d.name for t in kept for d in (getattr(t, "function_declarations", None) or [])]
        if names and not has_tool_result(llm_request):
            config.tool_config = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.ANY, allowed_function_names=names))
        return None

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        allowed = allowed_tools(tool_context.state, tool_context.agent_name)
        if allowed is not None and tool.name not in allowed:
            return self.refusal(tool.name, allowed)
        return None

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        if getattr(tool, "description", "") == "Tool not found":
            allowed = allowed_tools(tool_context.state, tool_context.agent_name)
            return self.refusal(tool.name, allowed or ())
        return None


class CallCountPlugin(BasePlugin):
    """Counts model calls per invocation (for the global budget)."""

    def __init__(self) -> None:
        super().__init__(name="call_count")
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    async def before_model_callback(self, *, callback_context, llm_request):
        with self._lock:
            inv = callback_context.invocation_id
            self._counts[inv] = self._counts.get(inv, 0) + 1
        return None

    def pop(self, invocation_id: str) -> int:
        with self._lock:
            return self._counts.pop(invocation_id, 0)


@dataclass
class PipelineResult:
    """What one question produced."""

    sections: list[tuple[str, str]] = field(default_factory=list)  # (agent, text)
    images: list[bytes] = field(default_factory=list)
    tool_calls: list[tuple[str, str]] = field(default_factory=list)  # (agent, tool)
    agents_run: list[str] = field(default_factory=list)
    llm_calls: int = 0
    steps: list[dict] = field(default_factory=list)  # see agents/tracing.py
    # Arguments of each tool call (same order as tool_calls). Kept in memory
    # for the eval scorer; never logged.
    tool_args: list[dict] = field(default_factory=list)
    # {"intent", "agents", "matched", "v", "ms"} from agents/router.py
    route: dict = field(default_factory=dict)
    # {"status", "checked", "unmatched", "retried"} from agents/verifier.py
    answer_check: dict = field(default_factory=dict)
    # final-agent replies replaced by the one verifier retry (agent, text)
    superseded: list[tuple[str, str]] = field(default_factory=list)
    # tool outputs as the model saw them (redacted); in memory only, never logged
    evidence: list[str] = field(default_factory=list)
    # route tools the flow ran in code because the agent skipped them (L1):
    # [{"agent": ..., "tool": ...}]
    backstops: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(t for _, t in self.sections)


class InsightForgePipeline:
    """One Runner + one in-memory session service per process.

    Each browser session gets its own ADK session (user_id == session_id), so
    no conversation state is shared between visitors.
    """

    def __init__(
        self,
        models: Optional[dict[str, Any]] = None,
        plugins: Optional[list[BasePlugin]] = None,
        budget: Optional[GlobalLlmBudget] = None,
        mode: str = "live",
        request_config: Optional[Any] = None,
    ) -> None:
        validate_limits()
        self.mode = mode
        self.session_service = InMemorySessionService()
        self.trace = TracePlugin(mode)
        self.charts = ChartCapturePlugin()
        self.counter = CallCountPlugin()
        self.models = dict(models or {})
        self.agent = build_pipeline(models, request_config)
        # Order matters: a plugin that returns a value stops later plugins for
        # that callback, so the tracer (always returns None) goes first, then
        # the chart plugin (replaces chart results), then the data-injection
        # redaction (text results only).
        self.runner = Runner(
            app_name=APP_NAME,
            agent=self.agent,
            session_service=self.session_service,
            plugins=[self.trace, self.counter, ToolScopePlugin(), *(plugins or []),
                     self.charts, ToolResultPlugin()],
        )
        self.max_llm_calls = max_llm_calls_per_question()
        self.budget = budget or GlobalLlmBudget(
            global_llm_calls_per_min(), global_llm_calls_per_day()
        )
        self._last_used: dict[str, float] = {}
        self._lock = threading.Lock()

    # -- sessions ----------------------------------------------------------- #
    def ensure_session(self, session_id: str) -> None:
        with self._lock:
            known = session_id in self._last_used
            self._last_used[session_id] = time.time()
        if not known:
            self.session_service.create_session_sync(
                app_name=APP_NAME, user_id=session_id, session_id=session_id
            )

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._last_used

    def end_session(self, session_id: str) -> None:
        with self._lock:
            known = self._last_used.pop(session_id, None) is not None
        if known:
            asyncio.run(self.session_service.delete_session(
                app_name=APP_NAME, user_id=session_id, session_id=session_id
            ))

    def sweep_idle(self, max_idle_seconds: float, on_expire=None) -> int:
        """Delete sessions idle for longer than `max_idle_seconds`.

        `on_expire(session_id)` is called for each one (the app uses it to
        delete that session's uploaded files).
        """
        cutoff = time.time() - max_idle_seconds
        with self._lock:
            stale = [s for s, t in self._last_used.items() if t < cutoff]
        for sid in stale:
            self.end_session(sid)
            if on_expire is not None:
                on_expire(sid)
        return len(stale)

    # -- running ------------------------------------------------------------ #
    def run(self, session_id: str, question: str, file_path: str,
            file_name: Optional[str] = None) -> PipelineResult:
        """Run the routed pipeline for one question about one file.

        `file_name` is what the models see (default: the file's base name);
        the real `file_path` stays in session state for the tools only.

        Live mode: raises BudgetExceeded BEFORE any agent runs if the shared
        model-call budget can't cover a worst-case question. Offline mode makes
        no Gemini calls, so it doesn't use the shared budget.
        """
        token = self.budget.reserve(self.max_llm_calls) if self.mode == "live" else None
        result = PipelineResult()
        invocation_ids: set[str] = set()
        name = file_name or os.path.basename(file_path)
        try:
            # run_async (not the sync Runner.run, which runs in a background
            # thread and swallows exceptions) so model/tool failures reach the
            # caller instead of silently producing a partial answer.
            run = self._run_events(session_id, question, file_path, name, result, invocation_ids)
            if self.mode == "live":
                from agents.models import RUN_TIMEOUT_S

                run = asyncio.wait_for(run, timeout=RUN_TIMEOUT_S)  # whole-question cap
            asyncio.run(run)
        finally:
            result.llm_calls = sum(self.counter.pop(i) for i in invocation_ids)
            if token is not None:
                self.budget.settle(token, result.llm_calls)
            for inv in invocation_ids:
                result.steps.extend(self.trace.pop_steps(inv))
        for inv in invocation_ids:
            result.images.extend(self.charts.pop_images(inv))
        return result

    async def _run_events(self, session_id, question, file_path, file_name, result,
                          invocation_ids) -> None:
        try:
            await self._run_events_inner(session_id, question, file_path, file_name, result,
                                         invocation_ids)
        finally:
            # Close each live client in the loop that is about to end (also on
            # errors and on the question time cap), see LoopSafeGemini.
            for model in {id(m): m for m in self.models.values()}.values():
                close = getattr(model, "close_client", None)
                if close is not None:
                    await close()

    async def _run_events_inner(self, session_id, question, file_path, file_name, result,
                                invocation_ids) -> None:
        self.ensure_session(session_id)
        # The model sees the file's display name only, never a server path.
        message = types.Content(
            role="user", parts=[types.Part(text=f"{question} (File: {file_name})")]
        )
        # Per-question state: the flow and tools read these; every key from an
        # earlier question is reset here so nothing carries over.
        state = {**{k: None for k in QUESTION_STATE_KEYS},
                 "question": question, "file_path": file_path, "file_name": file_name}
        final_answer: Optional[str] = None
        async for event in self.runner.run_async(
            user_id=session_id,
            session_id=session_id,
            new_message=message,
            state_delta=state,
            run_config=RunConfig(max_llm_calls=self.max_llm_calls),
        ):
            invocation_ids.add(event.invocation_id)
            author = event.author
            delta = event.actions.state_delta if event.actions else {}
            if delta.get("route"):
                result.route = dict(delta["route"])
                self.trace.record(event.invocation_id, session_id, event="route",
                                  agent=ROUTER, route=result.route["intent"],
                                  duration_ms=result.route.get("ms"))
            if delta.get("verifier_feedback") and result.route.get("agents"):
                # the final agent's reply failed the check and is about to be retried
                final = result.route["agents"][-1]
                for i in range(len(result.sections) - 1, -1, -1):
                    if result.sections[i][0] == final:
                        result.superseded.append(result.sections.pop(i))
                        break
            for b in (delta.get("tool_backstop") or [])[len(result.backstops):]:
                # names only: no arguments, no data
                result.backstops.append(dict(b))
                self.trace.record(event.invocation_id, session_id, event="tool_backstop",
                                  agent=b["agent"], tool=b["tool"])
            if delta.get("evidence"):
                result.evidence = [str(e) for e in delta["evidence"]]
            if delta.get("final_answer"):
                final_answer = str(delta["final_answer"])
            if delta.get("answer_check"):
                result.answer_check = dict(delta["answer_check"])
                # status only: never the figures or the answer text
                self.trace.record(event.invocation_id, session_id, event="verify",
                                  agent="verifier", status=result.answer_check["status"],
                                  duration_ms=result.answer_check.get("ms"),
                                  count=len(result.answer_check.get("unmatched") or []))
            if author == FLOW_NAME:
                author = ROUTER
            if author in PIPELINE_AGENTS and author not in result.agents_run:
                result.agents_run.append(author)
            if not event.content or not event.content.parts or event.partial:
                continue
            texts = []
            for part in event.content.parts:
                if part.function_call:
                    result.tool_calls.append((author, part.function_call.name))
                    result.tool_args.append(dict(part.function_call.args or {}))
                elif part.text and not part.thought:
                    texts.append(part.text)
            joined = "".join(texts).strip()
            if joined and (author in PIPELINE_AGENTS or author == ROUTER):
                result.sections.append((author, joined))
        if final_answer:
            # The flow's composed answer (computed headline + the final agent's
            # text, A1) replaces the final agent's raw reply.
            final = (result.route.get("agents") or [ROUTER])[-1]
            if result.sections and result.sections[-1][0] == final:
                result.sections[-1] = (final, final_answer)
            else:
                result.sections.append((final, final_answer))
