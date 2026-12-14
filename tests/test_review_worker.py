from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from lib.eval_review_inputs import Challenger, freeze_review_inputs
from lib.experiment_shadow import ModelDescriptor
from lib.review_worker import (
    REVIEW_RESPONSE_SCHEMA,
    Disposition,
    ReviewWorkerConfig,
    build_review_adapter,
    build_review_prompt,
)
from lib.reviewer_trial import ReviewerTrial
from tests.test_eval_review_inputs import EVENTS, LATER, _candidate
from tests.test_experiment_shadow import _spec

SPEC = _spec(sample_rate=0.20, max_budget_usd=0.50)
CASE = _candidate("15", opted_in=True)
NEXT = _candidate("16", opted_in=True)
MODELS = {"claude": ModelDescriptor("claude-opus-5-5"), "codex": ModelDescriptor("gpt-5")}
PRIMARY = {"claude": "codex", "codex": "claude"}
DISPOSITION = {"verdict": "block", "summary": "Missing tax rounding", "findings": ["round to cents"]}
SECRETS = {
    "GH_TOKEN": "ghp_test_secret", "GITHUB_TOKEN": "ghp_test_secret",
    "ORCH_DB": "/tmp/fake-orch.db", "LINEAR_API_KEY": "lin_api_test_secret",
    "FACTORY_WEBHOOK_SECRET": "whsec_test", "ANTHROPIC_API_KEY": "sk-ant-test-secret",
    "OPENAI_API_KEY": "sk-openai-test-secret",
}
BYPASS_FLAGS = {
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--full-auto",
    "--add-dir", "bypassPermissions",
}


def _stream_lines(
    harness: str, model_id: str, *, disposition: dict | None = None,
    use_structured_output: bool = True, cost_usd: float | None = 0.4213,
    model_usage_key: str | None = None, codex_event_model: str | None = None,
) -> list[str]:
    payload = DISPOSITION if disposition is None else disposition
    if harness == "claude":
        result: dict = {
            "type": "result", "subtype": "success", "is_error": False,
            "duration_ms": 120, "num_turns": 1, "session_id": "s-1",
            "usage": {
                "input_tokens": 60, "cache_creation_input_tokens": 400,
                "cache_read_input_tokens": 5000, "output_tokens": 300,
            },
        }
        if cost_usd is not None:
            result["total_cost_usd"] = cost_usd
        if use_structured_output:
            result["structured_output"] = payload
            result["result"] = ""
        else:
            result["result"] = json.dumps(payload)
        if model_usage_key is not None:
            result["modelUsage"] = {model_usage_key: {"inputTokens": 60, "outputTokens": 300}}
        events = [
            {"type": "system", "subtype": "init", "session_id": "s-1", "model": model_id, "tools": []},
            result,
        ]
        return [json.dumps(event) for event in events]

    events = [
        {"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": json.dumps(payload)}},
        {"type": "turn.completed", "usage": {"input_tokens": 24763, "cached_input_tokens": 24448, "output_tokens": 122}},
    ]
    if codex_event_model is not None:
        events[1]["model"] = codex_event_model
    return [json.dumps(event) for event in events]


def _make_double(tmp_path: Path, harness: str, lines: list[str], name: str | None = None) -> tuple[Path, Path]:
    script = tmp_path / (name or harness)
    capture = tmp_path / f"{script.name}.capture.json"
    body = (
        f"#!{sys.executable}\n"
        "import json, os, stat, sys\n"
        f"capture, lines = {str(capture)!r}, {lines!r}\n"
        "cwd = os.getcwd()\n"
        "schema = None\n"
        "if '--output-schema' in sys.argv:\n"
        "    with open(sys.argv[sys.argv.index('--output-schema') + 1], encoding='utf-8') as fh:\n"
        "        schema = json.load(fh)\n"
        "with open(capture, 'w', encoding='utf-8') as fh:\n"
        "    json.dump({\n"
        "        'argv': sys.argv, 'stdin': sys.stdin.read(), 'cwd': cwd,\n"
        "        'cwd_mode': stat.S_IMODE(os.stat(cwd).st_mode),\n"
        "        'cwd_entries': sorted(os.listdir(cwd)),\n"
        "        'env_keys': sorted(os.environ.keys()), 'schema': schema,\n"
        "    }, fh)\n"
        "for line in lines:\n"
        "    print(line, flush=True)\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script, capture


def _config(harness: str, script: Path, *, reviewed: bool = True, isolated: bool = True) -> ReviewWorkerConfig:
    return ReviewWorkerConfig(
        harness=harness, model=MODELS[harness], max_cost_usd=0.50,
        command=(str(script),), reviewed=reviewed, isolated=isolated,
    )


def _frozen_case(harness: str):
    case, = freeze_review_inputs(SPEC, [CASE], challengers={harness: Challenger(MODELS[harness].model_id)}).cases
    return case, next(c for c in case.challengers if c.harness == harness)


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_double_receives_only_the_frozen_payload(monkeypatch, tmp_path: Path, harness: str):
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    model = MODELS[harness]
    script, capture = _make_double(tmp_path, harness, _stream_lines(harness, model.model_id))
    built = build_review_adapter(_config(harness, script))
    _, challenger = _frozen_case(harness)

    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        replace(CASE, events=EVENTS + LATER), primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert outcome.status == "recorded"

    seen = json.loads(capture.read_text(encoding="utf-8"))
    argv = seen["argv"]
    assert seen["stdin"] == build_review_prompt(challenger.payload)
    assert "REQUEST_CHANGES" not in seen["stdin"]
    assert all(challenger.payload not in arg for arg in argv)
    if harness == "claude":
        assert argv[argv.index("--model") + 1] == model.model_id
        assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    else:
        assert argv[argv.index("-m") + 1] == model.model_id
        assert seen["schema"] == REVIEW_RESPONSE_SCHEMA
    assert seen["cwd_mode"] == 0o700 and seen["cwd_entries"] == []
    assert not Path(seen["cwd"]).exists()
    assert SECRETS.keys().isdisjoint(seen["env_keys"])


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_worker_cannot_write_trackers_mutate_checkout_or_dispatch(monkeypatch, tmp_path: Path, harness: str):
    from lib.dispatch.verdict.t3 import T3Mixin
    from lib.github_actions import GitHubReviewActions
    from lib.queue import SQLiteJobQueue

    checkout_dir = tmp_path / "checkout"
    checkout_dir.mkdir()
    checkout_file = checkout_dir / "primary.txt"
    checkout_file.write_text("unchanged", encoding="utf-8")
    monkeypatch.chdir(checkout_dir)

    spies = []
    for owner, name in (
        (SQLiteJobQueue, "enqueue"), (GitHubReviewActions, "post_issue_comment"),
        (T3Mixin, "_finish_revise"), (GitHubReviewActions, "merge"),
    ):
        spy = Mock()
        monkeypatch.setattr(owner, name, spy)
        spies.append(spy)

    script, capture = _make_double(tmp_path, harness, _stream_lines(harness, MODELS[harness].model_id))
    built = build_review_adapter(_config(harness, script))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert outcome.status == "recorded"

    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    if harness == "claude":
        assert argv[argv.index("--tools") + 1] == ""
    else:
        assert argv[argv.index("-s") + 1] == "read-only"
    assert BYPASS_FLAGS.isdisjoint(argv)
    assert checkout_file.read_text(encoding="utf-8") == "unchanged"
    for spy in spies:
        spy.assert_not_called()


@pytest.mark.parametrize(("harness", "use_structured_output"), [("claude", True), ("claude", False), ("codex", True)])
def test_record_binds_model_case_disposition_elapsed_usage_and_cost_coverage(
    tmp_path: Path, harness: str, use_structured_output: bool,
):
    model = MODELS[harness]
    script, _ = _make_double(tmp_path, harness, _stream_lines(harness, model.model_id, use_structured_output=use_structured_output))
    built = build_review_adapter(_config(harness, script))
    trial = ReviewerTrial(SPEC, built.adapter)
    case, _ = _frozen_case(harness)

    outcome = trial.submit(CASE, primary_harness=PRIMARY[harness], spare_capacity=True).result(timeout=5)
    assert outcome.status == "recorded"
    record = outcome.record
    assert record["elapsed_ms"] >= 0
    expected_usage = (
        {"tokens_in": 5460, "tokens_cached": 5000, "tokens_out": 300}
        if harness == "claude"
        else {"tokens_in": 24763, "tokens_cached": 24448, "tokens_out": 122}
    )
    expected_cost = 0.4213 if harness == "claude" else None
    assert record == {
        "case_id": case.case_id, "input_sha256": case.input_sha256, "as_of": case.as_of,
        "harness": harness, "model_id": model.model_id, "verdict": "block",
        "elapsed_ms": record["elapsed_ms"], "cost_usd": expected_cost,
        "usage": expected_usage, "usage_coverage": "complete",
    }

    obs, = built.observations()
    assert obs.harness == harness and obs.model_id == model.model_id
    assert obs.disposition == Disposition("block", "Missing tax rounding", ("round to cents",))
    assert obs.elapsed_ms >= 0 and obs.usage_coverage == "complete"
    assert obs.cost_usd == expected_cost
    assert obs.cost_coverage == ("reported" if harness == "claude" else "missing")
    if harness == "codex":
        second = trial.submit(NEXT, primary_harness=PRIMARY[harness], spare_capacity=True).result(timeout=5)
        assert (second.status, second.reason) == ("skipped", "budget_exhausted:max_budget_usd")


@pytest.mark.parametrize(("harness", "kwargs"), [
    ("claude", {"model_id": "claude-sonnet-4"}),
    ("claude", {"model_id": "claude-opus-5-5", "model_usage_key": "claude-haiku-4"}),
    ("codex", {"model_id": "gpt-5", "codex_event_model": "gpt-4.1"}),
])
def test_stream_model_mismatch_is_not_recorded(tmp_path: Path, harness: str, kwargs: dict):
    script, _ = _make_double(tmp_path, harness, _stream_lines(harness, **kwargs))
    built = build_review_adapter(_config(harness, script))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert (outcome.status, outcome.reason) == ("error", "candidate_error")
    assert outcome.record is None and built.observations() == ()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_default_config_stays_disabled(tmp_path: Path, harness: str):
    script, capture = _make_double(tmp_path, harness, _stream_lines(harness, MODELS[harness].model_id))
    built = build_review_adapter(
        ReviewWorkerConfig(harness=harness, model=MODELS[harness], max_cost_usd=0.50, command=(str(script),))
    )
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert (outcome.status, outcome.reason) == ("skipped", "isolation_required")
    assert not capture.exists()


def test_missing_claude_cost_and_strict_jsonl_rejection(tmp_path: Path):
    model = MODELS["claude"]
    no_cost, _ = _make_double(tmp_path, "claude", _stream_lines("claude", model.model_id, cost_usd=None), name="claude-no-cost")
    built = build_review_adapter(_config("claude", no_cost))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert outcome.status == "recorded" and outcome.record["cost_usd"] is None
    assert built.observations()[0].cost_coverage == "missing"

    bad_script, _ = _make_double(tmp_path, "claude", ["not-json"], name="claude-bad-json")
    bad_built = build_review_adapter(_config("claude", bad_script))
    bad_outcome = ReviewerTrial(SPEC, bad_built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert (bad_outcome.status, bad_outcome.reason) == ("error", "candidate_error")
    assert bad_outcome.record is None and bad_built.observations() == ()
