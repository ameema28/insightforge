"""
Structured handoffs between pipeline agents, through ADK session state.

Session-state schema (one question at a time; the pipeline resets every key
at the start of each question):

| key              | written by                         | content                                   |
|------------------|------------------------------------|-------------------------------------------|
| question         | pipeline                           | the user's question                       |
| file_path        | pipeline                           | real path; tools only, never shown to a model |
| file_name        | pipeline                           | display name the model sees               |
| route            | flow                               | {"intent", "agents", "matched", "v", "ms"}|
| scout_result     | data_quality_report (tool_context) | rows, cols, score, grade, flags, sheet(s), column roles |
| analyst_result   | analyze_csv / group_breakdown / generate_chart | value column, numeric summary, breakdowns, chart values |
| evidence         | ToolResultPlugin                   | tool output texts the model saw (redacted) |
| scout_handoff    | flow, after the Data Scout         | text rendering of scout_result            |
| analyst_handoff  | flow, after the Analyst            | text rendering of analyst_result          |
| *_task, verifier_feedback, answer_check | flow        | routing instructions, retry note, verifier result |

Later agents read the *_handoff text through `{key?}` placeholders in their
pipeline instruction suffix (agents/pipeline_prompts.py) instead of
re-profiling the file. Numbers are written the same way the tools print them,
so the Verifier finds them in the tool outputs.
"""

from __future__ import annotations

from typing import Optional

from agents.columns import is_money
from agents.tools import fmt_num, fmt_value, measure_label

SCOUT_HEADER = "Data Scout findings (from the data_quality_report tool):"
ANALYST_HEADER = "Analyst figures (from the analysis tools):"


def _join(values) -> str:
    values = [str(v) for v in (values or []) if v]
    return ", ".join(values) if values else "none"


def scout_handoff(r: Optional[dict]) -> str:
    if not r:
        return ""
    roles = r.get("roles") or {}
    lines = [SCOUT_HEADER, f"- file: {r.get('file')}"]
    if r.get("sheets"):
        lines.append(f"- sheet used: {r.get('sheet')} (first of {len(r['sheets'])} sheet(s): "
                     f"{_join(r['sheets'])})")
    lines += [
        f"- rows: {fmt_num(r['rows'])} | columns: {r['cols']}",
        f"- quality score: {r['quality_score']}/100 ({r['grade']})",
        f"- value column: {roles.get('value_column') or 'none'}",
        f"- group columns: {_join(roles.get('groups'))}",
        f"- measure columns: {_join(roles.get('measures'))}",
        f"- flag columns: {_join(roles.get('flags'))}",
        f"- ID-like columns: {_join(roles.get('ids'))}",
        f"- date columns: {_join(roles.get('dates'))}",
        f"- all columns: {_join(roles.get('columns'))}",
    ]
    lines += [f"- quality flag: {f}" for f in r.get("flags", [])]
    return "\n".join(lines)


def breakdown_lines(b: dict, limit: int = 16) -> list[str]:
    if b["kind"] == "rate":
        head = f"- {b['measure']} = {b.get('label', 'Yes')} rate by {b['group']} (top: {b.get('top')}):"
        items = [f"  - {k}: {v:.1f}%" for k, v in list(b["values"].items())[:limit]]
    else:
        what = measure_label(b["measure"], b["kind"])
        head = f"- {what} by {b['group']} (top: {b.get('top')}):"
        items = [f"  - {k}: {fmt_value(v, b['measure'], b['kind'])}"
                 for k, v in list(b["values"].items())[:limit]]
    return [head, *items]


def _summary_value(col: str, v: float) -> str:
    """min/max/total: whole numbers without decimals unless money-like (A5)."""
    if not is_money(col) and abs(v - round(v)) < 1e-9:
        return f"{v:.0f}"
    return f"{v:.2f}"


def analyst_handoff(r: Optional[dict]) -> str:
    if not r:
        return ""
    lines = [ANALYST_HEADER, f"- value column: {r.get('value_column') or 'none'}"]
    for col, s in (r.get("numeric") or {}).items():
        lines.append(f"- {col}: mean={s['mean']:.2f}, min={_summary_value(col, s['min'])}, "
                     f"max={_summary_value(col, s['max'])}, "
                     f"total={_summary_value(col, s['sum'])}")
    # a Yes/No rate (churn-type files) first: it is the main finding (C5)
    for b in sorted(r.get("breakdowns") or [], key=lambda b: b["kind"] != "rate"):
        lines += breakdown_lines(b)
    chart = r.get("chart")
    if chart:
        lines.append(f"- chart shown: {chart['type']} chart of {chart.get('what') or chart.get('y')}"
                     f" by {chart['x']}")
        for k, v in list(chart.get("values", {}).items())[:16]:
            lines.append(f"  - {k}: {fmt_value(v, chart.get('y'), chart.get('kind', 'total'))}")
    return "\n".join(lines)


def parse_lines(text: str) -> dict[str, str]:
    """'- key: value' lines -> {key: value} (first occurrence wins)."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        if line.startswith("- ") and ": " in line:
            k, v = line[2:].split(": ", 1)
            out.setdefault(k.strip(), v.strip())
    return out


def roles_from_handoff(text: str) -> dict:
    """Column roles back from a scout handoff (used by the offline stand-ins)."""
    kv = parse_lines(text)

    def lst(key):
        v = kv.get(key, "none")
        return [] if v == "none" else [x.strip() for x in v.split(", ")]

    value = kv.get("value column")
    return {"value_column": None if value in (None, "none") else value,
            "groups": lst("group columns"), "measures": lst("measure columns"),
            "flags": lst("flag columns"), "ids": lst("ID-like columns"),
            "dates": lst("date columns"), "columns": lst("all columns")}
