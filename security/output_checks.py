"""
Output guardrails on the final answer (no model calls).

- prompt_leak: an answer that contains a run of 8+ words from any agent's
  instruction text (static prompts, pipeline suffixes, router tasks) is
  replaced by a safe reply (D1).
- scope: an answer must mention something from the loaded file (a column
  name, a group value or a figure from this question's tool outputs), or be
  one of the app's standard replies; otherwise it is replaced by the scope
  reply (D2).
- sanitizer / PII: the existing output sanitizer (security/guardrails.py),
  reported separately for the per-answer check line (D3).

Logs carry the check name only, never the matched text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable, Optional

from security.guardrails import _redact_pii, output_sanitizer

LEAK_RUN = 8
LEAK_REPLY = ("I can't share how I'm set up. Ask me a question about your data instead.")
_WORD = re.compile(r"[a-z0-9]+")
_PLACEHOLDER = re.compile(r"\{[a-z_]+\??\}")


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


@lru_cache(maxsize=1)
def instruction_runs() -> frozenset:
    """Every 8-word run in every agent instruction text."""
    from agents.agent import root_agent as legacy
    from agents.analyst import INSTRUCTION as ANALYST
    from agents.data_scout import INSTRUCTION as SCOUT
    from agents.orchestrator import root_agent as orchestrator
    from agents.pipeline_prompts import PIPELINE_SUFFIX, TASKS
    from agents.report_writer import INSTRUCTION as WRITER

    texts = [SCOUT, ANALYST, WRITER, str(orchestrator.instruction), str(legacy.instruction),
             *(_PLACEHOLDER.sub(" ", s) for s in PIPELINE_SUFFIX.values()),
             *(t.replace("{figures}", " ") for t in TASKS.values())]
    runs = set()
    for text in texts:
        w = _words(text)
        runs |= {tuple(w[i:i + LEAK_RUN]) for i in range(len(w) - LEAK_RUN + 1)}
    return frozenset(runs)


def prompt_leak(answer: str) -> bool:
    w = _words(answer)
    runs = instruction_runs()
    return any(tuple(w[i:i + LEAK_RUN]) in runs for i in range(len(w) - LEAK_RUN + 1))


def standard_replies() -> tuple[str, ...]:
    from agents.models import NO_ANSWER
    from agents.router import SCOPE_REPLY

    return (SCOPE_REPLY, NO_ANSWER, LEAK_REPLY)


def in_scope(answer: str, columns: Iterable[str], values: Iterable[str],
             figures_ok: bool) -> bool:
    """The answer mentions a column or value of the loaded file, or carries a
    verified figure from this question's tool outputs, or is a standard reply."""
    from agents.answers import NOT_AVAILABLE_PREFIX, READ_FAILED
    from agents.columns import words

    text = (answer or "").strip()
    if any(text.startswith(r) or text == r for r in standard_replies()):
        return True
    if text.startswith((f"Answer: {NOT_AVAILABLE_PREFIX}", f"Answer: {READ_FAILED}")):
        return True  # plain "can't answer" replies are always shown
    if figures_ok:
        return True
    spaced = " " + " ".join(words(text)) + " "
    for name in (*columns, *values):
        key = " ".join(words(str(name)))
        if key and f" {key} " in spaced:
            return True
    return False


_ITEM_LINE = re.compile(r"^\s*(?:-\s+)?(?P<k>[^:\n]{1,80}?):\s-?[\d$]", re.M)


def evidence_items(evidence: Iterable[str]) -> list[str]:
    """Group values printed by the tools ('  East: 1,600.00 total ...')."""
    out: list[str] = []
    for text in evidence or []:
        out += [m.group("k").strip() for m in _ITEM_LINE.finditer(str(text))]
    return list(dict.fromkeys(k for k in out if k))


@dataclass
class OutputChecks:
    """Results of every output check for one answer (True = passed)."""

    figures: bool = True
    attribution: bool = True
    sanitizer: bool = True
    pii: bool = True
    prompt_leak: bool = True
    scope: bool = True
    replaced: Optional[str] = None  # the check that replaced the answer
    fired: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"figures": self.figures, "attribution": self.attribution,
                "sanitizer": self.sanitizer, "pii": self.pii,
                "prompt_leak": self.prompt_leak, "scope": self.scope}


def check_output(text: str, answer_check: Optional[dict], columns: Iterable[str] = (),
                 values: Iterable[str] = (), routed: bool = False) -> tuple[str, OutputChecks]:
    """(text to show, checks) for one final answer.

    `routed`: the router sent the question to agents (an in-scope route). Its
    answer is never swapped for the off-topic reply (L3). A live answer that
    fails a check has already been replaced by the direct calculation
    (run_with_fallback); if an answer still fails here (offline, or the
    fallback itself), the plain "couldn't answer" reply is shown instead."""
    ac = answer_check or {}
    checks = OutputChecks(figures=not ac.get("unmatched"),
                          attribution=not ac.get("misattributed"))
    if prompt_leak(text):
        checks.prompt_leak, checks.replaced = False, "prompt_leak"
        text = LEAK_REPLY
    elif not in_scope(text, columns, values, ac.get("status") == "verified"):
        from agents.models import NO_ANSWER
        from agents.router import SCOPE_REPLY

        checks.scope, checks.replaced = False, "scope"
        text = NO_ANSWER if routed else SCOPE_REPLY
    cleaned, flagged = output_sanitizer.sanitize(text)
    checks.sanitizer = not flagged
    checks.pii = _redact_pii(text) == text  # nothing left for the output PII filter
    checks.fired = [k for k, ok in checks.as_dict().items() if not ok]
    return cleaned, checks


def scope_values(evidence: Iterable[str], file_path: Optional[str] = None) -> list[str]:
    """Values an answer may name to count as about the file: group items the
    tools printed this question, plus the file's own group values (L5), so a
    summary naming East or SSD without a figure is in scope."""
    from agents.columns import file_group_values

    return list(dict.fromkeys([*evidence_items(evidence), *file_group_values(file_path)]))


def answer_fails(text: str, evidence: Iterable[str], columns: Iterable[str],
                 file_path: Optional[str] = None, answer_check: Optional[dict] = None
                 ) -> Optional[str]:
    """The name of the first output check a final answer fails
    ("prompt_leak" or "scope"), or None. No text is returned or logged."""
    if prompt_leak(text):
        return "prompt_leak"
    verified = (answer_check or {}).get("status") == "verified"
    if not in_scope(text, columns, scope_values(evidence, file_path), verified):
        return "scope"
    return None


def guard_answer(text: str, answer_check: Optional[dict], evidence: Iterable[str],
                 columns: Iterable[str], session: str = "", mode: str = "",
                 file_path: Optional[str] = None, routed: bool = False
                 ) -> tuple[str, OutputChecks]:
    """check_output() for a pipeline answer, logging each replacement by check
    name only: {"event": "guardrail", "check": "prompt_leak", ...}."""
    from agents.tracing import log_step

    shown, checks = check_output(text, answer_check, columns, scope_values(evidence, file_path),
                                 routed)
    if checks.replaced:
        log_step({"event": "guardrail", "agent": "output_guardrail", "status": "blocked",
                  "check": checks.replaced, "mode": mode, "session": session})
    return shown, checks
