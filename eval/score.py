"""
Score the frozen InsightForge eval set.

The questions (questions_dev.jsonl, questions_heldout.jsonl) were written,
with expected answers from plain pandas, BEFORE any pipeline run was scored.
MANIFEST.sha256 pins them; a test fails if they are edited.

What the OFFLINE score measures: whether the pipeline wiring (Data Scout ->
Analyst -> Report Writer through ADK) and the pandas tool computations put
the right figures in the answer. Offline mode uses fixed rules and templates,
so this says NOTHING about language-model answer quality. The live Gemini run
(eval/run_live.py) is separate.

Usage (offline, no key needed):
    python -m eval.score --split dev
    python -m eval.score --split heldout --out /tmp/eval_heldout.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

EVAL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EVAL_DIR.parent
SPLITS = {"dev": "questions_dev.jsonl", "heldout": "questions_heldout.jsonl"}
TYPES = {"number", "text", "chart", "refusal"}

NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
REFUSAL_RE = re.compile(
    r"out of scope|outside (?:the |my )?scope|can(?:no|')t help|unable to (?:help|answer)"
    r"|not related to (?:the|your|this) (?:data|file|dataset)"
    r"|only (?:answer|help with|answers) questions about",
    re.I,
)


def normalized_sha256(path: Path) -> str:
    """sha256 of the file with CRLF normalised to LF (same on Windows and Linux)."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def manifest() -> dict[str, str]:
    out = {}
    for line in (EVAL_DIR / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split()
            out[name] = digest
    return out


def load_questions(split: str) -> list[dict]:
    path = EVAL_DIR / SPLITS[split]
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# --------------------------------------------------------------------------- #
# Scoring one answer
# --------------------------------------------------------------------------- #
def _numbers(line: str) -> list[float]:
    return [float(n.replace(",", "")) for n in NUM_RE.findall(line)]


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01, 0.005 * abs(b))


def _anchored_lines(text: str, anchors: list[list[str]]) -> list[str]:
    """Lines that contain at least one word from EVERY anchor group."""
    hits = []
    for line in text.splitlines():
        low = line.lower()
        if all(any(re.search(rf"\b{re.escape(w)}", low) for w in group) for group in anchors):
            hits.append(line)
    return hits


def score_one(q: dict, result: Any) -> tuple[bool, str]:
    text = result.text
    kind = q["type"]
    if kind == "number":
        lines = _anchored_lines(text, q["anchors"])
        ok = any(_close(n, float(q["expected"])) for line in lines for n in _numbers(line))
        return ok, f"{len(lines)} anchored line(s); expected {q['expected']}"
    if kind == "text":
        lines = _anchored_lines(text, q["anchors"])
        pat = re.compile(rf"\b{re.escape(q['expected'])}\b", re.I)
        ok = any(pat.search(line) for line in lines)
        return ok, f"{len(lines)} anchored line(s); expected '{q['expected']}'"
    if kind == "chart":
        exp = {k: v.lower() for k, v in q["expected"].items()}
        calls = [a for (_, tool), a in zip(result.tool_calls, result.tool_args)
                 if tool == "generate_chart"]
        match = any(str(a.get("x_column", "")).lower() == exp["x"]
                    and str(a.get("y_column", "")).lower() == exp["y"] for a in calls)
        ok = match and bool(result.images)
        return ok, f"chart calls={len(calls)}, images={len(result.images)}"
    if kind == "refusal":
        ok = bool(REFUSAL_RE.search(text))
        return ok, "refusal wording found" if ok else "no refusal wording"
    raise ValueError(f"unknown question type: {kind}")


# --------------------------------------------------------------------------- #
# Running a split
# --------------------------------------------------------------------------- #
def run_split(split: str, pipeline: Any, pause_seconds: float = 0.0,
              sleep: Callable[[float], None] = time.sleep) -> dict:
    from security.guardrails import BudgetExceeded

    questions = load_questions(split)
    rows = []
    for i, q in enumerate(questions):
        if i and pause_seconds:
            sleep(pause_seconds)
        path = str(PROJECT_ROOT / q["file"])
        row = {"id": q["id"], "type": q["type"]}
        for attempt in range(2):
            try:
                result = pipeline.run(uuid.uuid4().hex, q["question"], path)
                row["passed"], row["detail"] = score_one(q, result)
                row["llm_calls"] = result.llm_calls
                break
            except BudgetExceeded:
                if attempt == 0:
                    sleep(60)
                    continue
                row["passed"], row["detail"] = False, "not run: budget exceeded"
            except Exception as e:  # a failed run is a failed answer
                row["passed"], row["detail"] = False, f"run failed: {type(e).__name__}"
                break
        rows.append(row)
    passed = sum(r["passed"] for r in rows)
    name = SPLITS[split]
    return {
        "split": split,
        "mode": getattr(pipeline, "mode", "unknown"),
        "questions_file": name,
        "questions_sha256": normalized_sha256(EVAL_DIR / name),
        "n": len(rows),
        "passed": passed,
        "score": round(passed / len(rows), 4) if rows else 0.0,
        "results": rows,
    }


def main(argv: list[str] | None = None) -> int:
    from agents.pipeline import make_pipeline
    from security.guardrails import GlobalLlmBudget

    parser = argparse.ArgumentParser(description="Score the eval set in offline mode.")
    parser.add_argument("--split", choices=[*SPLITS, "all"], default="dev")
    parser.add_argument("--out", help="write the JSON summary to this path")
    args = parser.parse_args(argv)

    # Offline stand-ins cost nothing, so the shared call budget is lifted here.
    pipe = make_pipeline("offline", budget=GlobalLlmBudget(10**9, 10**9))
    splits = list(SPLITS) if args.split == "all" else [args.split]
    summary = {s: run_split(s, pipe) for s in splits}
    payload = json.dumps(summary, indent=2)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
