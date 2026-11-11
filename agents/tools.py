"""
Enhanced InsightForge Data Tools

Adds product-level and region-level aggregation.
Compatible with Pylance strict type checking.
"""
import os
import re
import pandas as pd
from typing import List, Tuple


TABLE_EXTENSIONS = (".csv", ".xlsx")
PROFILE_EXTENSIONS = (".csv", ".tsv", ".txt", ".xlsx")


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


def _get_product_breakdown(df: pd.DataFrame) -> str:
    """Generate product-level revenue and units breakdown."""
    if 'Product' not in df.columns or 'Revenue' not in df.columns:
        return ""

    # Group by product and sum revenue
    grouped = df.groupby('Product', as_index=False).agg({'Revenue': 'sum'})
    # Sort by revenue descending using explicit boolean
    grouped = grouped.sort_values(by='Revenue', ascending=False)  # type: ignore

    lines: List[str] = ["\nPRODUCT-LEVEL BREAKDOWN", "-" * 30]
    if len(grouped):
        lines.append(f"  Top product by revenue: {grouped.iloc[0]['Product']}")

    for idx in range(len(grouped)):
        product_name = str(grouped.iloc[idx]['Product'])
        revenue = float(grouped.iloc[idx]['Revenue'])

        units_str = ""
        if 'Units' in df.columns:
            units_for_product = df[df['Product'] == product_name]['Units']
            if len(units_for_product) > 0:
                units_val = int(units_for_product.sum())
                units_str = f", {units_val} units"

        lines.append(f"  {product_name}: ${revenue:,.0f} revenue{units_str}")

    return "\n".join(lines)


def _get_region_breakdown(df: pd.DataFrame) -> str:
    """Generate region-level revenue and units breakdown."""
    if 'Region' not in df.columns or 'Revenue' not in df.columns:
        return ""

    grouped = df.groupby('Region', as_index=False).agg({'Revenue': 'sum'})
    grouped = grouped.sort_values(by='Revenue', ascending=False)  # type: ignore

    lines: List[str] = ["\nREGION-LEVEL BREAKDOWN", "-" * 30]
    if len(grouped):
        lines.append(f"  Top region by revenue: {grouped.iloc[0]['Region']}")

    for idx in range(len(grouped)):
        region_name = str(grouped.iloc[idx]['Region'])
        revenue = float(grouped.iloc[idx]['Revenue'])

        units_str = ""
        if 'Units' in df.columns:
            units_for_region = df[df['Region'] == region_name]['Units']
            if len(units_for_region) > 0:
                units_val = int(units_for_region.sum())
                units_str = f", {units_val} units"

        lines.append(f"  {region_name}: ${revenue:,.0f} revenue{units_str}")

    return "\n".join(lines)


def data_quality_report(file_path: str) -> str:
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
    is_valid, error_msg = _validate_file_path(file_path, PROFILE_EXTENSIONS)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg}"
    try:
        from agents.data_loader import load_dataframe, profile_to_text

        _df, profile = load_dataframe(file_path)
        return _redact_pii(profile_to_text(profile))
    except ValueError as e:
        return f"SECURITY_ERROR: {str(e)}"
    except Exception as e:
        return f"PROCESSING_ERROR: {str(e)}"


def analyze_csv(file_path: str) -> str:
    """
    Loads a CSV or Excel file and returns a structured summary.
    """
    is_valid, error_msg = _validate_file_path(file_path)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg}"

    try:
        abs_path = os.path.abspath(file_path)
        df = _robust_read(abs_path)

        row_count = len(df)
        column_names = list(df.columns)
        dtype_map = {str(col): str(dtype) for col, dtype in df.dtypes.items()}
        missing_counts = df.isnull().sum().to_dict()
        total_missing = int(sum(missing_counts.values()))
        # Values the loader couldn't parse (e.g. "abc" in a number column) are
        # missing after loading; say how many of the total they are.
        unreadable = int(sum(df.attrs.get("unreadable", {}).values()))
        missing_note = (f" ({total_missing - unreadable} empty or NA, {unreadable} unreadable)"
                        if unreadable else "")

        numeric_df = df.select_dtypes(include=["number"])
        if not numeric_df.empty:
            desc = numeric_df.describe().to_dict()
            numeric_summary = "\n".join(
                f"  {col}: mean={stats.get('mean', 'N/A'):.2f}, "
                f"std={stats.get('std', 'N/A'):.2f}, "
                f"min={stats.get('min', 'N/A'):.2f}, "
                f"max={stats.get('max', 'N/A'):.2f}"
                for col, stats in desc.items()
            )
        else:
            numeric_summary = "No numeric columns detected."

        product_breakdown = _get_product_breakdown(df)
        region_breakdown = _get_region_breakdown(df)

        report = f"""DATA SCOUT REPORT
==================
File: {os.path.basename(abs_path)}
Rows: {row_count}
Columns: {len(column_names)}
Column Names: {', '.join(column_names)}
Data Types: {dtype_map}
Missing Values (Total): {total_missing}{missing_note}
Missing Breakdown: {missing_counts}

NUMERIC SUMMARY
---------------
{numeric_summary}
{product_breakdown}
{region_breakdown}

DATA QUALITY FLAGS
------------------
{"ALERT: Missing values detected in " + ", ".join(str(k) for k, v in missing_counts.items() if v > 0) if total_missing > 0 else "No missing values detected."}"""

        return _redact_pii(report.strip())

    except Exception as e:
        return f"PROCESSING_ERROR: {str(e)}"


def generate_chart(file_path: str, x_column: str, y_column: str, chart_type: str = "bar") -> str:
    """
    Generates a chart from a CSV/Excel file and returns it as a base64 PNG string.
    Aggregates data if x_column has duplicate values.
    """
    is_valid, error_msg = _validate_file_path(file_path)
    if not is_valid:
        return f"SECURITY_ERROR: {error_msg}"

    try:
        abs_path = os.path.abspath(file_path)
        df = _robust_read(abs_path)

        if x_column not in df.columns:
            return f"ERROR: Column '{x_column}' not found. Available: {list(df.columns)}"
        if y_column not in df.columns:
            return f"ERROR: Column '{y_column}' not found. Available: {list(df.columns)}"

        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import base64
        import io

        # AGGREGATE: If x has duplicates, sum the y values
        if df[x_column].duplicated().any():
            df = df.groupby(x_column, as_index=False)[y_column].sum()

        if chart_type not in ("bar", "line", "scatter"):
            return f"ERROR: Unsupported chart_type '{chart_type}'. Use: bar, line, scatter."

        fig = plt.figure(figsize=(10, 6))
        try:
            if chart_type == "bar":
                df.plot(x=x_column, y=y_column, kind="bar", ax=plt.gca(), legend=False)
            elif chart_type == "line":
                df.plot(x=x_column, y=y_column, kind="line", ax=plt.gca(), legend=False,
                        marker='o')
            else:
                df.plot(x=x_column, y=y_column, kind="scatter", ax=plt.gca())

            plt.title(f"{y_column} by {x_column}")
            plt.xlabel(x_column)
            plt.ylabel(y_column)
            plt.xticks(rotation=45, ha='right')
            plt.tight_layout()

            buf = io.BytesIO()
            plt.savefig(buf, format="png", dpi=150, bbox_inches="tight")
        finally:
            plt.close(fig)  # never leak a figure, even when plotting fails
        img_base64 = base64.b64encode(buf.getvalue()).decode("utf-8")

        return f"data:image/png;base64,{img_base64}"

    except Exception as e:
        return f"PROCESSING_ERROR: {str(e)}"