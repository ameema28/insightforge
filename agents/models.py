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

from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.models.google_llm import Gemini
from google.genai import errors, types

from agents.settings import get_gemini_model

RETRY_STATUS_CODES = (500, 502, 503, 504)
REQUEST_TIMEOUT_MS = 30_000
RUN_TIMEOUT_S = 90
PIPELINE_AGENTS = ("data_scout", "analyst", "report_writer")


def live_model() -> Gemini:
    return Gemini(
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
