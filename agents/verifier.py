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

Attribution (A2)
- For every group item the tools reported (breakdown and chart values), the
  first figure written after the item in the same clause must be one of
  THAT item's printed values ("North: 72,407.91" fails when 72,407.91 is
  East's). Items match case-sensitively on whole words.

Known limits
- False "unverified" (a correct answer flagged): derived values the tools
  never printed (shares, differences, the model's own averages), rescaled
  units ("1.6k"), EU formats ("1.600,50"), rounding to tens ("about 1,600"),
  counts of listed items ("3 regions") not in the question; a sentence that
  names an item and then another item's figure in the same clause.
- False "verified" (a wrong answer passes): attribution is only checked for
  group items, not for columns ("21.9% missing in amount" passes when the
  21.9% is another column's); a figure written BEFORE its item is not tied
  to it; small integers are almost always somewhere in the evidence;
  spelled-out numbers are not checked; dates are ignored; the e*100
  percentage rule can coincide.
So the badge means "every figure appears in the tool output, and figures
next to a group item are that item's", not "the answer is correct".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

BADGE_OK = "All figures found in tool output"
BADGE_FAIL = "Some figures could not be verified"
BADGE_HELP = ("Every number in the answer was found in this question's tool outputs, and a "
              "number written next to a group item (e.g. a region) is that item's value.")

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
    # "<item>: <figure>" pairs where the figure belongs to another item
    misattributed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"status": self.status, "checked": len(self.figures),
                "unmatched": list(self.unmatched), "misattributed": list(self.misattributed)}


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


# --------------------------------------------------------------------------- #
# Attribution: a figure written next to a group item must be THAT item's value
# --------------------------------------------------------------------------- #
_EVIDENCE_ITEM_RE = re.compile(r"^\s*(?:-\s+)?(?P<k>[^:\n]{1,80}?):\s(?P<rest>.+)$", re.M)
_CLAUSE_END = re.compile(r"[;\n]")


def _records(evidence: Iterable[Any]) -> list[dict]:
    return [e for e in evidence if isinstance(e, dict)]


def item_values(evidence: Iterable[Any]) -> dict[str, list[float]]:
    """{group item: every value printed for it} from the structured results
    (breakdowns and chart values) and the matching '  <item>: ...' lines of
    the tool outputs (so '9 Units' or '(3 of 24)' on East's line belong to East)."""
    evidence = list(evidence)
    items: dict[str, list[float]] = {}
    for rec in _records(evidence):
        for b in rec.get("breakdowns") or []:
            for k, v in (b.get("values") or {}).items():
                items.setdefault(str(k), []).append(float(v))
        for k, v in ((rec.get("chart") or {}).get("values") or {}).items():
            items.setdefault(str(k), []).append(float(v))
    # an item named like a number ("1", "2024") can't be told apart from a figure
    items = {k: v for k, v in items.items() if k.strip() and not NUM_RE.fullmatch(k.strip())}
    for text in (e for e in evidence if isinstance(e, str)):
        for m in _EVIDENCE_ITEM_RE.finditer(text):
            key = m.group("k").strip()
            if key in items:
                items[key] += [f.value for f in figures(m.group("rest"))]
    return items


def misattributed(answer: str, evidence: Iterable[Any], question: str = "") -> list[str]:
    """'<item> ... <number>' pairs where the number is not that item's value.

    The number checked is the first figure after an item mention, in the
    same clause (up to the next item, ';' or line end). Item names match
    case-sensitively on whole words. Figures from the question are skipped.
    """
    items = item_values(evidence)
    if not items:
        return []
    text = (answer or "").replace("**", "")
    text = DATE_RE.sub(" ", text)
    asked = {f.value for f in figures(question)}
    names = sorted(items, key=len, reverse=True)
    rx = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w-])")
    bad: list[str] = []
    for line in text.splitlines():
        spots = []
        for m in rx.finditer(line):
            if not any(s <= m.start() < e for _, s, e in spots):
                spots.append((m.group(0), m.start(), m.end()))
        for i, (name, _, end) in enumerate(spots):
            stop = spots[i + 1][1] if i + 1 < len(spots) else len(line)
            clause = _CLAUSE_END.split(line[end:stop], 1)[0]
            found = [f for f in figures(clause) if f.value not in asked]
            if found and not _matches(found[0], items[name]):
                bad.append(f"{name}: {found[0].text}")
    return list(dict.fromkeys(bad))


def verify(answer: str, evidence: Iterable[Any], question: str = "") -> Check:
    evidence = list(evidence)
    found = figures(answer)
    asked = {f.value for f in figures(question)}
    to_check = [f for f in found if f.value not in asked]
    if not to_check:
        return Check("no_figures")
    values = evidence_values(evidence)
    unmatched = [f.text for f in to_check if not _matches(f, values)]
    wrong_item = misattributed(answer, evidence, question)
    return Check("unverified" if unmatched or wrong_item else "verified",
                 [f.text for f in to_check], list(dict.fromkeys(unmatched)), wrong_item)
