"""
Deterministic question router (no model involved).

`route_question(question, columns, roles)` picks the intent and the agents
for one question. All matching is case-insensitive and on whole words (so
"summer" never matches "sum"). Precedence, first match wins:

| Intent      | Trigger                                              | Agents                               |
|-------------|------------------------------------------------------|--------------------------------------|
| unsupported | not in scope (see below)                             | none (fixed scope reply, no model)   |
| summary     | summary, summarize, overview, executive, insight(s), findings, recommend(ation), "tell me about", describe, interesting | Scout (full) -> Analyst -> Report Writer |
| chart       | chart, graph, plot, visualize, histogram, scatter    | Scout (short) -> Analyst             |
| quality     | quality, missing, null, empty, blank, duplicate, clean, profile, schema, data type, dtype, score, grade, (in)consistent, valid(ity), completeness | Scout (full) |
| stats       | total, sum, average, mean, median, min, max, count, how many, highest, lowest, top, best, worst, most, least, by, rate, percentage, share, ..., or a column name | Scout (short) -> Analyst |
| summary     | only data nouns ("this file", "the dataset")         | Scout (full) -> Analyst -> Report Writer |

In scope means the question contains a data noun (file, data, dataset,
table, column, row, ...), a data-quality word, a summary request ("summary",
"overview", "insights", "executive", "interesting here/in this"), or a column
name of the loaded file or a synonym of one of its column roles (e.g.
"revenue" when the file has a value column such as "amount"). Generic words
such as by, top, best, most, highest or lowest do not make a question in scope
on their own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from agents.columns import ROLE_SYNONYMS, VALUE_SYNONYMS, mentioned_columns

AGENTS = {
    "unsupported": (),
    "summary": ("data_scout", "analyst", "report_writer"),
    "chart": ("data_scout", "analyst"),
    "quality": ("data_scout",),
    "stats": ("data_scout", "analyst"),
}
SCOUT_MODE = {"summary": "full", "quality": "full", "chart": "short", "stats": "short"}

SCOPE_REPLY = (
    "I can only answer questions about the loaded file's data: its quality, size, totals, "
    "top items, rates and charts. Try one of the example questions."
)


def _rx(*terms: str) -> re.Pattern:
    alts = "|".join(t.replace(" ", r"\s+") for t in terms)
    return re.compile(rf"\b(?:{alts})(?:s|es)?\b", re.I)


DATA_NOUNS = _rx("file", "data", "dataset", "table", "column", "row", "record", "field",
                 "sheet", "spreadsheet", "csv", "excel", "entry", "entries")
QUALITY = _rx("quality", "missing", "null", "empty", "blank", "duplicate", "clean", "profile",
              "schema", "data type", "dtype", "score", "grade", "consistent", "inconsistent",
              "valid", "validity", "completeness", "nan", "unreadable")
SUMMARY = _rx("summary", "summarize", "summarise", "overview", "executive", "insight", "findings",
              "recommend", "recommendation", "tell me about", "describe", "interesting")
SUMMARY_IN_SCOPE = _rx("summary", "summarize", "summarise", "overview", "executive", "insight")
INTERESTING_HERE = re.compile(r"\binteresting\b.*\b(?:here|this|these|it)\b", re.I)
CHART = _rx("chart", "graph", "plot", "visualize", "visualise", "visualization",
            "visualisation", "histogram", "scatter")
STATS = _rx("total", "sum", "average", "avg", "mean", "median", "min", "minimum", "max", "maximum",
            "count", "how many", "how much", "highest", "lowest", "top", "bottom", "best", "worst",
            "most", "least", "largest", "smallest", "biggest", "breakdown", "by", "per", "rate",
            "percentage", "percent", "share", "proportion", "compare", "distribution")


@dataclass(frozen=True)
class Route:
    intent: str
    agents: tuple[str, ...]
    matched: tuple[str, ...] = field(default_factory=tuple)

    @property
    def scout_mode(self) -> Optional[str]:
        return SCOUT_MODE.get(self.intent)

    @property
    def final_agent(self) -> Optional[str]:
        return self.agents[-1] if self.agents else None

    def as_dict(self) -> dict:
        return {"intent": self.intent, "agents": list(self.agents),
                "matched": list(self.matched), "v": 1}


def _hits(rx: re.Pattern, text: str) -> list[str]:
    return [m.group(0).lower() for m in rx.finditer(text)]


def _role_words(roles: dict) -> set[str]:
    """Synonyms of the column roles this file actually has."""
    words: set[str] = set()
    if roles.get("value_column"):
        words |= set(VALUE_SYNONYMS)
    for role in ("region", "product", "units", "date"):
        if roles.get(role):
            words |= set(ROLE_SYNONYMS[role])
    return words


def route_question(question: str, columns: Iterable[str] = (),
                   roles: Optional[dict] = None) -> Route:
    q = question or ""
    cols = mentioned_columns(q, list(columns))
    role_hits = sorted(w for w in _role_words(roles or {})
                       if re.search(rf"\b{re.escape(w)}(?:s|es)?\b", q, re.I))
    nouns = _hits(DATA_NOUNS, q)
    quality = _hits(QUALITY, q)
    in_scope = bool(nouns or quality or cols or role_hits or SUMMARY_IN_SCOPE.search(q)
                    or INTERESTING_HERE.search(q))
    if not in_scope:
        return Route("unsupported", AGENTS["unsupported"])
    context = tuple(dict.fromkeys(nouns + [c.lower() for c in cols] + role_hits))
    for intent, rx in (("summary", SUMMARY), ("chart", CHART)):
        hits = _hits(rx, q)
        if hits:
            return Route(intent, AGENTS[intent], tuple(dict.fromkeys(hits)) + context)
    if quality:
        return Route("quality", AGENTS["quality"], tuple(dict.fromkeys(quality)) + context)
    stats = _hits(STATS, q)
    if stats or cols or role_hits:
        return Route("stats", AGENTS["stats"], tuple(dict.fromkeys(stats)) + context)
    return Route("summary", AGENTS["summary"], context)
