"""
Live Gemini models for the app pipeline, with failure handling (A4).

- Each request has a timeout (REQUEST_TIMEOUT_MS) and is retried once on a
  transient server error (HTTP 500/502/503/504) by the google-genai client.
  HTTP 429 (quota) is NOT retried: retrying would spend more quota; the app
  answers in labelled offline mode instead.
- A whole question has a time cap (RUN_TIMEOUT_S).
- `is_model_failure(e)` says whether an exception means "the live model
  didn't answer" (then the app falls back to offline mode, labelled).

Note: the client's HTTP retries happen inside one model call, so the shared
call budget (which counts model calls) can under-count real API requests by
up to 2x when 5xx retries happen.

The adk-web Orchestrator keeps its plain model name string (unchanged).
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from pydantic import PrivateAttr

from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.models.google_llm import Gemini
from google.genai import errors, types

from agents.settings import get_gemini_model

RETRY_STATUS_CODES = (500, 502, 503, 504)
REQUEST_TIMEOUT_MS = 30_000
RUN_TIMEOUT_S = 90
PIPELINE_AGENTS = ("data_scout", "analyst", "report_writer")


class LoopSafeGemini(Gemini):
    """Gemini whose API client belongs to the current event loop.

    ADK caches one google-genai Client per model object (`cached_property`),
    and that client keeps an httpx connection pool. The app runs every
    question in a new event loop (`asyncio.run`), so a pooled connection from
    the previous question's closed loop raised `RuntimeError: Event loop is
    closed` on the next question that reused it (reproduced with a loopback
    stub: OK, fail, OK, fail). The client is rebuilt when the loop changes.
    """

    _loop_client: Optional[tuple[Any, Any]] = PrivateAttr(default=None)

    @property
    def api_client(self):  # type: ignore[override]
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        cached = self._loop_client
        if cached is None or cached[0] is not loop:
            self._loop_client = (loop, Gemini.api_client.func(self))
        return self._loop_client[1]

    async def close_client(self) -> None:
        """Close this model's client inside the loop that is using it.

        Called by the pipeline before a question's loop ends. Without it the old
        client is garbage-collected later, and google-genai's `__del__` schedules
        its async close on the NEW loop, where the old connections belong to a
        closed loop ("Task exception was never retrieved ... Event loop is
        closed"). Closing is best effort and never raises.
        """
        cached, self._loop_client = self._loop_client, None
        if cached is None:
            return
        try:
            await cached[1].aclose()
        except Exception:  # noqa: BLE001 - cleanup must not change the answer
            pass


def live_model() -> Gemini:
    return LoopSafeGemini(
        model=get_gemini_model(),
        retry_options=types.HttpRetryOptions(
            attempts=2, initial_delay=1.0, http_status_codes=list(RETRY_STATUS_CODES)),
    )


def live_models() -> dict[str, Gemini]:
    return {name: live_model() for name in PIPELINE_AGENTS}


def request_config() -> types.GenerateContentConfig:
    """Per-request settings for the live agents (timeout in milliseconds)."""
    return types.GenerateContentConfig(http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))


def is_model_failure(error: BaseException) -> bool:
    """True if the live model failed to answer (quota, server error, timeout,
    network, too many calls); False for bugs and data errors."""
    if isinstance(error, (errors.APIError, LlmCallsLimitExceededError, asyncio.TimeoutError,
                          TimeoutError, ConnectionError)):
        return True
    try:
        import httpx

        return isinstance(error, (httpx.TimeoutException, httpx.TransportError))
    except ImportError:  # pragma: no cover - httpx ships with google-genai
        return False


OFFLINE_TAIL = ("so this answer was made in **offline demo mode** "
                "(fixed templates over pandas computations; no language model).")
INTERNAL_NOTE = f"⚠️ The live pipeline hit an internal error, {OFFLINE_TAIL}"
UNVERIFIABLE_NOTE = ("The model's answer could not be checked against the data, so this "
                     "answer comes from the direct calculation.")
NO_ANSWER = ("Sorry, I couldn't answer that question from this file. "
             "Try one of the example questions.")


def budget_note(kind: str) -> str:
    """Label for an answer made offline because the shared live budget is spent."""
    which = "daily" if kind == "day" else "per-minute"
    return f"⏳ The live model's shared {which} limit has been reached, {OFFLINE_TAIL}"


def failure_note(error: BaseException) -> str:
    """Label shown above an answer made offline because the live model failed."""
    if isinstance(error, errors.ClientError) and getattr(error, "code", None) == 429:
        why = "hit its quota"
    elif isinstance(error, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in type(error).__name__:
        why = "took too long"
    else:
        why = f"didn't respond ({type(error).__name__})"
    return (f"⚠️ The live model {why}, so this answer was made in **offline demo mode** "
            "(fixed templates over pandas computations; no language model).")
