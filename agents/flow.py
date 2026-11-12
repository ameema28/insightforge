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

from agents.answers import (
    BACKSTOP_TOOLS,
    REQUIRED_TOOLS,
    compose,
    headline,
    not_available,
    run_backstop,
    tidy,
    variant_note,
)
from agents.columns import file_roles
from agents.handoff import analyst_handoff, scout_handoff
from agents.pipeline_prompts import TASKS, tasks_for
from agents.router import SCOPE_REPLY, Route, route_question
from agents.verifier import verify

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

    async def run_agent(self, ctx: InvocationContext, name: str, seen: dict, reply: dict,
                        ran: Optional[set] = None):
        """Run one sub-agent; collect the state changes its events carry, its
        last text reply (reply["text"]) and the tools it ran (`ran`)."""
        async with Aclosing(self.agent(name).run_async(ctx)) as agen:
            async for event in agen:
                if event.actions and event.actions.state_delta:
                    seen.update(event.actions.state_delta)
                if ran is not None and event.author == name:
                    ran.update((name, r.name) for r in event.get_function_responses())
                if event.author == name and event.content and event.content.parts \
                        and not event.partial:
                    said = "".join(p.text for p in event.content.parts
                                   if p.text and not p.thought).strip()
                    if said:
                        reply["text"] = said
                yield event

    @staticmethod
    def evidence(seen: dict) -> list:
        """This question's tool outputs (as the model saw them) + structured
        results: only what tools wrote during this question (L2), never
        session state from an earlier one."""
        return [*(seen.get("evidence") or []), seen.get("scout_result") or {},
                seen.get("analyst_result") or {}]

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        started = time.perf_counter()
        roles = file_roles(ctx.session.state.get("file_path"))
        question = question_of(ctx)
        route = route_question(question, roles.get("columns", []), roles)
        info = route.as_dict()
        # A4: the column this question needs doesn't exist -> say so, run nothing
        missing = not_available(route.intent, question, roles) if route.agents else None
        if missing:
            info["agents"], info["unavailable"] = [], True
        info["ms"] = int(round((time.perf_counter() - started) * 1000))
        yield state_event(self.name, ctx.invocation_id,
                          {"route": info, **tasks_for(route.intent)})
        if not route.agents or missing:
            text = missing or SCOPE_REPLY
            check = {**verify(text, []).as_dict(), "retried": False, "ms": 0}
            yield say(self.name, ctx.invocation_id, text,
                      {"answer_check": check, "final_answer": text})
            return
        seen: dict = {}
        reply: dict = {}
        ran: set = set()  # (agent, tool) pairs that ran this question
        backstops: list = []
        for name in route.agents:
            reply = {}
            async for event in self.run_agent(ctx, name, seen, reply, ran):
                yield event
            update = self.backstop(route.intent, name, ran, seen, ctx)
            if update:
                backstops.append({"agent": name, "tool": REQUIRED_TOOLS[route.intent][name]})
                yield state_event(self.name, ctx.invocation_id,
                                  {**update, "tool_backstop": list(backstops)})
            handoff = self.handoff_after(name, seen, ctx)
            if handoff:
                yield state_event(self.name, ctx.invocation_id, handoff)

        # A1: the headline is computed from the tool results (live and offline);
        # the final agent's text goes below it. A summary keeps its own headline.
        def get(key):
            return seen.get(key, ctx.session.state.get(key))

        evidence = self.evidence(seen)
        head, extra = headline(route.intent, question, (get("scout_result") or {}).get("roles")
                               or roles, evidence, ctx.session.state.get("file_path"),
                               ctx.session.state.get("file_name"),
                               (get("analyst_result") or {}).get("chart"))
        evidence = [*extra, *evidence]

        def final_text(r: dict) -> str:
            said = r.get("text", "")
            out = compose(head, said) if head is not None else tidy(said)
            note = variant_note(route.intent, question, roles, get("scout_result"),
                                get("analyst_result"), out)
            return f"{out}\n{note}" if note and note not in out else out

        # Verifier: every figure must be in the tool outputs, and figures next
        # to a group item must be that item's (A2).
        t0 = time.perf_counter()
        final = final_text(reply)
        check = verify(final, evidence, question)
        spent = time.perf_counter() - t0
        retried = False
        if check.status == "unverified":
            wrong = [f"{p} (belongs to another item)" for p in check.misattributed]
            note = TASKS["verifier_feedback"].format(figures=", ".join([*check.unmatched, *wrong]))
            yield state_event(self.name, ctx.invocation_id, {"verifier_feedback": note})
            reply = {}
            async for event in self.run_agent(ctx, route.final_agent, seen, reply):
                yield event
            retried = True
            t0 = time.perf_counter()
            final = final_text(reply)
            check = verify(final, evidence, question)
            spent += time.perf_counter() - t0
        # L2: a route tool that never ran this question (not even by the
        # backstop) leaves nothing to check the answer against
        missing = [t for a, t in REQUIRED_TOOLS.get(route.intent, {}).items()
                   if (a, t) not in ran]
        yield state_event(self.name, ctx.invocation_id, {
            "answer_check": {**check.as_dict(), "retried": retried,
                             # A3: still failing after the one retry, or the
                             # retry dropped every figure instead (L2)
                             "unverifiable": bool(missing)
                             or (retried and check.status != "verified"),
                             "missing_tools": len(missing),
                             "ms": int(round(spent * 1000))},
            "final_answer": final,
            "evidence": [str(e) for e in evidence if isinstance(e, str)],
            "verifier_feedback": None})

    @staticmethod
    def backstop(intent: str, name: str, ran: set, seen: dict,
                 ctx: InvocationContext) -> Optional[dict]:
        """L1: the agent skipped its route tool -> run it in code (0 model
        calls). Returns the state it wrote plus this question's evidence with
        the output added, or None (tool ran, no backstop for it, or it failed)."""
        tool = REQUIRED_TOOLS.get(intent, {}).get(name)
        if tool is None or (name, tool) in ran or tool not in BACKSTOP_TOOLS:
            return None
        state = ctx.session.state
        try:
            out, written = run_backstop(
                tool, state.get("file_path"), state.get("file_name"),
                {k: seen.get(k, state.get(k)) for k in ("scout_result", "analyst_result")})
        except Exception:
            return None
        ran.add((name, tool))
        update = {**written, "evidence": [*(seen.get("evidence") or []), out]}
        seen.update(update)
        return update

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
