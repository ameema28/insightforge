"""
InsightForgeFlow: a custom ADK orchestrator agent for the Streamlit pipeline.

For each question it:
1. routes the question with fixed rules (agents/router.py), records the route
   in session state, and
2. runs only the agents that route needs, in order, through ADK
   (`sub_agent.run_async(ctx)`, the same mechanism ADK's own SequentialAgent
   uses). An unsupported question gets a fixed scope reply and no agent runs.
3. after each agent, writes a text handoff of its structured result to
   session state (agents/handoff.py), which the next agents read through
   their instruction suffix instead of re-profiling the file.

The LLM-routed Orchestrator in agents/orchestrator.py (used by `adk web` /
`adk run`) is a separate, unchanged agent tree.
"""

from __future__ import annotations

import time
from typing import AsyncGenerator, Optional

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.adk.utils.context_utils import Aclosing
from google.genai import types

from agents.columns import file_roles
from agents.handoff import analyst_handoff, scout_handoff
from agents.pipeline_prompts import tasks_for
from agents.router import SCOPE_REPLY, Route, route_question

FLOW_NAME = "insightforge_pipeline"


def say(author: str, invocation_id: str, text: str, state: Optional[dict] = None) -> Event:
    return Event(
        author=author,
        invocation_id=invocation_id,
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        actions=EventActions(state_delta=state or {}),
    )


def state_event(author: str, invocation_id: str, state: dict) -> Event:
    return Event(author=author, invocation_id=invocation_id,
                 actions=EventActions(state_delta=state))


def question_of(ctx: InvocationContext) -> str:
    q = ctx.session.state.get("question")
    if q:
        return str(q)
    parts = (ctx.user_content.parts or []) if ctx.user_content else []
    text = "".join(p.text or "" for p in parts)
    return text.split("(File:", 1)[0].strip()


class InsightForgeFlow(BaseAgent):
    """Routes each question, then runs only the needed sub-agents."""

    def agent(self, name: str) -> BaseAgent:
        for a in self.sub_agents:
            if a.name == name:
                return a
        raise KeyError(name)

    def route(self, ctx: InvocationContext) -> Route:
        roles = file_roles(ctx.session.state.get("file_path"))
        return route_question(question_of(ctx), roles.get("columns", []), roles)

    async def run_agent(self, ctx: InvocationContext, name: str, seen: dict):
        """Run one sub-agent; collect the state changes its events carry."""
        async with Aclosing(self.agent(name).run_async(ctx)) as agen:
            async for event in agen:
                if event.actions and event.actions.state_delta:
                    seen.update(event.actions.state_delta)
                yield event

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        started = time.perf_counter()
        route = self.route(ctx)
        info = route.as_dict()
        info["ms"] = int(round((time.perf_counter() - started) * 1000))
        yield state_event(self.name, ctx.invocation_id,
                          {"route": info, **tasks_for(route.intent)})
        if not route.agents:
            yield say(self.name, ctx.invocation_id, SCOPE_REPLY)
            return
        seen: dict = {}
        for name in route.agents:
            async for event in self.run_agent(ctx, name, seen):
                yield event
            handoff = self.handoff_after(name, seen, ctx)
            if handoff:
                yield state_event(self.name, ctx.invocation_id, handoff)

    @staticmethod
    def handoff_after(name: str, seen: dict, ctx: InvocationContext) -> dict:
        """State for the next agent: a text rendering of this agent's result."""
        def get(key):
            return seen.get(key, ctx.session.state.get(key))

        if name == "data_scout":
            return {"scout_handoff": scout_handoff(get("scout_result"))}
        if name == "analyst":
            return {"analyst_handoff": analyst_handoff(get("analyst_result"))}
        return {}
