"""
Runtime settings for InsightForge, read from environment variables.

Every value has a default so the app runs with no configuration. Values are
read at call time, so tests and deployments can override them via the
environment without code changes.
"""

import os
import re
import tempfile
from pathlib import Path
from typing import Optional

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# File types the loader can read with the installed dependencies.
# (.xls is not supported: it needs xlrd, which is not installed.)
SUPPORTED_UPLOAD_EXTENSIONS = ("csv", "tsv", "txt", "xlsx")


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


def upload_dir() -> Path:
    """Base folder for uploads (UPLOAD_DIR); default is under the system temp dir."""
    raw = os.getenv("UPLOAD_DIR", "").strip()
    return Path(raw) if raw else Path(tempfile.gettempdir()) / "insightforge-uploads"


def allowed_extensions() -> list[str]:
    """Upload types (ALLOWED_EXTENSIONS, comma-separated). Default: csv,xlsx.

    Only types in SUPPORTED_UPLOAD_EXTENSIONS are ever accepted.
    """
    raw = os.getenv("ALLOWED_EXTENSIONS", "csv,xlsx")
    exts = [e.strip().lower().lstrip(".") for e in raw.split(",") if e.strip()]
    exts = [e for e in exts if e in SUPPORTED_UPLOAD_EXTENSIONS]
    return exts or ["csv", "xlsx"]


def max_upload_mb() -> int:
    return get_int("MAX_UPLOAD_MB", 10)


def max_rows() -> int:
    return get_int("MAX_ROWS", 50_000)


def upload_ttl_seconds() -> int:
    return 60 * get_int("UPLOAD_TTL_MIN", 60)


SAMPLE_DATA_FILES = ("sample_sales.csv", "demo_messy_sales.csv")


def data_roots() -> list[Path]:
    """Files and folders the data tools may read (INSIGHTFORGE_DATA_ROOTS, os.pathsep-separated).

    Default: the two bundled sample files and the upload folder. Nothing else
    in the app folder (e.g. requirements.txt) is readable by the tools.
    """
    raw = os.getenv("INSIGHTFORGE_DATA_ROOTS", "").strip()
    if raw:
        return [Path(p) for p in raw.split(os.pathsep) if p.strip()]
    return [*(PROJECT_ROOT / f for f in SAMPLE_DATA_FILES), upload_dir()]


def max_question_chars() -> int:
    return get_int("MAX_QUESTION_CHARS", 500)


RATE_LIMIT_DEFAULTS = {"offline": 10, "live": 3}


def rate_limit_per_min(mode: Optional[str] = None) -> int:
    """Questions per browser session per minute (RATE_LIMIT_PER_MIN).

    Default by mode (E5): 10 in offline mode (no model calls), 3 in live mode.
    RATE_LIMIT_PER_MIN overrides both. New browser sessions start fresh, so
    this alone does not stop a determined visitor; the global caps below are
    the real protection.
    """
    return get_int("RATE_LIMIT_PER_MIN", RATE_LIMIT_DEFAULTS.get(mode or get_mode(), 3))


def global_llm_calls_per_min() -> int:
    return get_int("GLOBAL_LLM_CALLS_PER_MIN", 13)


def global_llm_calls_per_day() -> int:
    """Model calls per rolling 24 hours for the whole process."""
    return get_int("GLOBAL_LLM_CALLS_PER_DAY", 400)


def max_llm_calls_per_question() -> int:
    # Model calls per question depend on the route: quality 2 (Scout), stats and
    # chart 4 (Scout 2 + Analyst 2), summary 5 (+ Writer 1); off-topic 0. A
    # verifier retry of the final agent adds 1-2.
    return get_int("MAX_LLM_CALLS_PER_QUESTION", 8)


def validate_limits() -> None:
    """Fail fast at startup on limits that could never let a question run."""
    per_q = max_llm_calls_per_question()
    per_min = global_llm_calls_per_min()
    per_day = global_llm_calls_per_day()
    if per_q > per_min:
        raise ValueError(
            f"MAX_LLM_CALLS_PER_QUESTION ({per_q}) must be <= GLOBAL_LLM_CALLS_PER_MIN ({per_min})."
        )
    if per_min > per_day:
        raise ValueError(
            f"GLOBAL_LLM_CALLS_PER_MIN ({per_min}) must be <= GLOBAL_LLM_CALLS_PER_DAY ({per_day})."
        )


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


KEY_VARS = ("GOOGLE_API_KEY", "GEMINI_API_KEY")
MIN_KEY_LENGTH = 20
_PLACEHOLDER_KEY = re.compile(
    r"^(your[\W_].*|.*[\W_]here|<.*>|\$\{.*\}|changeme|change[\W_]me|placeholder|"
    r"none|null|todo|(.)\2*)$",
    re.I,
)


def looks_like_key(value: str) -> bool:
    """True if `value` could be a real API key: not empty, not a template
    placeholder such as 'your_google_api_key_here', and not too short.
    The value itself is never logged or shown."""
    value = (value or "").strip()
    return len(value) >= MIN_KEY_LENGTH and not _PLACEHOLDER_KEY.match(value)


def has_valid_gemini_key() -> bool:
    return any(looks_like_key(os.getenv(v, "")) for v in KEY_VARS)


def get_mode() -> str:
    """'live' when a usable Gemini API key is set, else 'offline'.

    Empty, whitespace, placeholder or too-short values count as no key.
    INSIGHTFORGE_OFFLINE=1 forces offline mode even when a key is set.
    Vertex AI / ADC credentials alone are not supported and give 'offline'.
    """
    if _truthy("INSIGHTFORGE_OFFLINE"):
        return "offline"
    return "live" if has_valid_gemini_key() else "offline"
