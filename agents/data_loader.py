"""
InsightForge Robust Data Loader
================================

Turns messy, real-world tabular files into a clean DataFrame + a rich profile,
without assuming any particular schema. Designed for the "real CSV" case:
unknown encodings, non-comma delimiters, quoted fields with embedded newlines,
mixed types, missing data, duplicates, and multi-sheet Excel workbooks.

Dependencies are limited to what InsightForge already ships:
pandas, charset-normalizer (encoding detection), openpyxl (xlsx). No new deps.

Public API:
    load_dataframe(path, sheet=None, sample_rows=None) -> (DataFrame, dict profile)
    profile_dataframe(df) -> dict
    profile_to_text(profile) -> str   # natural-language report for the Data Scout
"""

from __future__ import annotations

import csv
import os
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

# Files larger than this are read in chunks and profiled on a capped sample so
# the demo stays responsive on multi-hundred-MB inputs.
LARGE_FILE_BYTES = 100 * 1024 * 1024  # 100 MB
CHUNK_ROWS = 100_000
MAX_PROFILE_ROWS = 250_000  # cap rows used for profiling on very large files
MAX_SCHEMA_COLUMNS = 40  # columns listed in the text report (wide files are summarised)


# --------------------------------------------------------------------------- #
# Encoding + dialect detection
# --------------------------------------------------------------------------- #
def detect_encoding(path: str, n_bytes: int = 65536) -> str:
    """Best-effort encoding detection. Falls back to utf-8 then latin-1."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(n_bytes)
    except OSError:
        return "utf-8"
    if not raw:
        return "utf-8"
    # Prefer charset-normalizer (already in requirements); degrade gracefully.
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        if best and best.encoding:
            return best.encoding
    except Exception:
        pass
    # UTF-8 BOM
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "latin-1"


def detect_delimiter(path: str, encoding: str) -> str:
    """Sniff the delimiter from a text sample; default to comma."""
    try:
        with open(path, "r", encoding=encoding, errors="replace") as fh:
            sample = fh.read(16384)
    except OSError:
        return ","
    if not sample:
        return ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        # Fallback: pick the most common candidate on the first non-empty line.
        first = next((ln for ln in sample.splitlines() if ln.strip()), "")
        counts = {d: first.count(d) for d in [",", ";", "\t", "|"]}
        best = max(counts, key=lambda d: counts[d])
        return best if counts[best] > 0 else ","


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
# Number text pandas can't parse: "$1,200", "€ 15", "1,200.50", "1.200,50".
CURRENCY_TEXT_RE = (r"^\s*[-−]?\s*[$€£¥]\s?[-−]?\d[\d.,]*\s*$"
                    r"|^\s*[-−]?\d{1,3}(?:,\d{3})+(?:\.\d+)?\s*$"
                    r"|^\s*[-−]?\d{1,3}(?:\.\d{3})*,\d{1,2}\s*$")
DATE_FORMATS = {
    "YYYY-MM-DD": r"^\d{4}-\d{1,2}-\d{1,2}(?:[ T].*)?$",
    "DD/MM/YYYY or MM/DD/YYYY": r"^\d{1,2}/\d{1,2}/\d{2,4}$",
    "DD.MM.YYYY": r"^\d{1,2}\.\d{1,2}\.\d{2,4}$",
    "Month D, YYYY": r"^[A-Za-z]{3,9}\.? \d{1,2},? \d{4}$",
    "D Month YYYY": r"^\d{1,2} [A-Za-z]{3,9}\.? \d{4}$",
}


def _note_text_patterns(df: pd.DataFrame, col: str, s: pd.Series, num: pd.Series) -> None:
    """Record (flag-only) currency-like text and mixed date formats; nothing is converted."""
    text = s.dropna().astype(str)
    if text.empty:
        return
    failed = text[num.reindex(text.index).isna()]
    money = failed[failed.str.match(CURRENCY_TEXT_RE)]
    if len(money):
        df.attrs.setdefault("currency_text", {})[str(col)] = {
            "count": int(len(money)), "example": str(money.iloc[0]).strip()}
    found = {name: text[text.str.match(rx)] for name, rx in DATE_FORMATS.items()}
    found = {k: v for k, v in found.items() if len(v)}
    if len(found) >= 2 and sum(len(v) for v in found.values()) >= 0.5 * len(text):
        df.attrs.setdefault("mixed_dates", {})[str(col)] = {
            "formats": list(found), "examples": [str(v.iloc[0]) for v in found.values()][:3]}


def _coerce_types(df: pd.DataFrame) -> pd.DataFrame:
    """Attempt lightweight, safe type inference on object columns.

    Values that can't be parsed as the inferred type become missing. Their
    count per column is kept in df.attrs["unreadable"]. Currency-like text and
    mixed date formats are noted in df.attrs (for flags) but never converted.
    """
    unreadable: Dict[str, int] = {}
    df.attrs["unreadable"] = unreadable
    df.attrs["currency_text"] = {}
    df.attrs["mixed_dates"] = {}
    for col in df.columns:
        # pandas <3 uses 'object' for text; pandas 3.x may use the new 'str' dtype.
        is_texty = df[col].dtype == object or str(df[col].dtype) in ("str", "string")
        if not is_texty:
            continue
        s = df[col]
        # Try numeric
        num = pd.to_numeric(s, errors="coerce")
        _note_text_patterns(df, col, s, num)
        if num.notna().sum() >= max(1, int(0.9 * s.notna().sum())) and s.notna().any():
            df[col] = num
            unreadable[str(col)] = int(s.notna().sum() - num.notna().sum())
            continue
        # Try datetime (only if it looks date-ish to avoid false positives)
        sample = s.dropna().astype(str).head(20)
        if len(sample) and sample.str.contains(r"[-/:]").mean() > 0.5:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                dt = pd.to_datetime(s, errors="coerce")
            if dt.notna().sum() >= max(1, int(0.9 * s.notna().sum())):
                df[col] = dt
                unreadable[str(col)] = int(s.notna().sum() - dt.notna().sum())
    df.attrs["unreadable"] = unreadable
    return df


def _excel_header_row(xls: "pd.ExcelFile", sheet: str, df: pd.DataFrame) -> int:
    """0-based header row when title rows sit above the real header, else 0.

    Only checked when most parsed column names are "Unnamed: n" (pandas'
    name for an empty header cell). The header is the first of the top 15
    rows that is at least 80% as wide as the widest row and holds only text.
    """
    cols = [str(c) for c in df.columns]
    if not cols or sum(c.startswith("Unnamed:") for c in cols) < 0.5 * len(cols):
        return 0
    raw = xls.parse(sheet, header=None, nrows=15)
    widths = raw.notna().sum(axis=1)
    if widths.empty:
        return 0
    widest = int(widths.max())
    for i in range(len(raw)):
        values = raw.iloc[i].dropna()
        if len(values) >= max(2, 0.8 * widest) and all(isinstance(v, str) for v in values):
            return int(i)
    return 0


def load_dataframe(
    path: str,
    sheet: Optional[str] = None,
    sample_rows: Optional[int] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """
    Load a CSV/TSV/Excel file robustly and return (DataFrame, profile).

    Raises ValueError on unsupported types or unreadable files so callers can
    surface a clean message instead of a raw traceback.
    """
    if not path or not os.path.isfile(path):
        raise ValueError(f"File not found: {os.path.basename(str(path or ''))}")

    ext = os.path.splitext(path)[1].lower()
    size = os.path.getsize(path)
    meta: Dict[str, Any] = {"file": os.path.basename(path), "bytes": size, "sheet": sheet}

    if ext in (".xlsx", ".xls"):
        xls = pd.ExcelFile(path)
        meta["sheets_available"] = list(xls.sheet_names)
        target = sheet or xls.sheet_names[0]
        meta["sheet"] = target
        df = xls.parse(target, nrows=sample_rows)
        header_row = _excel_header_row(xls, target, df)
        if header_row:
            df = xls.parse(target, header=header_row, nrows=sample_rows)
            meta["header_row"] = header_row + 1  # 1-based, as Excel shows it
        meta["encoding"] = "n/a (excel)"
        meta["delimiter"] = "n/a (excel)"
    elif ext in (".csv", ".tsv", ".txt"):
        enc = detect_encoding(path)
        delim = "\t" if ext == ".tsv" else detect_delimiter(path, enc)
        meta["encoding"] = enc
        meta["delimiter"] = repr(delim)
        read_kwargs: Dict[str, Any] = dict(
            encoding=enc,
            sep=delim,
            engine="python",          # tolerant of ragged/quoted rows
            on_bad_lines="skip",
            skipinitialspace=True,
        )
        if size > LARGE_FILE_BYTES and sample_rows is None:
            # Chunked read, capped for profiling responsiveness.
            frames: List[pd.DataFrame] = []
            rows = 0
            for chunk in pd.read_csv(path, chunksize=CHUNK_ROWS, **read_kwargs):
                frames.append(chunk)
                rows += len(chunk)
                if rows >= MAX_PROFILE_ROWS:
                    meta["sampled"] = True
                    break
            df = pd.concat(frames, ignore_index=True)
        else:
            df = pd.read_csv(path, nrows=sample_rows, **read_kwargs)
    else:
        raise ValueError(f"Unsupported file type: {ext}. Allowed: .csv .tsv .txt .xlsx .xls")

    # Normalise column names (strip whitespace) and coerce obvious types.
    df.columns = [str(c).strip() for c in df.columns]
    df = _coerce_types(df)

    delimiter = delim if ext in (".csv", ".tsv", ".txt") else None
    profile = profile_dataframe(df, unreadable=df.attrs.get("unreadable"), delimiter=delimiter)
    profile["source"] = meta
    return df, profile


# --------------------------------------------------------------------------- #
# Profiling + data-quality score
# --------------------------------------------------------------------------- #
TEXT_DTYPES = {"object", "str", "string"}


def _show(value: str) -> str:
    """A text value for a flag; quoted when it has leading/trailing spaces."""
    return f"'{value}'" if value != value.strip() else value


def category_variants(df: pd.DataFrame, max_examples: int = 3) -> Dict[str, List[str]]:
    """Text values that differ only by case or surrounding spaces, per column.

    Returns {column: [variants of the first such value]} (e.g. HEADSET,
    Headset, 'Headset  '). Detection only: nothing is changed.
    """
    out: Dict[str, List[str]] = {}
    for col in df.columns:
        if str(df[col].dtype) not in TEXT_DTYPES:
            continue
        values = pd.Series(df[col].dropna().astype(str).unique())
        if values.empty:
            continue
        keys = values.str.strip().str.casefold()
        dup = keys[keys.duplicated(keep=False)]
        if dup.empty:
            continue
        first = dup.iloc[0]
        out[str(col)] = sorted(values[keys == first].tolist())[:max_examples]
    return out


def delimiter_values(df: pd.DataFrame, delimiter: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """Text cells that contain the file's own delimiter, per column.

    Usually a sign that two records were merged into one quoted cell
    (e.g. "Laptop;Mouse" in a ';'-separated file). Detection only.
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not delimiter:
        return out
    for col in df.columns:
        if str(df[col].dtype) not in TEXT_DTYPES:
            continue
        s = df[col].dropna().astype(str)
        hits = s[s.str.contains(delimiter, regex=False)]
        if len(hits):
            out[str(col)] = {"count": int(len(hits)), "example": str(hits.iloc[0])}
    return out


def profile_dataframe(
    df: pd.DataFrame,
    unreadable: Optional[Dict[str, int]] = None,
    delimiter: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute a schema + data-quality profile with a 0-100 score.

    "missing" counts every cell that is missing after type inference: empty or
    NA cells plus values that couldn't be parsed (`unreadable`, per column).
    Case/space variants and cells containing the delimiter are reported as
    flags only; they do not change the score.
    """
    unreadable = unreadable or {}
    n_rows = int(len(df))
    n_cols = int(df.shape[1])
    total_cells = max(1, n_rows * n_cols)

    columns: List[Dict[str, Any]] = []
    total_missing = 0
    total_unreadable = 0
    for col in df.columns:
        s = df[col]
        missing = int(s.isna().sum())
        bad = int(unreadable.get(str(col), 0))
        total_missing += missing
        total_unreadable += bad
        nunique = int(s.nunique(dropna=True))
        col_info = {
            "name": str(col),
            "dtype": str(s.dtype),
            "missing": missing,
            "unreadable": bad,
            "missing_pct": round(100 * missing / max(1, n_rows), 2),
            "unique": nunique,
            "unique_pct": round(100 * nunique / max(1, n_rows), 2),
        }
        # A small, safe sample of non-null values for context.
        sample_vals = s.dropna().astype(str).head(3).tolist()
        col_info["sample"] = sample_vals
        columns.append(col_info)

    dup_rows = int(df.duplicated().sum())

    # --- Data-quality dimensions (each 0-1) ------------------------------- #
    completeness = 1 - (total_missing / total_cells)
    # Uniqueness: penalise fully-duplicated rows.
    uniqueness = 1 - (dup_rows / max(1, n_rows))
    # Validity: fraction of columns that inferred to a concrete (non-text) type.
    # Text is "object" in pandas <3 and "str"/"string" in pandas 3.
    text_dtypes = {"object", "str", "string"}
    typed_cols = sum(1 for c in columns if c["dtype"] not in text_dtypes)
    validity = typed_cols / max(1, n_cols)
    # Consistency: penalise "junk" columns (all-null or single-value constant).
    junk_cols = sum(
        1
        for c in columns
        if c["missing_pct"] == 100.0 or (n_rows > 1 and c["unique"] <= 1)
    )
    consistency = 1 - (junk_cols / max(1, n_cols))

    dims = {
        "completeness": round(completeness, 4),
        "uniqueness": round(uniqueness, 4),
        "validity": round(validity, 4),
        "consistency": round(consistency, 4),
    }
    # Weighted overall score (completeness matters most).
    score = (
        0.40 * completeness
        + 0.25 * uniqueness
        + 0.20 * consistency
        + 0.15 * validity
    )
    quality_score = round(100 * score, 1)

    if quality_score >= 90:
        grade = "A (excellent)"
    elif quality_score >= 75:
        grade = "B (good)"
    elif quality_score >= 60:
        grade = "C (usable, review flags)"
    else:
        grade = "D (needs cleaning)"

    # Human-readable flags.
    flags: List[str] = []
    if total_missing:
        worst = max(columns, key=lambda c: c["missing_pct"])
        if total_unreadable:
            flags.append(
                f"{total_missing} missing or unreadable cells "
                f"({total_missing - total_unreadable} empty or NA, "
                f"{total_unreadable} unreadable values); worst column "
                f"'{worst['name']}' ({worst['missing_pct']}% missing or unreadable)"
            )
        else:
            flags.append(
                f"{total_missing} missing cells; worst column "
                f"'{worst['name']}' ({worst['missing_pct']}% missing)"
            )
    if dup_rows:
        flags.append(f"{dup_rows} duplicate row(s)")
    const_cols = [c["name"] for c in columns if n_rows > 1 and c["unique"] <= 1]
    if const_cols:
        flags.append(f"constant/near-empty column(s): {', '.join(const_cols)}")
    variants = category_variants(df)
    if variants:
        parts = [f"{c} ({' / '.join(_show(v) for v in vs)})" for c, vs in variants.items()]
        flags.append("values that differ only by case or spaces: " + "; ".join(parts))
    in_cells = delimiter_values(df, delimiter)
    if in_cells:
        n = sum(v["count"] for v in in_cells.values())
        col, info = next(iter(in_cells.items()))
        flags.append(
            f"{n} value(s) in {len(in_cells)} column(s) contain the file delimiter "
            f"{delimiter!r}, which may mean merged records (e.g. {col}: {info['example']})"
        )
    for col, info in (df.attrs.get("currency_text") or {}).items():
        how = ("counted as unreadable" if str(df[col].dtype) not in TEXT_DTYPES
               else "so the column was read as text")
        flags.append(f"{info['count']} value(s) in '{col}' look like currency or "
                     f"thousand-separated numbers (e.g. {info['example']}), {how}; not converted")
    for col, info in (df.attrs.get("mixed_dates") or {}).items():
        flags.append(f"dates in more than one format in '{col}' ({', '.join(info['formats'])}; "
                     f"e.g. {' / '.join(info['examples'])}); not converted")
    if not flags:
        flags.append("no major data-quality issues detected")

    return {
        "rows": n_rows,
        "cols": n_cols,
        "columns": columns,
        "duplicate_rows": dup_rows,
        "total_missing": total_missing,
        "total_unreadable": total_unreadable,
        "total_empty": total_missing - total_unreadable,
        "dimensions": dims,
        "quality_score": quality_score,
        "quality_grade": grade,
        "flags": flags,
        "category_variants": variants,
        "delimiter_values": in_cells,
    }


def profile_to_text(profile: Dict[str, Any]) -> str:
    """Render a profile as a compact natural-language report for an agent."""
    src = profile.get("source", {})
    lines: List[str] = []
    lines.append("DATA SCOUT REPORT (robust loader)")
    lines.append("================================")
    if src:
        lines.append(f"File: {src.get('file', 'n/a')}")
        sheets = src.get("sheets_available") or []
        if src.get("sheet") and sheets:
            lines.append(f"Sheet used: {src['sheet']} (first of {len(sheets)} sheet"
                         f"{'' if len(sheets) == 1 else 's'}: {', '.join(map(str, sheets))})")
        elif src.get("sheet"):
            lines.append(f"Sheet: {src['sheet']}")
        if src.get("header_row"):
            lines.append(f"Header found on row {src['header_row']} "
                         "(title rows above it were skipped)")
        lines.append(
            f"Encoding: {src.get('encoding', 'n/a')} | "
            f"Delimiter: {src.get('delimiter', 'n/a')} | "
            f"Size: {src.get('bytes', 0):,} bytes"
            + ("  [SAMPLED]" if src.get("sampled") else "")
        )
    lines.append(f"Rows: {profile['rows']:,} | Columns: {profile['cols']}")
    lines.append("")
    lines.append(f"DATA QUALITY SCORE: {profile['quality_score']}/100  —  {profile['quality_grade']}")
    d = profile["dimensions"]
    lines.append(
        f"  completeness={d['completeness']:.0%}  "
        f"uniqueness={d['uniqueness']:.0%}  "
        f"validity={d['validity']:.0%}  "
        f"consistency={d['consistency']:.0%}"
    )
    lines.append("")
    lines.append("SCHEMA")
    lines.append("------")
    shown = profile["columns"][:MAX_SCHEMA_COLUMNS]
    for c in shown:
        sample = ", ".join(c["sample"]) if c["sample"] else "—"
        lines.append(
            f"  {c['name']} :: {c['dtype']} | "
            f"missing {c['missing_pct']}%"
            + (f" (incl. {c['unreadable']} unreadable)" if c.get("unreadable") else "")
            + f" | unique {c['unique']} | e.g. {sample}"
        )
    hidden = len(profile["columns"]) - len(shown)
    if hidden > 0:
        lines.append(f"  ... and {hidden} more column(s), not listed (all are profiled and "
                     "included in the score)")
    lines.append("")
    lines.append("FLAGS")
    lines.append("-----")
    for f in profile["flags"]:
        lines.append(f"  - {f}")
    return "\n".join(lines)