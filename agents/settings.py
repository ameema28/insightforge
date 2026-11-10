"""
Runtime settings for InsightForge, read from environment variables.

Every value has a default so the app runs with no configuration. Values are
read at call time, so tests and deployments can override them via the
environment without code changes.
"""

import os

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def get_gemini_model() -> str:
    """Gemini model name used by every ADK agent (env: GEMINI_MODEL)."""
    value = os.getenv("GEMINI_MODEL", "").strip()
    return value or DEFAULT_GEMINI_MODEL


def get_int(name: str, default: int, minimum: int = 1) -> int:
    """Integer setting; invalid or too-small values fall back to `default`."""
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def session_ttl_seconds() -> int:
    """Idle time after which a visitor's ADK session is deleted (SESSION_TTL_MIN)."""
    return 60 * get_int("SESSION_TTL_MIN", 60)


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def get_mode() -> str:
    """'live' when a Gemini API key is set, else 'offline'.

    INSIGHTFORGE_OFFLINE=1 forces offline mode even when a key is set.
    Vertex AI / ADC credentials alone are not supported and give 'offline'.
    """
    if _truthy("INSIGHTFORGE_OFFLINE"):
        return "offline"
    has_key = any(os.getenv(v, "").strip() for v in ("GOOGLE_API_KEY", "GEMINI_API_KEY"))
    return "live" if has_key else "offline"
