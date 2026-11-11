"""
Deterministic figure check for the final answer (no model involved).

Every number in the answer must match a number in this question's tool
outputs (or the structured tool results in session state).

Rules
- Numbers: optional sign and "$", digits with optional thousands commas,
  optional decimals, optional "%". A number glued to a letter, "-", "_" or
  "." on its left (Q3, ORD-1030, file_2024) is not a figure.
- Normalised: "$" and commas removed; "%" remembered.
- Match: an answer value shown with d decimals matches evidence value e when
  |e - a| <= 0.5 * 10^-d (so "2,483.9" matches 2483.87, "1,600" matches
  1600.0, "2,500" does not match 2483.87). "a%" also matches e*100 when e <= 1.
- Ignored: list markers at the start of a line ("1." / "2)"), numbers that
  appear in the user's question ("top 3"), and date tokens (2026-01-15,
  01/15/2026; years are only ignored inside such dates).

Known limits
- False "unverified" (a correct answer flagged): derived values the tools
  never printed (shares, differences, the model's own averages), rescaled
  units ("1.6k"), EU formats ("1.600,50"), rounding to tens ("about 1,600"),
  counts of listed items ("3 regions") not in the question.
- False "verified" (a wrong answer passes): ATTRIBUTION is not checked
  ("North: 1,600" passes when 1,600 belongs to East); small integers are
  almost always somewhere in the evidence; spelled-out numbers are not
  checked; dates are ignored; the e*100 percentage rule can coincide.
So the badge means "every figure appears in the tool output", not "the
answer is correct".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

BADGE_OK = "All figures found in tool output"
BADGE_FAIL = "Some figures could not be verified"
BADGE_HELP = ("Every number in the answer was found in this question's tool outputs. "
              "It does not check which item each number belongs to.")

NUM_RE = re.compile(r"(?<![\w.\-])[-−]?\$?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?(?!\w)")
DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\b"
                     r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
LIST_MARKER_RE = re.compile(r"^(\s*)\d+[.)](?=\s)", re.M)


@dataclass(frozen=True)
class Figure:
    text: str
    value: float
    decimals: int
    percent: bool


@dataclass
class Check:
    status: str  # "verified" | "unverified" | "no_figures"
    figures: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"status": self.status, "checked": len(self.figures),
                "unmatched": list(self.unmatched)}


def _parse(token: str) -> Figure:
    t = token.replace("−", "-")
    percent = t.endswith("%")
    core = t.rstrip("%").replace("$", "").replace(",", "")
    decimals = len(core.split(".", 1)[1]) if "." in core else 0
    return Figure(token, float(core), decimals, percent)


def figures(text: str) -> list[Figure]:
    """Figures in a text, after removing bold markers, dates and list markers."""
    t = (text or "").replace("**", "")
    t = DATE_RE.sub(" ", t)
    t = LIST_MARKER_RE.sub(r"\1", t)
    return [_parse(m.group(0)) for m in NUM_RE.finditer(t)]


def _walk(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _walk(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk(v)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, (int, float)):
        yield repr(float(value))
    else:
        yield str(value)


def evidence_values(evidence: Iterable[Any]) -> list[float]:
    vals: list[float] = []
    for item in evidence:
        for text in _walk(item):
            vals += [f.value for f in figures(text)]
    return vals


def _matches(f: Figure, values: list[float]) -> bool:
    tol = 0.5 * 10 ** (-f.decimals) + 1e-9
    for e in values:
        if abs(e - f.value) <= tol:
            return True
        if f.percent and abs(e) <= 1 and abs(e * 100 - f.value) <= tol:
            return True
    return False


def verify(answer: str, evidence: Iterable[Any], question: str = "") -> Check:
    found = figures(answer)
    asked = {f.value for f in figures(question)}
    to_check = [f for f in found if f.value not in asked]
    if not to_check:
        return Check("no_figures")
    values = evidence_values(evidence)
    unmatched = [f.text for f in to_check if not _matches(f, values)]
    return Check("unverified" if unmatched else "verified",
                 [f.text for f in to_check], list(dict.fromkeys(unmatched)))
