"""
InsightForge data tools (plain Python; used by the ADK agents and the MCP server).

- data_quality_report: robust loader + 0-100 quality score for any table.
- analyze_csv: row/column counts, missing values, a numeric summary of the
  measure columns, and totals (or counts, or yes-rates) by the best group
  columns. Column roles come from agents/columns.py (no hard-coded schema).
- group_breakdown: one breakdown for a chosen group column and measure.
- generate_chart: bar/line/scatter chart as a base64 PNG data URI.

Every message names the file only, never a server folder.
"""
import os
import re
from typing import List, Optional, Tuple

import pandas as pd

from agents import columns as colroles

TABLE_EXTENSIONS = (".csv", ".xlsx")
PROFILE_EXTENSIONS = (".csv", ".tsv", ".txt", ".xlsx")
MAX_BARS = 15  # bars shown in a chart / items in a breakdown; the rest go to "Other"
MAX_LISTED_COLUMNS = 40  # column names listed in text (wide files are summarised)
CHART_TYPES = ("bar", "line", "scatter")
COUNT_WORDS = ("", "count", "rows", "row count", "number of rows")


def _inside_allowed_roots(path: str) -> bool:
    """True if `path` (symlinks resolved) is inside one of the data roots."""
    from agents.settings import data_roots

    real = os.path.realpath(path)
    for root in data_roots():
        root_real = os.path.realpath(str(root))
        try:
            if os.path.commonpath([real, root_real]) == root_real:
                return True
        except ValueError:  # different drives on Windows
            continue
    return False


def _validate_file_path(
    file_path: str, allowed_extensions: Tuple[str, ...] = TABLE_EXTENSIONS
) -> Tuple[bool, str]:
    """Security guardrail: Validate file path before processing."""
    if not file_path or not isinstance(file_path, str):
        return False, "Invalid file path provided."

    abs_path = os.path.abspath(file_path)
    name = os.path.basename(abs_path)  # never echo server folders to the visitor

    if not os.path.exists(abs_path):
        return False, f"File not found: {name}"

    if not os.path.isfile(abs_path):
        return False, f"Path is not a file: {name}"

    if not abs_path.lower().endswith(allowed_extensions):
        return False, (
            f"Invalid file type: {os.path.splitext(abs_path)[1]}. "
            f"Allowed: {', '.join(allowed_extensions)}"
        )

    if not _inside_allowed_roots(abs_path):
        return False, "Access denied: the file is outside the allowed data folders."

    return True, ""


def _redact_pii(text: str) -> str:
    """Security guardrail: Redact common PII patterns from text output."""
    text = re.sub(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
        "[REDACTED-EMAIL]",
        text,
    )
    text = re.sub(
        r"(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}",
        "[REDACTED-PHONE]",
        text,
    )
    text = re.sub(
        r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b",
        "[REDACTED-SSN]",
        text,
    )
    return text


_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\\/\s'\"]+)+[\\/]([^\\/\s'\"]+)")


def safe_error(error: Exception, abs_path: Optional[str] = None) -> str:
    """Error text with server folders removed: only file names remain."""
    text = str(error)
    if abs_path:
        text = text.replace(abs_path, os.path.basename(abs_path))
        text = text.replace(os.path.dirname(abs_path), "")
    return _ABS_PATH_RE.sub(r"\1", text)


def _resolve(file_path: str, tool_context=None) -> Tuple[str, str]:
    """(path to read, name to show) for a tool call.

    Inside the app pipeline (an ADK `tool_context` is passed) the session's
    own file, kept in session state as "file_path", is the only file a tool
    can read; the model sees and passes only its display name ("file_name").
    Called directly (tests, MCP) the given path is used.
    """
    state = getattr(tool_context, "state", None)
    real = state.get("file_path") if state is not None else None
    if real:
        return str(real), str(state.get("file_name") or os.path.basename(str(real)))
    return file_path, os.path.basename(os.path.abspath(file_path or ""))


def _put_state(tool_context, key: str, value) -> None:
    """Write a JSON-able value to session state (no-op outside ADK)."""
    if tool_context is not None:
        tool_context.state[key] = value


def _merge_analyst(tool_context, **update) -> None:
    if tool_context is None:
        return
    current = dict(tool_context.state.get("analyst_result") or {})
    extra = update.pop("extra_breakdowns", [])
    current.update(update)
    if extra:
        keep = [b for b in current.get("breakdowns", [])
                if (b["group"], b["measure"]) not in {(e["group"], e["measure"]) for e in extra}]
        current["breakdowns"] = keep + list(extra)
    tool_context.state["analyst_result"] = current


def _robust_read(abs_path: str):
    """Read CSV/TSV/Excel with encoding + delimiter auto-detection.

    Falls back to plain pandas if the robust loader is unavailable, so this
    never makes an already-working path worse.
    """
    try:
        from agents.data_loader import load_dataframe
        df, _profile = load_dataframe(abs_path)
        return df
    except Exception:
        import pandas as _pd
        if abs_path.lower().endswith((".xlsx", ".xls")):
            return _pd.read_excel(abs_path)
        return _pd.read_csv(abs_path, sep=None, engine="python")


# --------------------------------------------------------------------------- #
# Formatting and breakdowns
# --------------------------------------------------------------------------- #
def fmt_num(value: float) -> str:
    """1600 -> '1,600'; 2483.874 -> '2,483.87' (thousands commas, no currency)."""
    v = float(value)
    return f"{v:,.0f}" if abs(v - round(v)) < 1e-9 else f"{v:,.2f}"


def fmt_value(value: float, column: Optional[str] = None, kind: str = "total") -> str:
    """A figure as shown in answers (A5): money-like columns with 2 decimals
    ('1,600.00'), whole numbers and counts without decimals ('128'), other
    values with 2 decimals. `kind` 'count' is always a whole number."""
    v = float(value)
    if kind == "count":
        return f"{v:,.0f}"
    if column is not None and colroles.is_money(column):
        return f"{v:,.2f}"
    return fmt_num(v)


def _stat(value: float, integer: bool) -> str:
    """A numeric-summary figure: whole-number columns keep whole totals/min/max."""
    v = float(value)
    return f"{v:.0f}" if integer and abs(v - round(v)) < 1e-9 else f"{v:.2f}"


def measure_label(measure: Optional[str], kind: str) -> str:
    """'total amount', 'average MonthlyCharges' or 'row count'."""
    if kind == "count" or not measure:
        return "row count"
    return f"{'average' if kind == 'average' else 'total'} {measure}"


def find_column(df: pd.DataFrame, name: str) -> Optional[str]:
    """Exact column name, else case/space-insensitive match."""
    if name in df.columns:
        return name
    key = " ".join(colroles.words(name))
    for c in df.columns:
        if " ".join(colroles.words(c)) == key or str(c).strip().casefold() == name.strip().casefold():
            return c
    return None


def _available(df: pd.DataFrame) -> str:
    return ", ".join(str(c) for c in df.columns)


def _cap(series: pd.Series, limit: int = MAX_BARS) -> pd.Series:
    """Largest `limit` items, the rest summed into one 'Other (N more)' item."""
    series = series.sort_values(ascending=False)
    if len(series) <= limit:
        return series
    head, rest = series.iloc[:limit], series.iloc[limit:]
    return pd.concat([head, pd.Series({f"Other ({len(rest)} more)": rest.sum()})])


def breakdown_values(df: pd.DataFrame, group: str, measure: Optional[str]) -> Tuple[str, pd.Series]:
    """(kind, values) for one group column: 'total' (sum of a numeric measure),
    'average' (mean of a price/rate-like measure, see columns.aggregation),
    'rate' (share of 'yes' in a flag column, 0-100) or 'count' (rows).
    Largest first; 'Other' (the rest) is summed for totals and counts and
    left out for averages and rates, where a sum would mean nothing."""
    g = df[group].astype("string")
    if measure and colroles.is_flag(df[measure]):
        pos = colroles.flag_positive(df[measure])
        rates = pos.groupby(g).mean().dropna() * 100
        return "rate", rates.sort_values(ascending=False)
    if measure and colroles.aggregation(measure) == "mean":
        means = df[measure].groupby(g).mean().dropna().sort_values(ascending=False)
        return "average", means.iloc[:MAX_BARS]
    if measure:
        return "total", _cap(df[measure].groupby(g).sum())
    return "count", _cap(g.value_counts())


def breakdown_record(df: pd.DataFrame, group: str, measure: Optional[str]) -> dict:
    """A breakdown as a JSON-able dict for session state (values as shown in text)."""
    kind, vals = breakdown_values(df, group, measure)
    rec = {"group": str(group), "measure": measure, "kind": kind,
           "values": {str(k): round(float(v), 2) for k, v in vals.items()}}
    if kind == "rate":
        rec["label"] = colroles.positive_label(df[measure])
    if len(vals):
        rec["top"] = str(vals.index[0])
    return rec


def breakdown_text(df: pd.DataFrame, group: str, measure: Optional[str]) -> str:
    """One labelled breakdown section (plain text lines)."""
    kind, vals = breakdown_values(df, group, measure)
    if vals.empty:
        return ""
    top = vals.index[0]
    if kind == "rate":
        label = colroles.positive_label(df[measure])
        g = df[group].astype("string")
        pos = colroles.flag_positive(df[measure])
        counts = pos.groupby(g).agg(["sum", "count"])
        lines = [f"\nRATE BREAKDOWN: {measure} = {label} by {group}", "-" * 30,
                 f"  Highest {measure} = {label} rate: {top} ({vals.iloc[0]:.1f}%)"]
        for k, v in vals.items():
            n_yes, n = int(counts.loc[k, "sum"]), int(counts.loc[k, "count"])
            lines.append(f"  {k}: {v:.1f}% {label} ({n_yes} of {n})")
        return "\n".join(lines)
    what = measure_label(measure, kind)
    lines = [f"\n{str(group).upper()}-LEVEL BREAKDOWN ({what})", "-" * 30,
             f"  Top {group} by {what}: {top} ({fmt_value(vals.iloc[0], measure, kind)})"]
    units = colroles.role_column(df, "units")
    for k, v in vals.items():
        extra = ""
        if (kind == "total" and units and units != measure and not str(k).startswith("Other (")
                and pd.api.types.is_numeric_dtype(df[units])):
            unit_total = df.loc[df[group].astype("string") == k, units].sum()
            extra = f", {fmt_value(unit_total, units)} {units}"
        lines.append(f"  {k}: {fmt_value(v, measure, kind)} {what}{extra}")
    return "\n".join(lines)


def _default_rate_column(df: pd.DataFrame) -> Optional[str]:
    """The flag column most likely to be an outcome (churn, returned, ...)."""
    flags = colroles.flag_columns(df)
    for word in ("churn", "churned", "returned", "cancelled", "canceled", "default",
                 "fraud", "converted", "active"):
        for c in flags:
            if word in colroles.words(c):
                return c
    text_flags = [c for c in flags if not pd.api.types.is_numeric_dtype(df[c])]
    return text_flags[-1] if text_flags else None


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
def scout_record(profile: dict, df: pd.DataFrame, name: str) -> dict:
    """The Data Scout's structured result for session state."""
    src = profile.get("source", {})
    return {
        "file": name,
        "rows": profile["rows"],
        "cols": profile["cols"],
        "quality_score": profile["quality_score"],
        "grade": profile["quality_grade"],
        "dimensions": profile["dimensions"],
        "flags": list(profile["flags"]),
        "duplicate_rows": profile["duplicate_rows"],
        "total_missing": profile["total_missing"],
        "total_empty": profile["total_empty"],
        "total_unreadable": profile["total_unreadable"],
        "missing_by_column": {c["name"]: c["missing"] for c in profile["columns"] if c["missing"]},
        "sheet": src.get("sheet") if src.get("sheets_available") else None,
        "sheets": list(src.get("sheets_available") or []),
        "roles": colroles.column_roles(df),
        # {column: up to 3 spellings of one value}, e.g. HEADSET / Headset (C2)
        "variants": {c: [f"'{v}'" if v != v.strip() else v for v in vs]
                     for c, vs in (profile.get("category_variants") or {}).items()},
    }


def data_quality_report(file_path: str, tool_context=None) -> str:
    """
    Robustly load a messy real-world CSV/TSV/Excel file and return a schema +
    data-quality report with a 0-100 quality score.

    Unlike analyze_csv (schema-specific), this works on ANY tabular file:
    it auto-detects encoding and delimiter, tolerates quoted/ragged rows,
    infers column types, and scores completeness/uniqueness/validity/consistency.

    Args:
        file_path: Path to a .csv, .tsv, .txt or .xlsx file inside the data folders.

    Returns:
        A natural-language data-quality report, or SECURITY_ERROR / PROCESSING_ERROR.
    """
    path, name = _resolve(file_path, tool_context)
    is_valid, error_msg = _validate_file_path(path, PROFILE_EXTENSIONS)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg.replace(os.path.basename(path), name)}"
    abs_path = os.path.abspath(path)
    try:
        from agents.data_loader import load_dataframe, profile_to_text

        df, profile = load_dataframe(abs_path)
        profile.setdefault("source", {})["file"] = name
        _put_state(tool_context, "scout_result", scout_record(profile, df, name))
        return _redact_pii(profile_to_text(profile))
    except ValueError as e:
        return f"SECURITY_ERROR: {safe_error(e, abs_path)}"
    except Exception as e:
        return f"PROCESSING_ERROR: {safe_error(e, abs_path)}"


def analyze_csv(file_path: str, tool_context=None) -> str:
    """
    Load a CSV or Excel file and return summary statistics: rows, columns,
    missing values, mean/std/min/max/total of the measure columns, and totals
    (or row counts, or yes-rates of a flag column) by the main group columns.
    ID-like columns are never treated as measures or groups.
    """
    path, name = _resolve(file_path, tool_context)
    is_valid, error_msg = _validate_file_path(path)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg.replace(os.path.basename(path), name)}"

    abs_path = os.path.abspath(path)
    try:
        df = _robust_read(abs_path)
        text = _redact_pii(_analysis_text(df, name))
        _merge_analyst(tool_context, **_analysis_record(df))
        return text
    except Exception as e:
        return f"PROCESSING_ERROR: {safe_error(e, abs_path)}"


def _analysis_record(df: pd.DataFrame) -> dict:
    value = colroles.value_column(df)
    groups = colroles.group_columns(df)
    numeric = {}
    for c in colroles.measure_columns(df):
        s = df[c]
        numeric[str(c)] = {k: round(float(getattr(s, k)()), 2) for k in ("mean", "min", "max", "sum")}
    breakdowns = [breakdown_record(df, g, value) for g in groups[:2]]
    rate_col = _default_rate_column(df)
    if rate_col and groups:
        breakdowns.append(breakdown_record(df, groups[0], rate_col))
    return {"rows": len(df), "cols": int(df.shape[1]), "value_column": value,
            "numeric": numeric, "breakdowns": breakdowns}


def _analysis_text(df: pd.DataFrame, name: str) -> str:
    column_names = [str(c) for c in df.columns]
    missing_counts = {str(k): int(v) for k, v in df.isnull().sum().items()}
    total_missing = int(sum(missing_counts.values()))
    # Values the loader couldn't parse (e.g. "abc" in a number column) are
    # missing after loading; say how many of the total they are.
    unreadable = int(sum(df.attrs.get("unreadable", {}).values()))
    missing_note = (f" ({total_missing - unreadable} empty or NA, {unreadable} unreadable)"
                    if unreadable else "")
    ids = colroles.id_columns(df)
    flags = colroles.flag_columns(df)
    measures = colroles.measure_columns(df)
    value = colroles.value_column(df)
    groups = colroles.group_columns(df)

    listed = ", ".join(column_names[:MAX_LISTED_COLUMNS])
    if len(column_names) > MAX_LISTED_COLUMNS:
        listed += f", ... and {len(column_names) - MAX_LISTED_COLUMNS} more"
    lines: List[str] = [
        "DATA SCOUT REPORT",
        "==================",
        f"File: {name}",
        f"Rows: {len(df)}",
        f"Columns: {len(column_names)}",
        f"Column Names: {listed}",
        ("Value column used: " + value) if value else
        ("Value column used: none (no numeric column is named like revenue, sales, amount, "
         "total, charges, cost, price, fee, spend, payment or income)"),
        f"Missing Values (Total): {total_missing}{missing_note}",
    ]
    nonzero = [f"{k} {v}" for k, v in missing_counts.items() if v]
    if nonzero:
        more = f", ... and {len(nonzero) - MAX_LISTED_COLUMNS} more" \
            if len(nonzero) > MAX_LISTED_COLUMNS else ""
        lines.append("Missing by column: " + ", ".join(nonzero[:MAX_LISTED_COLUMNS]) + more)
    if ids:
        lines.append("ID-like columns (not used as measures or groups): " + ", ".join(ids))
    if flags:
        lines.append("Flag columns (yes/no or 0/1; counted, not averaged): " + ", ".join(flags))

    lines += ["", "NUMERIC SUMMARY", "---------------"]
    if measures:
        for c in measures:
            s = df[c]
            whole = not colroles.is_money(c) and bool(((s.dropna() % 1) == 0).all())
            lines.append(f"  {c}: mean={s.mean():.2f}, std={s.std():.2f}, "
                         f"min={_stat(s.min(), whole)}, max={_stat(s.max(), whole)}, "
                         f"total={_stat(s.sum(), whole)}")
    else:
        lines.append("No numeric measure columns detected.")

    for g in groups[:2]:
        section = breakdown_text(df, g, value)
        if section:
            lines.append(section)
    rate_col = _default_rate_column(df)
    if rate_col and groups:
        lines.append(breakdown_text(df, groups[0], rate_col))

    lines += ["", "DATA QUALITY FLAGS", "------------------"]
    lines.append("ALERT: Missing values detected in " + ", ".join(k for k, v in missing_counts.items() if v)
                 if total_missing else "No missing values detected.")
    return "\n".join(lines).strip()


def group_breakdown(file_path: str, group_column: str, measure_column: str = "",
                    tool_context=None) -> str:
    """
    Break a table down by one group column.

    Args:
        file_path: Path to the .csv or .xlsx file.
        group_column: Column to group by (e.g. "Region", "Contract").
        measure_column: Optional. A numeric column gives totals per group; a
            yes/no or 0/1 column gives the percentage of "yes" per group; empty
            gives the number of rows per group.

    Returns:
        Plain-text lines with the top group first, or an ERROR message.
    """
    path, name = _resolve(file_path, tool_context)
    is_valid, error_msg = _validate_file_path(path)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg.replace(os.path.basename(path), name)}"
    abs_path = os.path.abspath(path)
    try:
        df = _robust_read(abs_path)
        g = find_column(df, group_column)
        if g is None:
            return f"ERROR: Column '{group_column}' not found. Available: {_available(df)}"
        if colroles.is_id_like(df, g):
            return (f"ERROR: '{g}' is an ID-like column, so grouping by it isn't meaningful. "
                    f"Group columns: {', '.join(colroles.group_columns(df)) or 'none'}")
        m = None
        if measure_column.strip().lower() not in COUNT_WORDS:
            m = find_column(df, measure_column)
            if m is None:
                return f"ERROR: Column '{measure_column}' not found. Available: {_available(df)}"
            if not (colroles.is_flag(df[m]) or pd.api.types.is_numeric_dtype(df[m])):
                return f"ERROR: '{m}' is neither numeric nor a yes/no column."
        text = _redact_pii(breakdown_text(df, g, m).strip())
        _merge_analyst(tool_context, extra_breakdowns=[breakdown_record(df, g, m)])
        return text
    except Exception as e:
        return f"PROCESSING_ERROR: {safe_error(e, abs_path)}"


def chart_series(df: pd.DataFrame, x: str, y: Optional[str], chart_type: str) -> pd.Series:
    """Values a bar/line chart plots: y summed (or rows counted) per x.

    Bars: largest first, at most MAX_BARS, the rest as "Other". Lines: in x
    order (dates or categories), not capped.
    """
    mean = bool(y) and colroles.aggregation(y) == "mean"
    if chart_type == "line":
        if not y:
            return df.groupby(x).size().sort_index()
        grouped = df.groupby(x)[y]
        return (grouped.mean() if mean else grouped.sum()).sort_index()
    key = df[x].astype("string") if not pd.api.types.is_numeric_dtype(df[x]) else df[x]
    if mean:
        return df[y].groupby(key).mean().dropna().sort_values(ascending=False).iloc[:MAX_BARS]
    vals = df[y].groupby(key).sum() if y else key.value_counts()
    return _cap(vals)


def _label(key) -> str:
    """A chart item as text: midnight timestamps as plain dates (2026-01-01)."""
    if isinstance(key, pd.Timestamp) and key == key.normalize():
        return key.strftime("%Y-%m-%d")
    return str(key)


def chart_kind(y: Optional[str]) -> str:
    """Breakdown kind a bar/line chart of y plots: total, average or count."""
    if not y:
        return "count"
    return "average" if colroles.aggregation(y) == "mean" else "total"


def generate_chart(file_path: str, x_column: str, y_column: str, chart_type: str = "bar",
                   tool_context=None) -> str:
    """
    Generates a chart from a CSV/Excel file and returns it as a base64 PNG string.
    Bar and line charts sum y per x value (use y_column="count" to count rows);
    bar charts show the largest 15 bars, the rest as "Other". ID-like columns
    (IDs, codes, postal codes) can't be used as the x axis.
    """
    path, name = _resolve(file_path, tool_context)
    is_valid, error_msg = _validate_file_path(path)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg.replace(os.path.basename(path), name)}"

    abs_path = os.path.abspath(path)
    try:
        df = _robust_read(abs_path)
        if chart_type not in CHART_TYPES:
            return f"ERROR: Unsupported chart_type '{chart_type}'. Use: bar, line, scatter."
        x = find_column(df, x_column)
        if x is None:
            return f"ERROR: Column '{x_column}' not found. Available: {_available(df)}"
        y: Optional[str] = None
        if not (y_column.strip().lower() in COUNT_WORDS and find_column(df, y_column) is None):
            y = find_column(df, y_column)
            if y is None:
                return f"ERROR: Column '{y_column}' not found. Available: {_available(df)}"
        if colroles.is_id_like(df, x):
            groups = ", ".join(colroles.group_columns(df)) or "none"
            return (f"ERROR: '{x}' is an ID-like column and can't be a chart axis. "
                    f"Group columns: {groups}")
        if y is not None and chart_type != "scatter" and not pd.api.types.is_numeric_dtype(df[y]):
            return f"ERROR: '{y}' is not numeric; use a numeric column or y_column='count'."

        import base64
        import io

        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        y_label = y or "Row count"
        fig = plt.figure(figsize=(10, 6))
        try:
            ax = plt.gca()
            if chart_type == "scatter":
                if y is None:
                    return "ERROR: A scatter chart needs a numeric y_column."
                df.plot(x=x, y=y, kind="scatter", ax=ax)
                _merge_analyst(tool_context, chart={"x": str(x), "y": y, "type": "scatter",
                                                    "values": {}, "top": None})
            else:
                series = chart_series(df, x, y, chart_type)
                if series.empty:
                    return "ERROR: there are no values to plot for this column pair."
                series.plot(kind=chart_type, ax=ax, legend=False,
                            **({"marker": "o"} if chart_type == "line" else {}))
                shown = series.head(MAX_BARS + 1)
                what = measure_label(y, chart_kind(y))
                y_label = what[0].upper() + what[1:]
                _merge_analyst(tool_context, chart={
                    "x": str(x), "y": y, "type": chart_type, "kind": chart_kind(y),
                    "what": what,
                    "values": {_label(k): round(float(v), 2) for k, v in shown.items()},
                    "top": (_label(series.sort_values(ascending=False).index[0])
                            if len(series) else None),
                })
            plt.title(f"{y_label} by {x}")  # e.g. "Total amount by region" (A6)
            plt.xlabel(x)
            plt.ylabel(y_label)
            plt.xticks(rotation=45, ha="right")
            plt.tight_layout()
            buf = io.BytesIO()
            plt.savefig(buf, format="png", dpi=150, bbox_inches="tight")
        finally:
            plt.close(fig)  # never leak a figure, even when plotting fails
        img_base64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:image/png;base64,{img_base64}"

    except Exception as e:
        return f"PROCESSING_ERROR: {safe_error(e, abs_path)}"
