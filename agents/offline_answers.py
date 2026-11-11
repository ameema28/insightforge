"""
Offline demo mode: answer-first replies from fixed rules.

Every figure in a reply is copied from a tool's printed output (the text
the tools return), so the Verifier can find it there. Nothing here computes
a new number. Questions the rules don't cover get an honest fallback answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from agents.columns import ROLE_SYNONYMS, mentioned_columns, words

HIGH = {"highest", "top", "most", "best", "largest", "biggest", "max", "maximum", "leading"}
LOW = {"lowest", "least", "worst", "smallest", "bottom", "min", "minimum", "fewest"}
RATE = {"rate", "rates", "percentage", "percent", "share", "proportion"}
UNITS = set(ROLE_SYNONYMS["units"])
MAX_BULLETS = 3
TOP_N = 10      # items listed under a top-item answer (C6)
MAX_RISKS = 4   # risks in a summary (C4)


# --------------------------------------------------------------------------- #
# Parsing the tools' printed text
# --------------------------------------------------------------------------- #
@dataclass
class Breakdown:
    group: str
    what: str            # "total Revenue", "row count" or "Churn = Yes rate"
    kind: str            # "total", "count", "rate"
    measure: Optional[str] = None
    label: Optional[str] = None
    items: list = field(default_factory=list)   # [(name, value_text, extra_text)]

    def find(self, name: str):
        for item in self.items:
            if item[0].casefold() == name.casefold():
                return item
        return None


_SECTION = re.compile(r"^(?P<g>.+)-LEVEL BREAKDOWN \((?P<what>(?P<agg>total|average) (?P<m>.+)"
                      r"|row count)\)$")
_RATE_SECTION = re.compile(r"^RATE BREAKDOWN: (?P<m>.+) = (?P<label>.+) by (?P<g>.+)$")
_TOP = re.compile(r"^  Top (?P<g>.+) by (?P<what>.+): (?P<k>.+) \((?P<v>[-\d,.]+)\)$")
_ITEM = re.compile(r"^  (?P<k>.+?): (?P<v>-?[\d,]+(?:\.\d+)?) (?:total .+?|average .+?|row count)"
                   r"(?:, (?P<u>-?[\d,]+(?:\.\d+)?) (?P<un>.+))?$")
_RATE_ITEM = re.compile(r"^  (?P<k>.+?): (?P<v>[\d.]+)% (?P<label>\S+) \((?P<n>\d+) of (?P<t>\d+)\)$")


def parse_breakdowns(text: str) -> list[Breakdown]:
    out: list[Breakdown] = []
    cur: Optional[Breakdown] = None
    for line in (text or "").splitlines():
        m = _SECTION.match(line.strip())
        if m:

            cur = Breakdown(group=m.group("g"), what=m.group("what"),
                            kind=m.group("agg") or "count", measure=m.group("m"))
            out.append(cur)
            continue
        m = _RATE_SECTION.match(line.strip())
        if m:
            cur = Breakdown(group=m.group("g"), what=f"{m.group('m')} = {m.group('label')} rate",
                            kind="rate", measure=m.group("m"), label=m.group("label"))
            out.append(cur)
            continue
        if cur is None or (line.strip() and set(line.strip()) <= set("-=")):
            continue
        m = _TOP.match(line)
        if m:
            cur.group = m.group("g")  # the column's real spelling (header is upper-case)
            continue
        if line.startswith("  Highest "):
            continue
        m = _RATE_ITEM.match(line) if cur.kind == "rate" else _ITEM.match(line)
        if m:
            extra = ""
            if cur.kind == "rate":
                extra = f"({m.group('n')} of {m.group('t')})"
            elif m.group("u"):
                extra = f"{m.group('u')} {m.group('un')}"
            cur.items.append((m.group("k"), m.group("v"), extra))
        elif not line.startswith("  "):
            cur = None
    return out



def parse_numeric(text: str) -> dict[str, dict[str, str]]:
    """'  amount: mean=1.00, std=..., min=..., max=..., total=...' lines."""
    out = {}
    for m in re.finditer(r"^  (?P<c>[^:\n]+): (?P<rest>mean=.+)$", text or "", re.M):
        out[m.group("c")] = dict(kv.split("=", 1) for kv in m.group("rest").split(", "))
    return out


def _num(text: str, column: Optional[str] = None) -> str:
    """'1200.00' -> '1,200' ('1,200.00' for a money-like column); same value,
    easier to read."""
    from agents.tools import fmt_value

    try:
        return fmt_value(float(text.replace(",", "")), column)
    except ValueError:
        return text


def field_value(text: str, label: str) -> Optional[str]:
    m = re.search(rf"^{re.escape(label)}:\s*(.+)$", text or "", re.M)
    return m.group(1).strip() if m else None


# --------------------------------------------------------------------------- #
# Data Scout (data_quality_report text)
# --------------------------------------------------------------------------- #
@dataclass
class Profile:
    score: str = ""
    rows: str = ""
    cols: str = ""
    flags: list = field(default_factory=list)
    missing_pct: dict = field(default_factory=dict)   # column -> "21.85"
    sheet: Optional[str] = None


def parse_profile(report: str) -> Profile:
    p = Profile()
    m = re.search(r"DATA QUALITY SCORE:\s*(.+)", report)
    if m:
        p.score = re.sub(r"\s+—\s+", " ", m.group(1).strip())
        p.score = re.sub(r"^([\d.]+/100)\s+(.+)$", r"\1 (\2)", p.score)
    m = re.search(r"Rows:\s*([\d,]+)\s*\|\s*Columns:\s*(\d+)", report)
    if m:
        p.rows, p.cols = m.group(1), m.group(2)
    p.flags = [f.strip() for f in re.findall(r"^\s*-\s+(.+)$", report.split("FLAGS", 1)[-1], re.M)]
    for m in re.finditer(r"^  (?P<c>.+?) :: \S+ \| missing (?P<p>[\d.]+)%", report, re.M):
        p.missing_pct[m.group("c")] = m.group("p")
    m = re.search(r"^Sheet(?: used)?: (.+)$", report, re.M)
    if m:
        p.sheet = m.group(1).strip()
    return p


def _flag(p: Profile, pattern: str) -> Optional[re.Match]:
    for f in p.flags:
        m = re.search(pattern, f)
        if m:
            return m
    return None


def scout_short(report: str) -> str:
    p = parse_profile(report)
    line = f"Rows: {p.rows} | Columns: {p.cols} | Quality score: {p.score}"
    return line + (f" | Sheet used: {p.sheet}" if p.sheet else "")


def scout_bullets(p: Profile, with_score: bool = True) -> list[str]:
    """Profile bullets with EVERY quality flag (C1). The quality answer leaves
    out the score and size lines, which its headline already states."""
    out = [f"- Data quality score: {p.score}", f"- Rows: {p.rows} | Columns: {p.cols}"] \
        if with_score else []
    if p.sheet:
        out.append(f"- Sheet used: {p.sheet}")
    out += [f"- Flag: {f}" for f in p.flags if "no major" not in f]
    return out


def scout_answer(question: str, report: str) -> str:
    """Answer line for a quality question, from the profile text only."""
    p = parse_profile(report)
    q = set(words(question))
    ans = None
    if q & {"duplicate", "duplicates", "duplicated"}:
        m = _flag(p, r"(\d+) duplicate row")
        ans = (f"There are {m.group(1)} duplicate rows." if m
               else "No duplicate rows were found.")
    elif q & {"missing", "null", "nulls", "empty", "blank", "nan"}:
        worst = _flag(p, r"worst column '([^']+)' \(([\d.]+)% missing")
        asks_which = bool(q & {"which", "worst"}) or bool(
            q & {"most", "highest"} and q & {"column", "columns"})
        if asks_which:
            ans = (f"'{worst.group(1)}' has the most missing values ({worst.group(2)}% of rows)."
                   if worst else "No column has missing values.")
        else:
            split = _flag(p, r"(\d+) missing or unreadable cells \((\d+) empty or NA, (\d+) unreadable")
            plain = _flag(p, r"(\d+) missing cells;")
            if split:
                ans = (f"{split.group(2)} cells are missing (empty or NA); {split.group(3)} more "
                       f"values are unreadable, {split.group(1)} in total.")
            elif plain:
                ans = f"{plain.group(1)} cells are missing."
            else:
                ans = "There are no missing values (0 missing cells)."
    if ans is None:
        size = f" for {p.rows} rows and {p.cols} columns" if p.rows and p.cols else ""
        ans = f"The data quality score is {p.score}{size}."
    return "\n".join([f"Answer: {ans}", *scout_bullets(p, with_score=False)])


# --------------------------------------------------------------------------- #
# Analyst
# --------------------------------------------------------------------------- #
@dataclass
class Plan:
    """What the offline Analyst needs beyond analyze_csv."""
    group: Optional[str] = None
    measure: Optional[str] = None   # "" means row count


def _group_from_question(question: str, roles: dict) -> Optional[str]:
    groups = roles.get("groups") or []
    cols = roles.get("columns") or []
    named = mentioned_columns(question, cols)
    flags = set(roles.get("flags") or [])
    for c in named:
        if c in groups:
            return c
    for c in named:
        if c not in (roles.get("measures") or []) and c not in (roles.get("ids") or []) \
                and c not in flags:
            return c
    q = set(words(question))
    for role in ("region", "product"):
        if q & set(ROLE_SYNONYMS[role]):
            for c in cols:
                if words(c) and words(c)[-1] in ROLE_SYNONYMS[role]:
                    return c
    return None


def _measure_from_question(question: str, roles: dict) -> Optional[str]:
    measures = roles.get("measures") or []
    named = [c for c in mentioned_columns(question, roles.get("columns") or []) if c in measures]
    if named:
        return named[0]
    q = set(words(question))
    if q & UNITS:
        for c in measures:
            if words(c) and words(c)[-1] in UNITS:
                return c
    return roles.get("value_column")


def _flag_from_question(question: str, roles: dict) -> Optional[str]:
    flags = roles.get("flags") or []
    named = [c for c in mentioned_columns(question, roles.get("columns") or []) if c in flags]
    if named:
        return named[0]
    qw = words(question)
    for c in flags:  # "churned" -> Churn
        stem = words(c)[-1] if words(c) else ""
        if stem and any(w.startswith(stem) for w in qw):
            return c
    return flags[-1] if flags and set(qw) & RATE else None


def stats_plan(question: str, roles: dict, analysis: str) -> Optional[Plan]:
    """A group_breakdown call the answer needs and analyze_csv didn't print, if any."""
    q = set(words(question))
    group = _group_from_question(question, roles)
    if q & RATE:
        flag = _flag_from_question(question, roles)
        if flag and group:
            if not any(b.kind == "rate" and b.group == group and b.measure == flag
                       for b in parse_breakdowns(analysis)):
                return Plan(group, flag)
        return None
    if group and (q & (HIGH | LOW) or "by" in q or "per" in q):
        measure = _measure_from_question(question, roles) or ""
        if not any(b.group == group and (b.measure or "") == measure
                   for b in parse_breakdowns(analysis)):
            return Plan(group, measure)
    return None


def _breakdown_answer(b: Breakdown, low: bool) -> str:
    if not b.items:
        return f"No values were printed for {b.what} by {b.group}."
    item = b.items[-1] if low else b.items[0]
    if b.kind == "rate":
        word = "lowest" if low else "highest"
        return f"{item[0]} has the {word} {b.measure} = {b.label} rate ({item[1]}%)."
    if low:
        return f"{item[0]} has the lowest {b.what} ({item[1]})."
    return f"{item[0]} has the highest {b.what} ({item[1]})."


def _bullets_for(b: Breakdown, n: int = TOP_N) -> list[str]:
    out = []
    for k, v, extra in b.items[:n]:
        if b.kind == "rate":
            out.append(f"- {k}: {v}% {b.label} {extra}".rstrip())
        else:
            out.append(f"- {k}: {v} {b.what}" + (f", {extra}" if extra else ""))
    return out


def stats_answer(question: str, roles: dict, texts: list[str]) -> str:
    """Answer line + up to 3 bullets, from analyze_csv / group_breakdown text."""
    joined = "\n".join(texts)
    q = set(words(question))
    breakdowns = parse_breakdowns(joined)
    numeric = parse_numeric(joined)
    low = bool(q & LOW) and not (q & HIGH - {"max", "maximum"})
    group = _group_from_question(question, roles)
    measure = _measure_from_question(question, roles)

    # 1. a rate by group
    if q & RATE:
        flag = _flag_from_question(question, roles)
        for b in breakdowns:
            if b.kind == "rate" and (flag is None or b.measure == flag) and \
                    (group is None or b.group == group):
                return "\n".join([f"Answer: {_breakdown_answer(b, low)}", *_bullets_for(b)])
    # 2. a named item (e.g. "Laptop", "North")
    for b in breakdowns:
        if b.kind == "rate":
            continue
        for k, v, extra in b.items:
            if re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", question, re.I):
                if q & UNITS and extra:
                    return f"Answer: {k}: {extra} in total."
                return f"Answer: {k} has a {b.what} of {v}."
    # 3. the top/bottom group
    if group and (q & (HIGH | LOW)):
        for b in breakdowns:
            if b.group == group and b.kind != "rate" and (b.measure or "") in ((measure or ""), ""):
                return "\n".join([f"Answer: {_breakdown_answer(b, low)}", *_bullets_for(b)])
    # 4. one statistic of a measure
    if measure and measure in numeric:
        s = numeric[measure]
        for keys, stat, label in ((("max", "maximum", "highest", "largest"), "max", "maximum"),
                                  (("min", "minimum", "lowest", "smallest"), "min", "minimum"),
                                  (("mean", "average", "avg"), "mean", "average"),
                                  (("total", "sum", "overall"), "total", "total")):
            if q & set(keys):
                return f"Answer: The {label} {measure} is {_num(s[stat], measure)}."
        if "median" in q:
            return (f"Answer: The median isn't computed by the tools; the average {measure} "
                    f"is {_num(s['mean'], measure)}.")
    # 5. size
    rows, cols = field_value(joined, "Rows"), field_value(joined, "Columns")
    if "rows" in q or "row" in q or "columns" in q or "column" in q:
        if ("rows" in q or "row" in q) and ("columns" in q or "column" in q):
            return f"Answer: The file has {rows} rows and {cols} columns."
        if "columns" in q or "column" in q:
            return f"Answer: The file has {cols} columns."
        return f"Answer: The file has {rows} rows."
    # 6. a group breakdown without a superlative ("revenue by region")
    if group:
        for b in breakdowns:
            if b.group == group:
                return "\n".join([f"Answer: {_breakdown_answer(b, low)}", *_bullets_for(b)])
    # fallback
    lines = ["Answer: I couldn't match this question to a single figure in the data; "
             "the main figures are below."]
    if breakdowns:
        lines += _bullets_for(breakdowns[0])
    elif rows:
        lines.append(f"- Rows: {rows} | Columns: {cols}")
    return "\n".join(lines[:1 + MAX_BULLETS])


_PLOTTED = re.compile(r"Plotted values \((?P<what>.+?) by (?P<x>.+?), largest first\): (?P<vals>.+)$",
                      re.M)


def chart_answer(note: str, args: dict) -> str:
    """Answer line from the chart tool's plotted values (M10)."""
    kind = args.get("chart_type", "bar")
    y, x = args.get("y_column"), args.get("x_column")
    m = _PLOTTED.search(note or "")
    if not m:
        return f"Answer: The {kind} chart shows {y} by {x}."
    first = m.group("vals").split("; ")[0]
    name, _, value = first.rpartition(": ")
    if kind == "line":
        return (f"Answer: The line chart shows {m.group('what')} by {m.group('x')}; "
                f"the first point is {name} ({value}).")
    return f"Answer: {name} has the highest {m.group('what')} ({value})."


def analyst_summary_bullets(analysis: str) -> str:
    """Up to 5 figure bullets for the Report Writer (not an answer)."""
    out = []
    vc = field_value(analysis, "Value column used")
    if vc and not vc.startswith("none"):
        out.append(f"- Value column: {vc}")
    for b in parse_breakdowns(analysis):
        if b.items:
            k, v, _ = b.items[0]
            out.append(f"- Top {b.group} by {b.what}: {k} ({v}{'%' if b.kind == 'rate' else ''})")
    return "Figures for the summary:\n" + "\n".join(out[:5]) if out else \
        "Figures for the summary: no breakdowns were printed by analyze_csv."


# --------------------------------------------------------------------------- #
# Report Writer (from the handoffs in its instruction)
# --------------------------------------------------------------------------- #
def writer_summary(handoffs: str) -> str:
    kv = {}
    for line in handoffs.splitlines():
        if line.startswith("- ") and ": " in line:
            k, v = line[2:].split(": ", 1)
            kv.setdefault(k, v)
    score = kv.get("quality score")
    flags = [line[len("- quality flag: "):] for line in handoffs.splitlines()
             if line.startswith("- quality flag: ") and "no major" not in line]
    tops = re.findall(r"^- (total .+?|average .+?|row count|.+? = .+? rate) by (.+?) \(top: (.+?)\):"
                      r"\n  - \3: (.+)$",
                      handoffs, re.M)
    # C5: a Yes/No rate (e.g. churn by contract) is the main finding and headline
    tops = sorted(tops, key=lambda t: not t[0].endswith(" rate"))
    findings = []
    for what, group, top, value in tops[:2]:
        if what.endswith(" rate"):
            pct = "" if value.endswith("%") else "%"
            findings.append(f"- {top} has the highest {what} by {group} ({value}{pct}).")
        else:
            findings.append(f"- {top} leads {what} by {group} ({value}).")
    if kv.get("rows"):
        findings.append(f"- Rows: {kv['rows']}; quality score {score}.")
    shown_flags = flags[:MAX_RISKS]
    risks = [f"- {f}" for f in shown_flags] or ["- No major data-quality issues were flagged."]
    # C4: every recommendation answers one listed risk (or, with none, a finding)
    recs = [r for r in (_recommendation(f) for f in shown_flags) if r]
    if not recs and tops:
        what, group, top, _value = tops[0]
        recs.append(f"- Check what drives {top}'s lead in {what} by {group} "
                    f"(finding: {top} leads).")
    if tops:
        what, group, top, value = tops[0]
        if what.endswith(" rate"):
            pct = "" if value.endswith("%") else "%"
            lead = f"{top} has the highest {what} by {group} ({value}{pct})"
        else:
            lead = f"{top} leads {what} by {group}"
        answer = f"Answer: {lead}; data quality is {score}." if score else f"Answer: {lead}."
    else:
        answer = f"Answer: Data quality is {score}." if score else \
            "Answer: The earlier steps produced no figures to summarise."
    parts = [answer, "", "**Key findings**", *findings[:MAX_BULLETS], "",
             "**Risks**", *risks]
    if recs:
        parts += ["", "**Recommendations**", *recs[:MAX_BULLETS]]
    return "\n".join(parts)


_COL_RE = re.compile(r"'([^']+)'")


def _recommendation(flag: str) -> Optional[str]:
    """One recommendation for one quality flag, naming the risk it answers."""
    col = _COL_RE.search(flag)
    where = f" in '{col.group(1)}'" if col else ""
    if "duplicate row" in flag:
        return "- Remove the duplicate rows before reporting totals (risk: duplicate rows)."
    if "missing" in flag:
        return (f"- Fill or exclude the missing and unreadable values{where} "
                "(risk: missing values).")
    if "case or spaces" in flag:
        variant_col = flag.split(": ", 1)[-1].split(" (", 1)[0]
        return (f"- Standardise the spellings in {variant_col} before comparing totals "
                "(risk: spelling variants).")
    if "delimiter" in flag:
        return "- Split the values that contain the delimiter (risk: merged records)."
    if "currency" in flag:
        return f"- Convert the currency text{where} to numbers (risk: currency text)."
    if "more than one format" in flag:
        return f"- Use one date format{where} (risk: mixed date formats)."
    if "constant" in flag:
        return "- Check or drop the constant columns (risk: constant columns)."
    return None


