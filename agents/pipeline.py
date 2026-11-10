"""
InsightForge in-process ADK pipeline.

The Streamlit app runs a fixed ADK SequentialAgent:

    Data Scout  ->  Analyst  ->  Report Writer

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
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from google.adk import Runner
from google.adk.agents import SequentialAgent
from google.adk.agents.run_config import RunConfig
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agents.analyst import build_analyst
from agents.data_scout import build_data_scout
from agents.report_writer import build_report_writer

APP_NAME = "insightforge"
PIPELINE_AGENTS = ("data_scout", "analyst", "report_writer")
IMAGE_PREFIX = "data:image/png;base64,"
CHART_PLACEHOLDER = "Chart generated and shown to the user. (Image omitted from model context.)"


def build_pipeline(models: Optional[dict[str, Any]] = None) -> SequentialAgent:
    """Build a fresh Scout -> Analyst -> Writer pipeline.

    `models` maps agent name to a model (a model name or an ADK BaseLlm);
    missing entries use the configured Gemini model.
    """
    m = models or {}
    return SequentialAgent(
        name="insightforge_pipeline",
        sub_agents=[
            build_data_scout(m.get("data_scout")),
            build_analyst(m.get("analyst")),
            build_report_writer(m.get("report_writer")),
        ],
    )


def make_pipeline(mode: Optional[str] = None, **kwargs: Any) -> "InsightForgePipeline":
    """Pipeline for the current mode: Gemini ('live') or stand-ins ('offline')."""
    from agents.settings import get_mode

    if (mode or get_mode()) == "offline":
        from agents.offline_llm import offline_models

        kwargs["models"] = offline_models()
    return InsightForgePipeline(**kwargs)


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
            return {"result": CHART_PLACEHOLDER}
        return None

    def pop_images(self, invocation_id: str) -> list[bytes]:
        with self._lock:
            return self._images.pop(invocation_id, [])


@dataclass
class PipelineResult:
    """What one question produced."""

    sections: list[tuple[str, str]] = field(default_factory=list)  # (agent, text)
    images: list[bytes] = field(default_factory=list)
    tool_calls: list[tuple[str, str]] = field(default_factory=list)  # (agent, tool)
    agents_run: list[str] = field(default_factory=list)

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
        max_llm_calls: int = 12,
    ) -> None:
        self.session_service = InMemorySessionService()
        self.charts = ChartCapturePlugin()
        self.agent = build_pipeline(models)
        self.runner = Runner(
            app_name=APP_NAME,
            agent=self.agent,
            session_service=self.session_service,
            plugins=[self.charts, *(plugins or [])],
        )
        self.max_llm_calls = max_llm_calls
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

    def sweep_idle(self, max_idle_seconds: float) -> int:
        """Delete sessions idle for longer than `max_idle_seconds`."""
        cutoff = time.time() - max_idle_seconds
        with self._lock:
            stale = [s for s, t in self._last_used.items() if t < cutoff]
        for sid in stale:
            self.end_session(sid)
        return len(stale)

    # -- running ------------------------------------------------------------ #
    def run(self, session_id: str, question: str, file_path: str) -> PipelineResult:
        """Run the full pipeline for one question about one file."""
        self.ensure_session(session_id)
        message = types.Content(
            role="user", parts=[types.Part(text=f"{question} (File: {file_path})")]
        )
        result = PipelineResult()
        invocation_ids: set[str] = set()
        for event in self.runner.run(
            user_id=session_id,
            session_id=session_id,
            new_message=message,
            run_config=RunConfig(max_llm_calls=self.max_llm_calls),
        ):
            invocation_ids.add(event.invocation_id)
            author = event.author
            if author in PIPELINE_AGENTS and author not in result.agents_run:
                result.agents_run.append(author)
            if not event.content or not event.content.parts or event.partial:
                continue
            texts = []
            for part in event.content.parts:
                if part.function_call:
                    result.tool_calls.append((author, part.function_call.name))
                elif part.text and not part.thought:
                    texts.append(part.text)
            joined = "".join(texts).strip()
            if joined and author in PIPELINE_AGENTS:
                result.sections.append((author, joined))
        for inv in invocation_ids:
            result.images.extend(self.charts.pop_images(inv))
        return result
