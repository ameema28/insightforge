"""
Upload handling: one temp folder per browser session, never the app folder.

- Files are saved as <UPLOAD_DIR>/<session_id>/<random>.<ext> (the visitor's
  filename is never used as a path).
- Type, size and row limits come from agents.settings.
- A new upload replaces the previous one; Clear chat and an age-based sweep
  delete the rest.
"""

from __future__ import annotations

import re
import shutil
import time
import uuid
from pathlib import Path

from agents.settings import allowed_extensions, max_rows, max_upload_mb, upload_dir


class UploadError(ValueError):
    """A problem with an upload; the message is safe to show to the visitor."""


def _session_dir(session_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id or ""):
        raise UploadError("Invalid session. Please reload the page.")
    d = upload_dir() / session_id
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def remove_session_files(session_id: str) -> None:
    d = upload_dir() / session_id
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id or "") and d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


def save_upload(session_id: str, filename: str, data: bytes) -> str:
    """Validate and store an upload; return its path. Raises UploadError."""
    exts = allowed_extensions()
    ext = Path(filename or "").suffix.lower().lstrip(".")
    if ext not in exts:
        allowed = ", ".join(f".{e}" for e in exts)
        raise UploadError(f"This file type isn't supported. Please upload one of: {allowed}.")
    if not data:
        raise UploadError("That file is empty.")
    limit_mb = max_upload_mb()
    if len(data) > limit_mb * 1024 * 1024:
        raise UploadError(
            f"That file is {len(data) / (1024 * 1024):.1f} MB; the limit is {limit_mb} MB."
        )

    d = _session_dir(session_id)
    for old in d.iterdir():  # one active upload per session
        if old.is_file():
            old.unlink(missing_ok=True)
    path = d / f"{uuid.uuid4().hex}.{ext}"
    path.write_bytes(data)

    try:
        from agents.data_loader import load_dataframe

        df, _ = load_dataframe(str(path))
    except Exception:
        path.unlink(missing_ok=True)
        raise UploadError(
            "Couldn't read that file as a table. Check that it's a valid CSV or Excel file."
        ) from None
    limit_rows = max_rows()
    if len(df) > limit_rows:
        path.unlink(missing_ok=True)
        raise UploadError(f"That file has {len(df):,} rows; the limit is {limit_rows:,} rows.")
    return str(path)


def touch_session(session_id: str) -> None:
    """Mark a session's upload folder as in use, so the age sweep keeps it."""
    d = upload_dir() / session_id
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id or "") and d.is_dir():
        d.touch()


def sweep_old_uploads(max_age_seconds: float) -> int:
    """Delete session upload folders not modified for `max_age_seconds`."""
    base = upload_dir()
    if not base.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for d in base.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed
