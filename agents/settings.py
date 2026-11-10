"""
Runtime settings for InsightForge, read from environment variables.

Every value has a default so the app runs with no configuration. Values are
read at call time, so tests and deployments can override them via the
environment without code changes.
"""

import os
import tempfile
from pathlib import Path

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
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


def data_roots() -> list[Path]:
    """Folders the data tools may read from (INSIGHTFORGE_DATA_ROOTS, os.pathsep-separated).

    Default: the repo folder (bundled sample files) and the upload folder.
    """
    raw = os.getenv("INSIGHTFORGE_DATA_ROOTS", "").strip()
    if raw:
        return [Path(p) for p in raw.split(os.pathsep) if p.strip()]
    return [PROJECT_ROOT, upload_dir()]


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
