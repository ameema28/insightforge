"""
Run the frozen eval set against LIVE Gemini (for Amy to run with her key).

    GOOGLE_API_KEY=... python -m eval.run_live --split heldout --out ~/insightforge_eval_live.json

- Refuses to start without GOOGLE_API_KEY / GEMINI_API_KEY (or with
  INSIGHTFORGE_OFFLINE=1).
- Uses the normal shared limits (GLOBAL_LLM_CALLS_PER_MIN / _PER_DAY) and
  pauses between questions (--pause, default 60 s) to stay inside the Gemini
  free tier. Expect ~1 minute per question.
- Writes the JSON summary to --out (keep it outside the repo). The key is
  never printed or written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from eval.score import SPLITS, run_split

NO_KEY_MESSAGE = (
    "Live eval needs GOOGLE_API_KEY or GEMINI_API_KEY in the environment "
    "(and INSIGHTFORGE_OFFLINE unset). Nothing was run."
)


def main(argv: list[str] | None = None) -> int:
    from agents.pipeline import make_pipeline
    from agents.settings import get_gemini_model, get_mode

    parser = argparse.ArgumentParser(description="Score the eval set with live Gemini.")
    parser.add_argument("--split", choices=[*SPLITS, "all"], default="all")
    parser.add_argument("--out", required=True, help="JSON output path (outside the repo)")
    parser.add_argument("--pause", type=float, default=60.0, help="seconds between questions")
    args = parser.parse_args(argv)

    if get_mode() != "live":
        print(NO_KEY_MESSAGE, file=sys.stderr)
        return 2

    pipe = make_pipeline("live")
    splits = list(SPLITS) if args.split == "all" else [args.split]
    summary = {"model": get_gemini_model()}
    for s in splits:
        summary[s] = run_split(s, pipe, pause_seconds=args.pause)
    Path(args.out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    for s in splits:
        print(f"{s}: {summary[s]['passed']}/{summary[s]['n']} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
