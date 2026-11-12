"""
Shared test fixtures.

- Every test runs with no API keys in the environment.
- Outbound TCP connections are refused, so a test can never reach Gemini.
- `ScriptedLlm` is a fake ADK model that replays scripted turns (text or
  function calls), so agent pipelines run end-to-end without any network.
"""

import os
import socket
import sys
from pathlib import Path
from typing import Any, Callable, Union

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

KEY_VARS = (
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
)


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    # CI exports INSIGHTFORGE_OFFLINE=1, which forces offline mode. Tests that
    # need live mode (fake key + scripted model) must not depend on it; tests
    # of the flag itself set it explicitly.
    monkeypatch.delenv("INSIGHTFORGE_OFFLINE", raising=False)


@pytest.fixture(autouse=True)
def _test_data_roots(monkeypatch, tmp_path_factory):
    """Tests write data files under the temp dir; allow it (plus the repo) as
    data roots, and keep uploads in a per-test-run temp folder. Tests of the
    allowlist itself set INSIGHTFORGE_DATA_ROOTS explicitly."""
    import tempfile

    monkeypatch.setenv(
        "INSIGHTFORGE_DATA_ROOTS",
        os.pathsep.join([str(PROJECT_ROOT), tempfile.gettempdir()]),
    )
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path_factory.mktemp("uploads")))
    # Generous shared limits so unrelated tests never trip them; the limit
    # tests set their own values.
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_MIN", "10000")
    monkeypatch.setenv("GLOBAL_LLM_CALLS_PER_DAY", "100000")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise RuntimeError(f"Network access is disabled in tests: {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


_REAL_CONNECT = socket.socket.connect


@pytest.fixture
def allow_loopback(monkeypatch):
    """Opt-in: allow connections to 127.0.0.1 only (a local stub server)."""

    def loopback_only(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] != "127.0.0.1":
            raise RuntimeError(f"Network access is disabled in tests: {address!r}")
        return _REAL_CONNECT(self, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)


# --------------------------------------------------------------------------- #
# Fake LLM
# --------------------------------------------------------------------------- #
Step = Union[types.Content, Callable[[Any], types.Content]]


def fn_call(name: str, **args: Any) -> types.Content:
    return types.Content(
        role="model",
        parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))],
    )


def declared_tools(llm_request) -> set[str]:
    """Tool names the model was offered in this request."""
    tools = (llm_request.config.tools or []) if llm_request.config else []
    return {d.name for t in tools for d in (getattr(t, "function_declarations", None) or [])}


def text(value: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=value)])


class ScriptedLlm(BaseLlm):
    """Replays `script` one step per model call; the last step repeats."""

    model: str = "scripted-fake"
    script: list[Any] = []
    calls: int = 0
    requests: list[Any] = []

    async def generate_content_async(self, llm_request, stream: bool = False):
        self.requests.append(llm_request)
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        content = step(llm_request) if callable(step) else step
        yield LlmResponse(content=content)


@pytest.fixture
def sample_csv() -> str:
    return str(PROJECT_ROOT / "sample_sales.csv")


@pytest.fixture
def messy_csv() -> str:
    return str(PROJECT_ROOT / "demo_messy_sales.csv")
