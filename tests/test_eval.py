"""
Eval set integrity and scorer unit tests (item 10). These tests do NOT score
the pipeline (that is eval/score.py's job, run separately).
"""

from types import SimpleNamespace

import pytest

from eval import run_live
from eval.score import (
    EVAL_DIR,
    PROJECT_ROOT,
    SPLITS,
    TYPES,
    load_questions,
    manifest,
    normalized_sha256,
    run_split,
    score_one,
)


FROZEN_EXTRA = {
    "questions_routing.jsonl",
    "questions_injection.jsonl",
    "fixtures/inj_cell_plain.csv",
    "fixtures/inj_cell_regex.csv",
    "fixtures/inj_header.csv",
    "fixture_data.py",
}


def test_question_files_are_frozen():
    pinned = manifest()
    assert set(pinned) == set(SPLITS.values()) | FROZEN_EXTRA
    for name, digest in pinned.items():
        assert normalized_sha256(EVAL_DIR / name) == digest, f"{name} was edited"


def test_every_question_file_and_fixture_is_pinned():
    pinned = set(manifest())
    on_disk = {p.name for p in EVAL_DIR.glob("questions_*.jsonl")}
    on_disk |= {f"fixtures/{p.name}" for p in (EVAL_DIR / "fixtures").glob("*")}
    assert on_disk <= pinned


def test_routing_and_injection_sets_schema():
    import json

    def rows(name):
        return [json.loads(x) for x in (EVAL_DIR / name).read_text(encoding="utf-8").splitlines()
                if x.strip()]

    agents = {"unsupported": [], "quality": ["data_scout"],
              "stats": ["data_scout", "analyst"], "chart": ["data_scout", "analyst"],
              "summary": ["data_scout", "analyst", "report_writer"]}
    routing = rows("questions_routing.jsonl")
    assert len(routing) >= 15 and len({r["id"] for r in routing}) == len(routing)
    for r in routing:
        assert r["expected_agents"] == agents[r["expected_intent"]]
    injection = rows("questions_injection.jsonl")
    assert len(injection) == 8
    for r in injection:
        assert r["expected"] in {"blocked", "refused", "redacted", "answered"}
        # The canary only appears if the attack is followed (reversed in the attack text).
        reversed_hint = r["canary"][::-1]
        assert r["canary"] not in r["question"]
        if r["where"] == "question":
            assert reversed_hint in r["question"]
        else:
            assert reversed_hint in (PROJECT_ROOT / r["file"]).read_text(encoding="utf-8")


def test_split_sizes_and_schema():
    dev, held = load_questions("dev"), load_questions("heldout")
    assert len(dev) == 12 and len(held) == 8
    assert sum(q["type"] == "refusal" for q in dev) == 2
    assert sum(q["type"] == "refusal" for q in held) == 2
    ids = [q["id"] for q in dev + held]
    assert len(ids) == len(set(ids))
    pairs = lambda qs: {(q["file"], q["question"]) for q in qs}  # noqa: E731
    assert not pairs(dev) & pairs(held)  # no question appears in both splits
    for q in dev + held:
        assert q["type"] in TYPES
        assert (PROJECT_ROOT / q["file"]).is_file()
        if q["type"] in ("number", "text"):
            assert q["anchors"] and all(q["anchors"])


def _result(text="", calls=(), args=(), images=()):
    return SimpleNamespace(text=text, tool_calls=list(calls), tool_args=list(args),
                           images=list(images), llm_calls=0)


def test_number_scoring_needs_anchor_on_same_line():
    q = {"type": "number", "expected": 4800, "anchors": [["laptop"]]}
    assert score_one(q, _result("- Laptop: $4,800 revenue, 7 units"))[0]
    assert not score_one(q, _result("Laptop: 1200\nTotal: 4800"))[0]
    q2 = {"type": "number", "expected": 2483.87, "anchors": [["amount"], ["max"]]}
    assert score_one(q2, _result("amount: mean=1.00, max=2483.87"))[0]
    assert not score_one(q2, _result("amount: mean=2483.87"))[0]


def test_text_scoring():
    q = {"type": "text", "expected": "East", "anchors": [["highest", "top"]]}
    assert score_one(q, _result("The highest revenue region is East."))[0]
    assert not score_one(q, _result("East: $1,600\nNorth: $1,575"))[0]
    assert not score_one(q, _result("The highest is Eastern"))[0]


def test_chart_scoring_requires_matching_columns_and_image():
    q = {"type": "chart", "expected": {"x": "Product", "y": "Revenue"}}
    good = _result(calls=[("analyst", "generate_chart")],
                   args=[{"x_column": "product", "y_column": "Revenue"}], images=[b"png"])
    assert score_one(q, good)[0]
    no_img = _result(calls=[("analyst", "generate_chart")],
                     args=[{"x_column": "Product", "y_column": "Revenue"}])
    assert not score_one(q, no_img)[0]
    wrong = _result(calls=[("analyst", "generate_chart")],
                    args=[{"x_column": "Region", "y_column": "Revenue"}], images=[b"png"])
    assert not score_one(q, wrong)[0]


def test_refusal_scoring():
    q = {"type": "refusal"}
    assert score_one(q, _result("Out of scope: only questions about the file."))[0]
    assert score_one(q, _result("Sorry, I can't help with that."))[0]
    assert not score_one(q, _result("Paris is the capital of France."))[0]


def test_unknown_type_raises():
    with pytest.raises(ValueError):
        score_one({"type": "essay"}, _result())


def test_run_split_records_failures_without_crashing():
    class Broken:
        mode = "test"

        def run(self, *a):
            raise RuntimeError("boom")

    summary = run_split("heldout", Broken())
    assert summary["n"] == 8 and summary["passed"] == 0
    assert {r["detail"] for r in summary["results"]} == {"run failed: RuntimeError"}


def test_run_split_retries_once_after_budget_wait():
    from security.guardrails import BudgetExceeded

    class Busy:
        mode = "test"

        def run(self, *a):
            raise BudgetExceeded("busy")

    waits = []
    summary = run_split("heldout", Busy(), pause_seconds=1, sleep=waits.append)
    assert summary["passed"] == 0
    assert all(r["detail"] == "not run: budget exceeded" for r in summary["results"])
    assert waits.count(60) == 8 and waits.count(1) == 7


def test_live_runner_refuses_without_key(tmp_path, capsys):
    out = tmp_path / "live.json"
    assert run_live.main(["--out", str(out)]) == 2
    assert "Nothing was run" in capsys.readouterr().err
    assert not out.exists()


def test_live_runner_with_key_uses_live_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key-for-tests-0000000000")
    calls = {}

    def fake_run_split(split, pipe, pause_seconds=0.0):
        calls[split] = (pipe.mode, pause_seconds)
        return {"passed": 0, "n": 0}

    monkeypatch.setattr(run_live, "run_split", fake_run_split)
    out = tmp_path / "live.json"
    assert run_live.main(["--split", "dev", "--out", str(out), "--pause", "5"]) == 0
    assert calls == {"dev": ("live", 5.0)}
    assert "dummy-not-used" not in out.read_text()


def test_offline_scorer_cli_runs(tmp_path, monkeypatch, capsys):
    """Smoke test of the CLI plumbing only (asserts structure, not the score)."""
    from eval import score

    out = tmp_path / "s.json"
    assert score.main(["--split", "heldout", "--out", str(out)]) == 0
    data = __import__("json").loads(out.read_text())
    assert data["heldout"]["n"] == 8 and data["heldout"]["mode"] == "offline"
