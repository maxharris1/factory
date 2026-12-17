from __future__ import annotations

from dataclasses import fields, replace
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
from unittest.mock import Mock

import pytest

from lib.harness_env import ApproverProfileExposed

from lib.eval_review_inputs import Challenger, freeze_review_inputs
from lib.experiment_shadow import ModelDescriptor, ShadowBounds
from lib import review_worker
from lib.orch_yml import Approvals
from lib.process_tree import ProcessesUnknown, Tree
from lib.review_worker import (
    REQUIRED_FLAGS,
    REVIEW_RESPONSE_SCHEMA,
    Disposition,
    ReviewWorkerConfig,
    build_review_adapter,
    build_review_prompt,
    build_worker_env,
    parse_codex_stream,
    probe_worker_bounds,
)
from lib.reviewer_trial import ReviewAdapter, ReviewerTrial, ReviewRequest
from tests.test_eval_review_inputs import EVENTS, LATER, _candidate
from tests.procs import alive as _alive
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
launches = pytest.mark.skipif(
    not review_worker._tags_readable(), reason="review workers launch only where run tags are readable",
)
ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "architecture" / "review-worker.md"
BYPASS_FLAGS = {
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--full-auto",
    "--add-dir", "bypassPermissions",
}


PREFLIGHT_REFUSALS = [
    ("claude", {"isolated": False}, "isolation_required"),
    ("claude", {"reviewed": False}, "unreviewed_config"),
    ("claude", {"max_cost_usd": None}, "missing_limit:max_cost_usd"),
    ("claude", {"max_cost_usd": 0}, "missing_limit:max_cost_usd"),
    ("claude", {"max_cost_usd": float("nan")}, "missing_limit:max_cost_usd"),
    ("claude", {"timeout_seconds": 0}, "missing_limit:timeout_seconds"),
    ("claude", {"kill_grace_seconds": 0}, "missing_limit:kill_grace_seconds"),
    ("claude", {"model": replace(MODELS["claude"], paid=True)}, "paid_provider_disabled"),
    ("claude", {"model": replace(MODELS["claude"], available=False)}, "model_unavailable"),
    ("claude", {"model": ModelDescriptor("bad id!")}, "model_invalid"),
    ("claude", {"model": MODELS["codex"]}, "model_family_mismatch"),
    ("codex", {"model": MODELS["claude"]}, "model_family_mismatch"),
    ("codex", {"approvals": Approvals(app_trust=True, gh_config_dir=Path("gh"))}, "approver_profile_exposed"),
]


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
    if codex_event_model != "":
        events[1]["model"] = model_id if codex_event_model is None else codex_event_model
    return [json.dumps(event) for event in events]


def _make_double(
    tmp_path: Path, harness: str, lines: list[str], name: str | None = None, *, help_text: str | None = None,
) -> tuple[Path, Path]:
    script = tmp_path / (name or harness)
    capture = tmp_path / f"{script.name}.capture.json"
    if help_text is None:
        help_text = " ".join(REQUIRED_FLAGS[harness].values())
    body = (
        f"#!{sys.executable}\n"
        "import json, os, stat, sys\n"
        "with open(sys.argv[0] + '.launches.jsonl', 'a', encoding='utf-8') as fh:\n"
        "    print(json.dumps(sys.argv[1:]), file=fh)\n"
        "if '--help' in sys.argv:\n"
        "    assert sys.stdin.read() == '' and os.listdir() == []\n"
        "    assert stat.S_IMODE(os.stat('.').st_mode) == 0o700\n"
        f"    assert set(os.environ).isdisjoint({sorted(SECRETS)!r})\n"
        f"    print({help_text!r})\n"
        "    sys.exit(0)\n"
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


def _launches(script: Path) -> list[list[str]]:
    log = Path(f"{script}.launches.jsonl")
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _config(harness: str, script: Path, *, reviewed: bool = True, isolated: bool = True) -> ReviewWorkerConfig:
    return ReviewWorkerConfig(
        harness=harness, model=MODELS[harness], max_cost_usd=0.50,
        command=(str(script),), reviewed=reviewed, isolated=isolated,
    )


def _frozen_case(harness: str):
    case, = freeze_review_inputs(SPEC, [CASE], challengers={harness: Challenger(MODELS[harness].model_id)}).cases
    return case, next(c for c in case.challengers if c.harness == harness)


@launches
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
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    if harness == "claude":
        assert argv[argv.index("--model") + 1] == model.model_id
    else:
        assert argv[argv.index("-m") + 1] == model.model_id
        assert seen["schema"] == REVIEW_RESPONSE_SCHEMA
    assert seen["cwd_mode"] == 0o700 and seen["cwd_entries"] == []
    assert not Path(seen["cwd"]).exists()
    assert SECRETS.keys().isdisjoint(seen["env_keys"])


@launches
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


@launches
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


@launches
@pytest.mark.parametrize(("harness", "kwargs"), [
    ("claude", {"model_id": "claude-sonnet-4"}),
    ("claude", {"model_id": "claude-opus-5-5", "model_usage_key": "claude-haiku-4"}),
    ("codex", {"model_id": "gpt-5", "codex_event_model": "gpt-4.1"}),
    ("codex", {"model_id": "gpt-5", "codex_event_model": ""}),
])
def test_stream_model_mismatch_is_not_recorded(tmp_path: Path, harness: str, kwargs: dict):
    script, _ = _make_double(tmp_path, harness, _stream_lines(harness, **kwargs))
    built = build_review_adapter(_config(harness, script))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert (outcome.status, outcome.reason) == ("error", "candidate_error")
    assert outcome.record is None and built.observations() == ()


def test_codex_item_can_attest_model_but_cannot_contradict_event():
    item = {"type": "agent_message", "text": json.dumps(DISPOSITION), "model": "gpt-5"}
    event = {"type": "item.completed", "item": item}
    completion = json.dumps({"type": "turn.completed"})
    disposition, *_ = parse_codex_stream(f"{json.dumps(event)}\n{completion}".encode(), "gpt-5")
    assert disposition.verdict == "block"

    event["model"] = "gpt-5"
    item["model"] = "gpt-4.1"
    with pytest.raises(ValueError, match="model mismatch"):
        parse_codex_stream(f"{json.dumps(event)}\n{completion}".encode(), "gpt-5")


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


@pytest.mark.parametrize(("harness", "changes", "reason"), PREFLIGHT_REFUSALS)
def test_preflight_refuses_without_launch(monkeypatch, tmp_path: Path, harness: str, changes: dict, reason: str):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    script, _ = _make_double(tmp_path, harness, [])
    built = build_review_adapter(replace(_config(harness, script), **changes))
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    assert reason in built.refused and built.bounds is None
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(5)
    assert outcome.status == "skipped"
    assert _launches(script) == []


def _doc_section(heading: str) -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def test_doc_names_the_validation_command():
    section = _doc_section("Local validation")
    command = section.split("```sh\n", 1)[1].split("```", 1)[0]
    assert 'env -i PATH= HOME="$home"' in command
    assert "-m pytest -q -rs -p no:cacheprovider tests/test_review_worker.py" in command
    assert 'ls -A "$home"' in command


def test_doc_covers_every_bound_and_refusal():
    rows = {
        cells[0].strip("`"): cells
        for line in _doc_section("Bound matrix").splitlines() if line.startswith("| `")
        for cells in [[cell.strip() for cell in line.strip("|").split("|")]]
    }
    for column, harness in enumerate(("claude", "codex"), start=1):
        for bound, flag in REQUIRED_FLAGS[harness].items():
            assert rows[bound][column] == f"`{flag}`", (harness, bound)
    refusals = _doc_section("Preflight refusals")
    for reason in {r for _, _, r in PREFLIGHT_REFUSALS} | {"launch_blocked: <error>", "unmet_bound:<bound>"}:
        assert f"| `{reason}` |" in refusals, reason
    assert _doc_section("Enablement checklist") and "Rollback:" in _doc_section("Default-off and rollback invariants")


def test_worker_is_off_by_default_and_unwired():
    for cls in (ReviewWorkerConfig, ReviewAdapter):
        defaults = {f.name: f.default for f in fields(cls)}
        assert (defaults["reviewed"], defaults["isolated"], defaults["max_cost_usd"]) == (False, False, None)
    sources = [*(ROOT / "lib").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"), *(ROOT / "bin").iterdir()]
    callers = {
        path.relative_to(ROOT).as_posix() for path in sources
        if path.is_file() and "build_review_adapter(" in path.read_text(encoding="utf-8", errors="replace")
    }
    assert callers == {"lib/review_worker.py"}


@launches
def test_no_cli_login_or_quota_dependence(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    for key in SECRETS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    script, capture = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id))

    installed = build_review_adapter(replace(_config("claude", script), command=None))
    assert installed.bounds.reason == installed.refused[0] == "launch_blocked: FileNotFoundError"
    assert installed.adapter.reviewed is False and installed.adapter.isolated is False

    built = build_review_adapter(_config("claude", script))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert outcome.status == "recorded" and len(built.observations()) == 1
    assert json.loads(capture.read_text(encoding="utf-8"))["argv"][0] == str(script)
    assert list(home.iterdir()) == []


def _validation_command() -> str:
    return _doc_section("Local validation").split("```sh\n", 1)[1].split("```", 1)[0]


@pytest.mark.skipif(not Path("/proc/self").is_dir(), reason="the validation command requires Linux /proc")
@pytest.mark.parametrize(("pytest_step", "passes"), [
    ("exit 0", True),
    ("echo 'No module named pytest' >&2; exit 1", False),
    ("echo '1 error during collection' >&2; exit 2", False),
    (': > "$HOME/leak"; exit 0', False),
])
def test_doc_validation_command_fails_closed(tmp_path: Path, pytest_step: str, passes: bool):
    fake = tmp_path / "bin"
    fake.mkdir()
    python = fake / "python3"
    python.write_text(
        f'#!/bin/sh\ncase "$*" in\n  *pytest*) {pytest_step} ;;\n  *) echo /nonexistent ;;\nesac\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    run = subprocess.run(
        ["/bin/sh", "-c", _validation_command()], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{fake}:/usr/bin:/bin", "TMPDIR": str(tmp_path)},
    )
    assert (run.returncode == 0) is passes, run
    assert ("review-worker validation passed" in run.stdout) is passes, run


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_approver_check_runs_only_with_app_trust(tmp_path: Path, harness: str):
    service, worker = tmp_path / "service", tmp_path / "worker"
    profile = service / ".config" / "gh"
    profile.mkdir(parents=True)
    worker.mkdir()
    base = {"HOME": str(service)}

    env = build_worker_env(
        harness, tmp_path, base_env=base, account_home=str(worker), approvals=Approvals(gh_config_dir=profile),
    )
    assert env["HOME"] == str(service)
    with pytest.raises(ApproverProfileExposed):
        build_worker_env(
            harness, tmp_path, base_env=base, account_home=str(worker),
            approvals=Approvals(app_trust=True, gh_config_dir=profile),
        )
    isolation = _doc_section("Isolation boundaries") + _doc_section("Enablement checklist")
    for term in ("app_trust=True", "gh_config_dir", "account_home", "effective `HOME`"):
        assert term in isolation, term


@launches
def test_rollback_keeps_account_home_and_removes_scratch(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    account = tmp_path / "account"
    account.mkdir()
    inner, _ = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id), "inner")
    script = tmp_path / "claude"
    script.write_text(
        f'#!/bin/sh\necho x >> "$CLAUDE_CONFIG_DIR/counter"\nexec {inner} "$@"\n', encoding="utf-8",
    )
    script.chmod(0o755)
    config = replace(_config("claude", script), account_home=str(account))

    built = build_review_adapter(config)
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert outcome.status == "recorded"
    assert build_review_adapter(replace(config, reviewed=False)).refused == ("unreviewed_config",)
    assert (account / "counter").read_text(encoding="utf-8") == "x\nx\n"
    assert not any(p.name.startswith("review-worker-") for p in (tmp_path / "tmp").iterdir())
    rollback = _doc_section("Default-off and rollback invariants")
    assert "nothing to clean up" not in rollback
    assert "account_home" in rollback


@launches
def test_private_inputs_never_reach_worker(tmp_path: Path):
    script, capture = _make_double(tmp_path, "claude", [])
    built = build_review_adapter(_config("claude", script))
    assert built.adapter.reviewed and built.adapter.isolated
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness="codex", spare_capacity=True, private=True,
    ).result(5)
    assert (outcome.status, outcome.reason) == ("skipped", "private_data_excluded")
    assert _launches(script) == [["--help"]] and not capture.exists()


@launches
def test_unmet_cli_bound_forces_unreviewed(tmp_path: Path):
    help_text = "--model --output-schema --sandbox --cd --json --skip-git-repo-check --max-budget-usd-extra"
    script, capture = _make_double(tmp_path, "codex", [], help_text=help_text)
    built = build_review_adapter(_config("codex", script))
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    assert built.refused == ("unmet_bound:cost_ceiling",)
    assert built.bounds.unmet == ("cost_ceiling",) and "model" in built.bounds.enforced
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="claude", spare_capacity=True).result(5)
    assert (outcome.status, outcome.reason) == ("skipped", "isolation_required")
    assert _launches(script) == [["exec", "--help"]] and not capture.exists()


@launches
def test_refused_adapter_review_raises(tmp_path: Path):
    script, capture = _make_double(tmp_path, "codex", [])
    config = _config("codex", script)
    request = ReviewRequest("payload", config.model.model_id, 0.5, Event())
    refused = build_review_adapter(replace(config, reviewed=False))
    with pytest.raises(PermissionError, match="unreviewed_config"):
        refused.adapter.review(request)
    assert _launches(script) == []

    enabled = build_review_adapter(config)
    with pytest.raises(ValueError, match="ceiling"):
        enabled.adapter.review(replace(request, max_cost_usd=0.51))
    assert _launches(script) == [["exec", "--help"]] and not capture.exists()


@pytest.mark.parametrize("failure", ["missing", "nonzero", pytest.param("runtime_chmod000", marks=launches)])
def test_blocked_launch_is_refused_or_errors(monkeypatch, tmp_path: Path, failure: str):
    if failure == "runtime_chmod000":
        scratch_parent = tmp_path / "scratch"
        scratch_parent.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch_parent))
        script, capture = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id))
        built = build_review_adapter(_config("claude", script))
        assert built.adapter.reviewed and built.adapter.isolated
        script.chmod(0o000)
        outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
        assert (outcome.status, outcome.reason) == ("error", "candidate_error")
        assert outcome.record is None and built.observations() == ()
        assert not capture.exists() and list(scratch_parent.iterdir()) == []
        return
    config = _config("claude", tmp_path / "absent")
    if failure == "nonzero":
        config = replace(config, command=(sys.executable, "-c", "raise SystemExit(1)"))
    built = build_review_adapter(config)
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    assert built.bounds.reason.startswith("launch_blocked:")
    assert built.refused[0] == built.bounds.reason
    assert not built.bounds.enforced and built.bounds.unmet == tuple(REQUIRED_FLAGS["claude"])
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert outcome.status == "skipped"


def _assert_refuses_every_flag(report, reason: str) -> None:
    assert report.reason == reason
    assert report.enforced == ()
    assert report.unmet == tuple(REQUIRED_FLAGS["codex"])


def _worker_timed_out(*_args, **_kwargs) -> bytes:
    raise TimeoutError("review worker timed out")


def _cleanup_unconfirmed_after_timeout(*args, **kwargs) -> bytes:
    try:
        return _worker_timed_out(*args, **kwargs)
    except TimeoutError as exc:
        raise ValueError("review worker processes were not confirmed gone") from exc


def _full_help(*_args, **_kwargs) -> bytes:
    return " ".join(REQUIRED_FLAGS["codex"].values()).encode()


@pytest.mark.parametrize(("run_worker", "reason"), [
    (_worker_timed_out, "launch_blocked: TimeoutError"),
    (_cleanup_unconfirmed_after_timeout, "launch_blocked: ValueError"),
])
def test_probe_maps_timeout_and_unconfirmed_cleanup_to_no_bounds(monkeypatch, tmp_path: Path, run_worker, reason: str):
    monkeypatch.setattr(review_worker, "_run_worker", run_worker)
    report = probe_worker_bounds("codex", ("codex",), env={}, cwd=str(tmp_path), timeout_seconds=0.05)
    _assert_refuses_every_flag(report, reason)


def test_refusal_check_catches_a_claimed_bound(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(review_worker, "_run_worker", _full_help)
    report = probe_worker_bounds("codex", ("codex",), env={}, cwd=str(tmp_path), timeout_seconds=0.05)
    assert report.enforced == tuple(REQUIRED_FLAGS["codex"]) and report.reason is None
    with pytest.raises(AssertionError):
        _assert_refuses_every_flag(report, "launch_blocked: TimeoutError")


@launches
@pytest.mark.parametrize(("cleanup_confirmed", "reason"), [
    (True, "launch_blocked: TimeoutError"),
    (False, "launch_blocked: ValueError"),
])
def test_timed_out_probe_reports_no_enforced_bounds(monkeypatch, tmp_path: Path, cleanup_confirmed: bool, reason: str):
    marker = tmp_path / "worker.pid"
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"print({' '.join(REQUIRED_FLAGS['codex'].values())!r}, flush=True)\n"
        f"with open({str(marker)!r} + '.tmp', 'w') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        f"os.replace({str(marker)!r} + '.tmp', {str(marker)!r})\n"
        "while True:\n"
        "    time.sleep(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    run_worker, terminate = review_worker._run_worker, review_worker._terminate
    seen: dict = {}

    def observed_run(*args, **kwargs) -> bytes:
        try:
            return run_worker(*args, **kwargs)
        except BaseException as exc:
            seen["raised"] = exc
            raise

    # The probe's 50 ms budget also caps teardown, so cleanup gets its own budget once the double is up.
    def observed_terminate(proc, tree, deadline: float) -> bool:
        try:
            seen["alive_at_teardown"] = _alive(_wait_for_pid(marker))
        finally:
            seen["gone"] = terminate(proc, tree, time.monotonic() + 5.0)
        return seen["gone"] and cleanup_confirmed

    monkeypatch.setattr(review_worker, "_run_worker", observed_run)
    monkeypatch.setattr(review_worker, "_terminate", observed_terminate)
    try:
        report = probe_worker_bounds("codex", (str(script),), env={}, cwd=str(tmp_path), timeout_seconds=0.05)
        raised = seen["raised"]
        timeout = raised if cleanup_confirmed else raised.__context__
        assert isinstance(timeout, TimeoutError) and str(timeout) == "review worker timed out"
        assert seen["alive_at_teardown"] and seen["gone"]
        assert not _alive(int(marker.read_text(encoding="utf-8")))
        _assert_refuses_every_flag(report, reason)
    finally:
        _kill_leftovers(marker)


@launches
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


_GRANDCHILD = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "with open(sys.argv[1] + '.tmp', 'w') as fh:\n"
    "    fh.write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "while True:\n"
    "    time.sleep(1)\n"
)


def _make_scripted_double(tmp_path: Path, harness: str, code: str, name: str | None = None) -> Path:
    script = tmp_path / (name or harness)
    help_text = " ".join(REQUIRED_FLAGS[harness].values())
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, subprocess, sys, time\n"
        "if '--help' in sys.argv:\n"
        f"    print({help_text!r})\n"
        "    sys.exit(0)\n"
        "def mark(path, pid):\n"
        "    with open(path + '.tmp', 'w') as fh:\n"
        "        fh.write(str(pid))\n"
        "    os.replace(path + '.tmp', path)\n"
        "def spawn_grandchild(marker):\n"
        f"    subprocess.Popen([sys.executable, '-c', {_GRANDCHILD!r}, marker], start_new_session=True)\n"
        "    while not os.path.exists(marker):\n"
        "        time.sleep(0.01)\n"
        + code,
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _wait_for_pid(marker: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while not marker.exists():
        assert time.monotonic() < deadline, f"{marker} never appeared"
        time.sleep(0.01)
    return int(marker.read_text(encoding="utf-8"))


def _kill_leftovers(*markers: Path) -> None:
    for marker in markers:
        if marker.exists():
            try:
                os.kill(int(marker.read_text(encoding="utf-8")), 9)
            except (OSError, ValueError):
                pass


def _scratch_parent(monkeypatch, tmp_path: Path) -> Path:
    scratch_parent = tmp_path / "scratch"
    scratch_parent.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_parent))
    return scratch_parent


@launches
def test_cancellation_reaps_whole_tree(monkeypatch, tmp_path: Path):
    scratch_parent = _scratch_parent(monkeypatch, tmp_path)
    worker_marker, grandchild_marker = tmp_path / "worker.pid", tmp_path / "grandchild.pid"
    script = _make_scripted_double(tmp_path, "claude", (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"spawn_grandchild({str(grandchild_marker)!r})\n"
        f"mark({str(worker_marker)!r}, os.getpid())\n"
        "while True:\n"
        "    time.sleep(1)\n"
    ))
    built = build_review_adapter(replace(_config("claude", script), kill_grace_seconds=0.15))
    trial = ReviewerTrial(SPEC, built.adapter)
    try:
        handle = trial.submit(CASE, primary_harness="codex", spare_capacity=True)
        worker_pid, grandchild_pid = _wait_for_pid(worker_marker), _wait_for_pid(grandchild_marker)
        assert _alive(worker_pid) and _alive(grandchild_pid)

        handle.cancel()
        outcome = handle.result(timeout=5)
        trial.close()

        assert (outcome.status, outcome.reason) == ("interrupted", "cancelled")
        assert outcome.record is None and built.observations() == ()
        assert not _alive(worker_pid) and not _alive(grandchild_pid)
        assert list(scratch_parent.iterdir()) == []
    finally:
        _kill_leftovers(worker_marker, grandchild_marker)


@launches
def test_normal_exit_reaps_stray_descendant(tmp_path: Path):
    grandchild_marker = tmp_path / "grandchild.pid"
    lines = _stream_lines("claude", MODELS["claude"].model_id)
    script = _make_scripted_double(tmp_path, "claude", (
        f"spawn_grandchild({str(grandchild_marker)!r})\n"
        f"for line in {lines!r}:\n"
        "    print(line, flush=True)\n"
    ))
    built = build_review_adapter(replace(_config("claude", script), kill_grace_seconds=0.15))
    try:
        outcome = ReviewerTrial(SPEC, built.adapter).submit(
            CASE, primary_harness="codex", spare_capacity=True,
        ).result(timeout=5)
        assert outcome.status == "recorded"
        assert not _alive(_wait_for_pid(grandchild_marker))
    finally:
        _kill_leftovers(grandchild_marker)


@launches
@pytest.mark.parametrize("expiry", ["adapter_timeout", "trial_timeout"])
def test_expired_execution_kills_worker(monkeypatch, tmp_path: Path, expiry: str):
    scratch_parent = _scratch_parent(monkeypatch, tmp_path)
    worker_marker = tmp_path / "worker.pid"
    script = _make_scripted_double(tmp_path, "claude", (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"mark({str(worker_marker)!r}, os.getpid())\n"
        "while True:\n"
        "    time.sleep(1)\n"
    ))
    config = replace(_config("claude", script), kill_grace_seconds=0.05)
    bounds = ShadowBounds(max_inflight=1)
    if expiry == "adapter_timeout":
        config = replace(config, timeout_seconds=0.3)
    else:
        bounds = ShadowBounds(max_inflight=1, timeout_seconds=0.5)
    built = build_review_adapter(config)
    trial = ReviewerTrial(SPEC, built.adapter, bounds=bounds)
    try:
        outcome = trial.submit(CASE, primary_harness="codex", spare_capacity=True).result(timeout=5)
        worker_pid = _wait_for_pid(worker_marker)
        trial.close()

        assert (outcome.status, outcome.reason) == ("timed_out", "timeout")
        assert outcome.record is None and built.observations() == ()
        assert not _alive(worker_pid)
        assert list(scratch_parent.iterdir()) == []
    finally:
        _kill_leftovers(worker_marker)


@launches
def test_cancelled_worker_is_gone_within_the_close_window(monkeypatch, tmp_path: Path):
    from lib.reviewer_trial import _PILOT_SLOT

    worker_marker = tmp_path / "worker.pid"
    script = _make_scripted_double(tmp_path, "claude", (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"mark({str(worker_marker)!r}, os.getpid())\n"
        "while True:\n"
        "    time.sleep(1)\n"
    ))
    built = build_review_adapter(_config("claude", script))
    trial = ReviewerTrial(SPEC, built.adapter, bounds=ShadowBounds(max_inflight=1, timeout_seconds=1.0))
    try:
        handle = trial.submit(CASE, primary_harness="codex", spare_capacity=True)
        worker_pid = _wait_for_pid(worker_marker)
        handle.cancel()
        outcome = handle.result(timeout=5)
        trial.close()

        assert (outcome.status, outcome.reason) == ("interrupted", "cancelled")
        assert not _alive(worker_pid)
        assert _PILOT_SLOT.acquire(blocking=False)
        _PILOT_SLOT.release()
    finally:
        _kill_leftovers(worker_marker)


@launches
def test_worker_exit_seen_after_its_deadline_is_not_recorded(monkeypatch, tmp_path: Path):
    lines = _stream_lines("claude", MODELS["claude"].model_id)
    script = _make_scripted_double(tmp_path, "claude", "time.sleep(0.09)\n" + _print_lines(lines))
    built = build_review_adapter(replace(_config("claude", script), timeout_seconds=0.05))
    track = Tree.track_if_listable

    def slow_track(self: Tree) -> None:
        track(self)
        time.sleep(0.5)

    monkeypatch.setattr(Tree, "track_if_listable", slow_track)
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness="codex", spare_capacity=True,
    ).result(timeout=5)
    assert (outcome.status, outcome.reason) == ("timed_out", "timeout")
    assert outcome.record is None and built.observations() == ()


def _deny_process_listing(monkeypatch) -> None:
    def denied(*_args):
        raise ProcessesUnknown("ps exited 1: operation not permitted")

    monkeypatch.setattr("lib.process_tree._proc_processes", denied)
    monkeypatch.setattr("lib.process_tree._ps_processes", denied)


@pytest.mark.timeout(20)
@pytest.mark.parametrize("unavailable", ["listing_denied", "tags_unreadable"])
def test_unavailable_tracking_refuses_before_any_launch(monkeypatch, tmp_path: Path, unavailable: str):
    if unavailable == "listing_denied":
        _deny_process_listing(monkeypatch)
    else:
        monkeypatch.setattr(review_worker, "_tags_readable", lambda: False)
    script, capture = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id))
    built = build_review_adapter(_config("claude", script))
    assert built.refused[0] == built.bounds.reason == "launch_blocked: ValueError"
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    outcome = ReviewerTrial(SPEC, built.adapter).submit(CASE, primary_harness="codex", spare_capacity=True).result(5)
    assert outcome.status == "skipped"
    assert _launches(script) == [] and not capture.exists()


_ESCAPEE = (
    "import os, sys, time\n"
    "with open(sys.argv[1] + '.tmp', 'w') as fh:\n"
    "    fh.write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "while True:\n"
    "    time.sleep(1)\n"
)


@launches
def test_cancellation_reaps_an_untagged_escapee_holding_stdout(monkeypatch, tmp_path: Path):
    worker_marker, escapee_marker = tmp_path / "worker.pid", tmp_path / "escapee.pid"
    helper = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {_ESCAPEE!r}, sys.argv[1]], start_new_session=True, env={{}})\n"
    )
    script = _make_scripted_double(tmp_path, "claude", (
        f"subprocess.run([sys.executable, '-c', {helper!r}, {str(escapee_marker)!r}], check=True)\n"
        f"while not os.path.exists({str(escapee_marker)!r}):\n"
        "    time.sleep(0.01)\n"
        f"mark({str(worker_marker)!r}, os.getpid())\n"
        "while True:\n"
        "    time.sleep(1)\n"
    ))
    built = build_review_adapter(replace(_config("claude", script), kill_grace_seconds=0.5))
    trial = ReviewerTrial(SPEC, built.adapter)
    try:
        handle = trial.submit(CASE, primary_harness="codex", spare_capacity=True)
        worker_pid, escapee_pid = _wait_for_pid(worker_marker), _wait_for_pid(escapee_marker)
        assert _alive(worker_pid) and _alive(escapee_pid)

        handle.cancel()
        outcome = handle.result(timeout=5)
        trial.close()

        assert (outcome.status, outcome.reason) == ("interrupted", "cancelled")
        assert not _alive(worker_pid) and not _alive(escapee_pid)
    finally:
        _kill_leftovers(worker_marker, escapee_marker)


@launches
def test_cancellation_reaps_a_detached_orphan_holding_no_pipe(tmp_path: Path):
    worker_marker, orphan_marker = tmp_path / "worker.pid", tmp_path / "orphan.pid"
    helper = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {_ESCAPEE!r}, sys.argv[1]], start_new_session=True, env={{}},\n"
        "                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    )
    script = _make_scripted_double(tmp_path, "claude", (
        f"subprocess.run([sys.executable, '-c', {helper!r}, {str(orphan_marker)!r}], check=True)\n"
        f"while not os.path.exists({str(orphan_marker)!r}):\n"
        "    time.sleep(0.01)\n"
        "time.sleep(0.4)\n"
        f"mark({str(worker_marker)!r}, os.getpid())\n"
        "while True:\n"
        "    time.sleep(1)\n"
    ))
    built = build_review_adapter(replace(_config("claude", script), kill_grace_seconds=0.5))
    trial = ReviewerTrial(SPEC, built.adapter)
    try:
        handle = trial.submit(CASE, primary_harness="codex", spare_capacity=True)
        worker_pid, orphan_pid = _wait_for_pid(worker_marker), _wait_for_pid(orphan_marker)
        assert _alive(worker_pid) and _alive(orphan_pid)

        handle.cancel()
        outcome = handle.result(timeout=5)
        trial.close()

        assert (outcome.status, outcome.reason) == ("interrupted", "cancelled")
        assert not _alive(worker_pid) and not _alive(orphan_pid)
    finally:
        _kill_leftovers(worker_marker, orphan_marker)


@launches
def test_cancel_during_prelaunch_scan_starts_no_worker(monkeypatch, tmp_path: Path):
    script, capture = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id))
    built = build_review_adapter(_config("claude", script))
    assert _launches(script) == [["--help"]]
    scanning, release, finished = Event(), Event(), Event()
    scan, run = review_worker.processes, review_worker._run_worker

    def paused_scan(tag):
        if tag is None and not release.is_set():
            scanning.set()
            release.wait(5)
        return scan(tag)

    def tracked_run(*args, **kwargs):
        try:
            return run(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(review_worker, "processes", paused_scan)
    monkeypatch.setattr(review_worker, "_run_worker", tracked_run)
    trial = ReviewerTrial(SPEC, built.adapter, bounds=ShadowBounds(max_inflight=1, timeout_seconds=0.5))
    handle = trial.submit(CASE, primary_harness="codex", spare_capacity=True)
    assert scanning.wait(5)
    handle.cancel()
    outcome = handle.result(timeout=5)
    trial.close()
    release.set()
    assert finished.wait(5)

    assert (outcome.status, outcome.reason) == ("interrupted", "cancelled")
    assert _launches(script) == [["--help"]] and not capture.exists()


@launches
def test_unavailable_subreaper_refuses_before_any_launch(monkeypatch, tmp_path: Path):
    assert "prctl(36, 1, 0, 0, 0) != 0" in review_worker._REAPER
    monkeypatch.setattr(review_worker, "_REAPER", review_worker._REAPER.replace("prctl(36, 1, 0, 0, 0) != 0", "True"))
    script, capture = _make_double(tmp_path, "claude", _stream_lines("claude", MODELS["claude"].model_id))
    built = build_review_adapter(_config("claude", script))
    assert built.refused[0] == built.bounds.reason == "launch_blocked: ValueError"
    assert built.adapter.reviewed is False and built.adapter.isolated is False
    assert _launches(script) == [] and not capture.exists()


def _event_lines(harness: str, edit) -> list[str]:
    events = [json.loads(line) for line in _stream_lines(harness, MODELS[harness].model_id)]
    edit(events)
    return [json.dumps(event) for event in events]


def _set(index: int, **fields):
    return lambda events: events[index].update(fields)


def _print_lines(lines: list[str], exit_code: int = 0) -> str:
    return f"for line in {lines!r}:\n    print(line, flush=True)\nsys.exit({exit_code})\n"


_BAD_DISPOSITION = {"verdict": "maybe", "summary": "x", "findings": []}
_EXTRA_KEY = {**DISPOSITION, "score": 3}


@launches
@pytest.mark.parametrize(("harness", "code"), [
    ("claude", _print_lines(["not-json"])),
    ("claude", _print_lines(_stream_lines("claude", MODELS["claude"].model_id)[:1])),
    ("claude", _print_lines(_stream_lines("claude", MODELS["claude"].model_id, disposition=_BAD_DISPOSITION))),
    ("claude", _print_lines(_stream_lines("claude", MODELS["claude"].model_id, disposition=_EXTRA_KEY))),
    ("claude", _print_lines(_event_lines("claude", _set(-1, is_error=True)))),
    ("claude", _print_lines(_event_lines("claude", _set(-1, subtype="error_max_budget_usd")))),
    ("codex", _print_lines(_stream_lines("codex", MODELS["codex"].model_id)[:3])),
    ("codex", _print_lines(_event_lines("codex", _set(-1, type="turn.failed")))),
    ("codex", _print_lines(_stream_lines("codex", MODELS["codex"].model_id), exit_code=3)),
    ("codex", "chunk = 'x' * 65536\nwhile True:\n    sys.stdout.write(chunk)\n    sys.stdout.flush()\n"),
], ids=[
    "non_json", "claude_truncated", "invalid_verdict", "extra_schema_key", "claude_is_error",
    "claude_error_subtype", "codex_truncated", "codex_turn_failed", "nonzero_exit", "stdout_overflow",
])
def test_malformed_response_not_recorded(tmp_path: Path, harness: str, code: str):
    script = _make_scripted_double(tmp_path, harness, code)
    built = build_review_adapter(replace(_config(harness, script), kill_grace_seconds=0.05))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert (outcome.status, outcome.reason) == ("error", "candidate_error")
    assert outcome.record is None and built.observations() == ()


def _drop_usage(events: list[dict]) -> None:
    events[-1].pop("usage")


@launches
@pytest.mark.parametrize(("harness", "edit", "usage", "coverage"), [
    ("claude", _drop_usage, None, "missing"),
    ("codex", _drop_usage, None, "missing"),
    ("claude", _set(-1, usage={"output_tokens": 300}), {"tokens_in": None, "tokens_cached": None, "tokens_out": 300}, "partial"),
    ("codex", _set(-1, usage={"output_tokens": 122}), {"tokens_in": None, "tokens_cached": None, "tokens_out": 122}, "partial"),
])
def test_missing_usage_is_reported_not_zeroed(tmp_path: Path, harness: str, edit, usage, coverage: str):
    script = _make_scripted_double(tmp_path, harness, _print_lines(_event_lines(harness, edit)))
    built = build_review_adapter(_config(harness, script))
    outcome = ReviewerTrial(SPEC, built.adapter).submit(
        CASE, primary_harness=PRIMARY[harness], spare_capacity=True,
    ).result(timeout=5)
    assert outcome.status == "recorded"
    assert (outcome.record["usage"], outcome.record["usage_coverage"]) == (usage, coverage)
    obs, = built.observations()
    assert obs.usage_coverage == coverage
    assert (None if obs.usage is None else obs.usage.__dict__) == usage
