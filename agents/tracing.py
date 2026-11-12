"""
Per-step tracing for the ADK pipeline.

`TracePlugin` is an ADK plugin. For every agent run, model call and tool call
it writes ONE JSON line to stdout (Cloud Run sends stdout to Cloud Logging):

    {"event": "tool", "agent": "data_scout", "tool": "data_quality_report",
     "duration_ms": 41, "status": "ok", "error_type": null,
     "mode": "offline", "session": "3f2a9c1b7d4e", "route": null}

Events: "agent", "model", "tool"; "route" (agent "router", `route` = the
intent, e.g. "stats"); "verify" (status "verified" / "unverified" /
"no_figures"; never the numbers or text); "guardrail" (status "blocked");
"tool_backstop" (agent + tool names only: the flow ran a route tool the
agent skipped).

Only these fields are logged. Never logged: API keys, prompts, model
responses, tool arguments (file paths), tool results, or data rows. The
session field is a short sha256 prefix, not the raw session id.

The same records are kept per invocation so the UI can show a step trace.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from typing import Any, Optional

from google.adk.plugins.base_plugin import BasePlugin

LOGGER_NAME = "insightforge.steps"
STEP_FIELDS = ("event", "agent", "tool", "duration_ms", "status", "error_type", "mode", "session",
               "route", "check", "count")
ERROR_PREFIXES = ("SECURITY_ERROR", "PROCESSING_ERROR", "ERROR")

logger = logging.getLogger(LOGGER_NAME)


class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        step = getattr(record, "step", None)
        return json.dumps(step if step is not None else {"message": record.getMessage()})


def configure_logging() -> None:
    """Attach one stdout JSON handler to the step logger (idempotent)."""
    if not any(getattr(h, "_insightforge", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLineFormatter())
        handler._insightforge = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    # ADK logs whole model requests/responses (prompts, tool results with data
    # values) at DEBUG. Keep its loggers at WARNING even if someone turns on
    # debug logging for the app.
    logging.getLogger("google_adk").setLevel(logging.WARNING)


def session_hash(session_id: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    return hashlib.sha256(session_id.encode()).hexdigest()[:12]


def _session_hash(ctx: Any) -> Optional[str]:
    try:
        return session_hash(ctx.session.id)
    except Exception:
        return None


def log_step(step: dict) -> None:
    """Log one step line (fields exactly STEP_FIELDS, missing ones null)."""
    logger.info("step", extra={"step": {k: step.get(k) for k in STEP_FIELDS}})


def _tool_status(result: Any) -> tuple[str, Optional[str]]:
    value = result.get("result") if isinstance(result, dict) else result
    if isinstance(value, str):
        for prefix in ERROR_PREFIXES:
            if value.startswith(prefix):
                return "error", prefix
    return "ok", None


class TracePlugin(BasePlugin):
    """Emits one structured log line per agent / model / tool step."""

    def __init__(self, mode: str) -> None:
        super().__init__(name="trace")
        self.mode = mode
        self._starts: dict[tuple, list[float]] = {}
        self._steps: dict[str, list[dict]] = {}
        self._lock = threading.Lock()
        configure_logging()

    # -- bookkeeping -------------------------------------------------------- #
    def _start(self, key: tuple) -> None:
        with self._lock:
            self._starts.setdefault(key, []).append(time.perf_counter())

    def _elapsed_ms(self, key: tuple) -> Optional[int]:
        with self._lock:
            stack = self._starts.get(key)
            if not stack:
                return None
            started = stack.pop()
            if not stack:
                del self._starts[key]
        return int(round((time.perf_counter() - started) * 1000))

    def _emit(self, ctx: Any, event: str, agent: str, tool: Optional[str], key: tuple,
              status: str = "ok", error_type: Optional[str] = None) -> None:
        step = {
            "event": event,
            "agent": agent,
            "tool": tool,
            "duration_ms": self._elapsed_ms(key),
            "status": status,
            "error_type": error_type,
            "mode": self.mode,
            "session": _session_hash(ctx),
            "route": None,
            "check": None,
            "count": None,
        }
        with self._lock:
            self._steps.setdefault(ctx.invocation_id, []).append(step)
        logger.info("step", extra={"step": step})

    def record(self, invocation_id: str, session_id: str, *, event: str, agent: str,
               status: str = "ok", route: Optional[str] = None,
               duration_ms: Optional[int] = None, tool: Optional[str] = None,
               check: Optional[str] = None, count: Optional[int] = None) -> None:
        """A step that isn't an ADK callback (route, verify, guardrail).

        `check` names a guardrail check; `count` is a number only (e.g. how
        many figures failed the Verifier), never the text."""
        step = {"event": event, "agent": agent, "tool": tool, "duration_ms": duration_ms,
                "status": status, "error_type": None, "mode": self.mode,
                "session": session_hash(session_id), "route": route, "check": check,
                "count": count}
        with self._lock:
            self._steps.setdefault(invocation_id, []).append(step)
        log_step(step)

    def pop_steps(self, invocation_id: str) -> list[dict]:
        with self._lock:
            return self._steps.pop(invocation_id, [])

    # -- agent -------------------------------------------------------------- #
    async def before_agent_callback(self, *, agent, callback_context):
        self._start((callback_context.invocation_id, "agent", agent.name))
        return None

    async def after_agent_callback(self, *, agent, callback_context):
        key = (callback_context.invocation_id, "agent", agent.name)
        self._emit(callback_context, "agent", agent.name, None, key)
        return None

    # -- model -------------------------------------------------------------- #
    async def before_model_callback(self, *, callback_context, llm_request):
        self._start((callback_context.invocation_id, "model", callback_context.agent_name))
        return None

    async def after_model_callback(self, *, callback_context, llm_response):
        key = (callback_context.invocation_id, "model", callback_context.agent_name)
        error = getattr(llm_response, "error_code", None)
        self._emit(callback_context, "model", callback_context.agent_name, None, key,
                   "error" if error else "ok", str(error) if error else None)
        return None

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        key = (callback_context.invocation_id, "model", callback_context.agent_name)
        self._emit(callback_context, "model", callback_context.agent_name, None, key,
                   "error", type(error).__name__)
        return None

    # -- tool --------------------------------------------------------------- #
    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        self._start((tool_context.invocation_id, "tool", tool.name))
        return None

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        key = (tool_context.invocation_id, "tool", tool.name)
        status, error_type = _tool_status(result)
        self._emit(tool_context, "tool", tool_context.agent_name, tool.name, key,
                   status, error_type)
        return None

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        key = (tool_context.invocation_id, "tool", tool.name)
        self._emit(tool_context, "tool", tool_context.agent_name, tool.name, key,
                   "error", type(error).__name__)
        return None
