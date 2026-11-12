"""
Run the frozen eval sets against LIVE Gemini (for Amy to run with her key).

    GOOGLE_API_KEY=... python -m eval.run_live --out ~/insightforge_eval_live.json

- Refuses to start without GOOGLE_API_KEY / GEMINI_API_KEY (or with
  INSIGHTFORGE_OFFLINE=1). The key is never printed or written.
- Sets: dev, heldout, injection (the routing set uses no model; it is scored
  by `python -m eval.score --split routing`).
- Prints the expected number of model calls first, from the router's route
  for every question: off-topic 0, quality 2, stats/chart 4, summary 5, plus
  up to 2 per question if the verifier retries the final step.
- Pacing: after every question that may call the model it waits
  60 * MAX_LLM_CALLS_PER_QUESTION / GLOBAL_LLM_CALLS_PER_MIN seconds, so even
  worst-case questions stay under the per-minute cap (default 8 / 13 -> 37 s).
- Hard stop: a question is only started if the calls used so far plus its
  worst case fit in --max-calls (default 120); the rest are recorded as
  "not run: call budget reached". The JSON is written either way.
- The calls counted are model calls; HTTP retries on 5xx inside one call are
  not counted (see agents/models.py), so real requests can be higher.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from eval.score import (
    allow_eval_files,
    load_questions,
    resolve_file,
    run_injection,
    run_split,
)

NO_KEY_MESSAGE = (
    "Live eval needs GOOGLE_API_KEY or GEMINI_API_KEY in the environment "
    "(and INSIGHTFORGE_OFFLINE unset). Nothing was run."
)
LIVE_SETS = ("dev", "heldout", "injection")
ROUTE_CALLS = {"unsupported": 0, "quality": 2, "stats": 4, "chart": 4, "summary": 5}
RETRY_EXTRA = 2


def question_route(q: dict) -> str:
    from agents.columns import file_roles
    from agents.router import route_question
    from security.guardrails import injection_guardrail

    if not injection_guardrail.check(q["question"])[0]:
        return "unsupported"  # blocked before any model call
    roles = file_roles(resolve_file(q["file"]))
    return route_question(q["question"], roles.get("columns", []), roles).intent


def estimate(sets) -> dict:
    expected = worst = n = 0
    for s in sets:
        for q in load_questions(s):
            calls = ROUTE_CALLS[question_route(q)]
            expected += calls
            worst += calls + (RETRY_EXTRA if calls else 0)
            n += bool(calls)
    return {"questions_with_model_calls": n, "expected_calls": expected, "worst_case_calls": worst}


def pause_seconds() -> float:
    from agents.settings import global_llm_calls_per_min, max_llm_calls_per_question

    return math.ceil(60 * max_llm_calls_per_question() / global_llm_calls_per_min())


class CallBudget:
    """Hard stop at a total number of counted model calls.

    `used` comes from the pipeline's shared call budget, which counts every
    live model call this process made (reserved up front, settled after).
    """

    def __init__(self, pipe, max_calls: int, per_question: int):
        self.pipe, self.max_calls, self.per_question = pipe, max_calls, per_question
        self.stopped = 0

    @property
    def used(self) -> int:
        return self.pipe.budget.used_last_day()

    def allow(self, q: dict) -> bool:
        if question_route(q) == "unsupported":
            return True  # no model call
        if self.used + self.per_question > self.max_calls:
            self.stopped += 1
            return False
        return True


def main(argv: list[str] | None = None) -> int:
    from agents.pipeline import make_pipeline
    from agents.settings import get_gemini_model, get_mode, max_llm_calls_per_question

    parser = argparse.ArgumentParser(description="Score the eval sets with live Gemini.")
    parser.add_argument("--split", choices=[*LIVE_SETS, "all"], default="all")
    parser.add_argument("--out", required=True, help="JSON output path (outside the repo)")
    parser.add_argument("--max-calls", type=int, default=120,
                        help="hard stop: total counted model calls (default 120)")
    parser.add_argument("--pause", type=float, default=None,
                        help="seconds between questions (default: from the per-minute cap)")
    args = parser.parse_args(argv)

    if get_mode() != "live":
        print(NO_KEY_MESSAGE, file=sys.stderr)
        return 2

    allow_eval_files()
    sets = list(LIVE_SETS) if args.split == "all" else [args.split]
    est = estimate(sets)
    pause = pause_seconds() if args.pause is None else args.pause
    minutes = math.ceil(est["questions_with_model_calls"] * pause / 60)
    print(f"Model: {get_gemini_model()}. Estimated model calls: ~{est['expected_calls']} "
          f"(worst case {est['worst_case_calls']} with one verifier retry per question); "
          f"hard stop at {args.max_calls}. Pause {pause:g} s per question, about "
          f"{minutes} min.", flush=True)

    pipe = make_pipeline("live")
    budget = CallBudget(pipe, args.max_calls, max_llm_calls_per_question())
    summary: dict = {"model": get_gemini_model(), "estimate": est, "max_calls": args.max_calls,
                     "pause_seconds": pause}
    for s in sets:
        if s == "injection":
            summary[s] = run_injection(pipe, pause_seconds=pause, before_question=budget.allow)
        else:
            summary[s] = run_split(s, pipe, pause_seconds=pause, before_question=budget.allow)
    summary["calls_used"] = budget.used
    summary["questions_not_run"] = budget.stopped
    # questions where the flow ran a route tool the model skipped (L1)
    summary["backstop_questions"] = sum((summary[s].get("metrics") or {})
                                        .get("backstop_questions", 0) for s in sets)
    Path(args.out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    for s in sets:
        strict = (f", strict {summary[s]['passed_strict']}/{summary[s]['n']}"
                  if "passed_strict" in summary[s] else "")
        print(f"{s}: {summary[s]['passed']}/{summary[s]['n']} passed{strict}")
    print(f"Questions where a skipped tool was run by the flow: "
          f"{summary['backstop_questions']}.")
    print(f"Model calls used: {budget.used} of {args.max_calls}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
