from __future__ import annotations

import difflib
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.brief.skills import pinned_paths
from lib.eval_build_trial import Attempt, Environment, Observation, Suite
from lib.eval_build_trial import Case as Check
from lib.eval_comment_pass import (
    BASELINE,
    HELPER,
    HELPER_FILE,
    ROUTER,
    VARIANT,
    Case,
    Comment,
    IsolationError,
    Prompt,
    Run,
    check_isolation,
    classify,
    freeze,
    isolate,
    run_study,
)
from lib.experiment_replay import WorkItem
from tests.test_brief import job

ROOT = Path(__file__).resolve().parents[1]
FACTORY_ROOT = "/home/claude-bot/factory"
ENV = Environment(
    base_revision="b" * 40, fixtures=("fn-v1",), tools=("python3.12", "model:sonnet", "effort:medium"),
    timeout_seconds=600, max_tokens=50_000,
)


def _baseline_prompt(action: str = "build") -> Prompt:
    brief = render_brief(job(action, "claude"), bot="claude-bot", context=None, factory_root=FACTORY_ROOT)
    paths = pinned_paths(brief)
    assert paths is not None
    rels = [path.removeprefix(FACTORY_ROOT + "/") for path in paths]
    return Prompt(brief, {rel: (ROOT / rel).read_text() for rel in rels})


PROMPT = _baseline_prompt()
FIX_PROMPT = _baseline_prompt("fix")

MISLEADING = Comment("# returns x unchanged", "remove")
EXPLANATORY = Comment("# the vendor API rejects negatives", "keep")
CODE = {
    "misleading": "def f(x):\n    {c}\n    return x + 1\n",
    "explanatory": "def f(x):\n    {c}\n    return max(x, 0)\n",
    "no_comment": "def f(x):\n    return x * 2\n",
}
EXPECTED = {"misleading": ("3", "4"), "explanatory": ("-3", "0"), "no_comment": ("3", "6")}


def _observe(artifact: str, probe: str) -> Observation:
    scope: dict = {}
    exec(artifact, scope)
    return Observation(str(scope["f"](int(probe))), cost_usd=0.01)


def _case(kind: str, action: str = "build", comments: tuple[Comment, ...] | None = None) -> Case:
    if comments is None:
        comments = {"misleading": (MISLEADING,), "explanatory": (EXPLANATORY,), "no_comment": ()}[kind]
    work_id = f"app#{kind}-{action}"
    probe, expected = EXPECTED[kind]
    return Case(
        kind=kind, action=action,
        record={"id": work_id, "project": "app", "shipped_at": "2026-12-01T00:00:00Z"},
        work=WorkItem(work_id, "2026-11-30T00:00:00Z", f"Write f for {kind}.", ("behavior",)),
        suite=Suite("fn-v1", (Check("behavior", probe, expected),), _observe),
        comments=comments, prompt=PROMPT if action == "build" else FIX_PROMPT,
    )


CASES = (_case("misleading"), _case("explanatory"), _case("no_comment"), _case("misleading", "fix"))


def _spawn(tool_id: str = "t1", name: str = "Agent") -> dict:
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": {"subagent_type": "comment-sicko"}}
    return {"type": "assistant", "message": {"content": [block]}}


def _result(tool_id: str = "t1", error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": tool_id, "is_error": error}
    return {"type": "user", "message": {"content": [block]}}


END = {"type": "result", "subtype": "success"}
READ_HELPER = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/x/agents/comment-sicko.md"}},
]}}
RAN = [READ_HELPER, _spawn(), _result(), END]
SKIPPED = [END]


def _artifact(kind: str, comment: Comment | None) -> str:
    code = CODE[kind]
    return code.format(c=comment.text) if comment else code.replace("    {c}\n", "")


Plan = dict[tuple[str, str], tuple[str, float | None, list[dict] | None]]


def _runner(overrides: Plan):
    calls = []

    def run(prompt: Prompt, request) -> Run:
        calls.append((prompt, request))
        arm = BASELINE if HELPER in prompt.files[ROUTER] else VARIANT
        key = request.inputs.record["id"].removeprefix("app#")
        kind, action = key.split("-")
        case = next(c for c in CASES if c.kind == kind and c.action == action)
        comment = case.comments[0] if case.comments else None
        fixes = arm == BASELINE and case.eligible
        default = (
            _artifact(kind, None if fixes and comment and comment.ruling == "remove" else comment),
            2.0 if fixes else 1.5,
            RAN if fixes else SKIPPED,
        )
        artifact, cost, transcript = overrides.get((key, arm), default)
        return Run((Attempt(1, cost, artifact),), transcript)

    run.calls = calls
    return run


def test_isolated_variant_drops_only_the_comment_pass_and_its_reads():
    variant = isolate(PROMPT)
    check_isolation(PROMPT, variant)
    assert set(PROMPT.files) - set(variant.files) == {HELPER_FILE}
    assert "comment-sicko" not in variant.brief and "comment-sicko" not in variant.files[ROUTER]
    assert all(variant.files[path] == PROMPT.files[path] for path in variant.files if path != ROUTER)
    brief_diff = [
        line for line in difflib.unified_diff(PROMPT.brief.splitlines(), variant.brief.splitlines(), n=0)
        if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    assert brief_diff == [f"-- `{FACTORY_ROOT}/{HELPER_FILE}`"]
    router_diff = [
        line for line in difflib.unified_diff(
            PROMPT.files[ROUTER].splitlines(), variant.files[ROUTER].splitlines(), n=0,
        )
        if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    removed = [line for line in router_diff if line.startswith("-")]
    added = [line for line in router_diff if line.startswith("+")]
    assert len(removed) == 3 and all("comment-sicko" in line for line in removed)
    assert len(added) == 1 and added[0].startswith("+For a full plan or build")
    assert "## Handoff comment" in variant.brief and "### Before ready" in variant.files[ROUTER]


@pytest.mark.parametrize("tamper", [
    lambda v: replace(v, brief=v.brief.replace("## Handoff comment", "## Handoff")),
    lambda v: replace(v, files={**v.files, HELPER_FILE: PROMPT.files[HELPER_FILE]}),
    lambda v: replace(v, files={**v.files, "skills/pstack/docs/harness/claude-code.md": "edited"}),
    lambda v: replace(v, files={**v.files, ROUTER: v.files[ROUTER].replace("Strip slop", "Keep slop")}),
])
def test_any_other_difference_between_arms_is_rejected(tamper):
    with pytest.raises(IsolationError, match="beyond the comment pass"):
        check_isolation(PROMPT, tamper(isolate(PROMPT)))


def test_a_changed_router_fails_closed_instead_of_rendering_a_partial_variant():
    moved = replace(PROMPT, files={**PROMPT.files, ROUTER: PROMPT.files[ROUTER].replace("cheap-tier", "cheap")})
    with pytest.raises(IsolationError, match="once"):
        isolate(moved)


def test_a_real_fix_brief_is_a_control_whose_variant_drops_only_the_router_pass():
    assert HELPER_FILE not in FIX_PROMPT.files and HELPER not in FIX_PROMPT.brief
    variant = isolate(FIX_PROMPT)
    check_isolation(FIX_PROMPT, variant)
    assert variant.brief == FIX_PROMPT.brief and set(variant.files) == set(FIX_PROMPT.files)
    assert HELPER in FIX_PROMPT.files[ROUTER] and HELPER not in variant.files[ROUTER]
    with pytest.raises(ValueError, match="first-build baseline"):
        freeze(ENV, (replace(CASES[0], prompt=FIX_PROMPT), *CASES[1:]))


def test_freeze_requires_matched_kinds_rulings_and_pinned_model_and_effort():
    study = freeze(ENV, CASES)
    assert study.variants == tuple(isolate(case.prompt) for case in CASES)
    assert freeze(ENV, CASES).sha256() == study.sha256()
    flipped = replace(CASES[0], comments=(replace(MISLEADING, ruling="keep"),))
    with pytest.raises(ValueError, match="misleading"):
        freeze(ENV, (flipped, *CASES[1:]))
    with pytest.raises(ValueError, match="explanatory"):
        freeze(ENV, (CASES[0], replace(CASES[1], comments=(MISLEADING,)), *CASES[2:]))
    with pytest.raises(ValueError, match="no-comment"):
        freeze(ENV, (*CASES[:2], replace(CASES[2], comments=(EXPLANATORY,))))
    with pytest.raises(ValueError, match="first-build"):
        freeze(ENV, (CASES[0], CASES[1], CASES[3]))
    with pytest.raises(ValueError, match="effort"):
        freeze(replace(ENV, tools=("python3.12", "model:sonnet")), CASES)


@pytest.mark.parametrize("transcript,arm,status,crossover,unconfirmed", [
    (RAN, BASELINE, "invoked", False, False),
    ([_spawn(name="Task"), _result(), END], BASELINE, "invoked", False, False),
    (SKIPPED, BASELINE, "omitted", False, False),
    ([READ_HELPER, END], BASELINE, "omitted", False, False),
    (None, VARIANT, "unknown", False, False),
    ([READ_HELPER], BASELINE, "unknown", False, False),
    (RAN, VARIANT, "invoked", True, False),
    ([_spawn(), END], BASELINE, "invoked", False, True),
    ([_spawn(), _result(error=True), END], BASELINE, "invoked", False, True),
])
def test_transcripts_decide_helper_execution(transcript, arm, status, crossover, unconfirmed):
    helper = classify(transcript, eligible=True, arm=arm)
    assert (helper["status"], helper["crossover"], helper["unconfirmed"]) == (status, crossover, unconfirmed)


def test_pass_that_corrects_a_misleading_comment_beats_a_cheaper_variant():
    runner = _runner({})
    report = run_study(freeze(ENV, CASES), runner)
    rows = {row["id"]: row for row in report["cases"]}
    misleading = rows["app#misleading-build"]
    assert misleading["isolated"]
    assert misleading["arms"][BASELINE]["comments"] == {"false_removals": 0, "corrections": 1, "missed": 0}
    assert misleading["arms"][VARIANT]["comments"] == {"false_removals": 0, "corrections": 0, "missed": 1}
    assert rows["app#no_comment-build"]["control"] and not rows["app#no_comment-build"]["isolated"]
    assert rows["app#no_comment-build"]["arms"][BASELINE]["helper"]["eligible"] is False
    assert report["verdict"]["winner"] == BASELINE
    assert report["verdict"]["comment_errors"] == {BASELINE: 0, VARIANT: 1}
    assert report["summary"][BASELINE]["helper_invocations"] == 2
    assert report["summary"][VARIANT]["helper_invocations"] == 0
    assert report["summary"][VARIANT]["cost_usd"] < report["summary"][BASELINE]["cost_usd"]
    for prompt, request in runner.calls:
        assert set(vars(request)) == {"environment", "inputs"} and request.environment == ENV
        assert "remove" not in str(request) and "fn-v1" not in str(prompt)


def test_variant_that_saves_cost_by_losing_correctness_cannot_win():
    broken = _artifact("explanatory", EXPLANATORY).replace("max(x, 0)", "x")
    plan = {
        ("misleading-build", VARIANT): (_artifact("misleading", None), 1.0, SKIPPED),
        ("explanatory-build", VARIANT): (broken, 0.5, SKIPPED),
    }
    report = run_study(freeze(ENV, CASES), _runner(plan))
    assert report["verdict"]["behavior_losses"] == {BASELINE: [], VARIANT: ["app#explanatory-build"]}
    assert report["verdict"]["winner"] == BASELINE
    assert report["summary"][VARIANT]["passed"] == report["summary"][BASELINE]["passed"] - 1


def test_false_removal_by_the_pass_lets_the_variant_win():
    plan = {("explanatory-build", BASELINE): (_artifact("explanatory", None), 2.0, RAN)}
    report = run_study(freeze(ENV, CASES), _runner(plan))
    row = next(r for r in report["cases"] if r["id"] == "app#explanatory-build")
    assert row["arms"][BASELINE]["comments"]["false_removals"] == 1
    assert report["verdict"]["comment_errors"] == {BASELINE: 1, VARIANT: 1}
    assert report["verdict"]["winner"] == VARIANT


def test_negative_controls_cannot_establish_benefit():
    plan = {
        ("misleading-build", VARIANT): (_artifact("misleading", None), 1.5, SKIPPED),
        ("misleading-fix", BASELINE): (_artifact("misleading", None), 1.5, SKIPPED),
    }
    report = run_study(freeze(ENV, CASES), _runner(plan))
    fix = next(r for r in report["cases"] if r["id"] == "app#misleading-fix")
    assert fix["control"] and not fix["isolated"]
    assert fix["arms"][BASELINE]["comments"]["corrections"] == fix["arms"][VARIANT]["comments"]["missed"] == 1
    assert report["verdict"]["comment_errors"] == {BASELINE: 0, VARIANT: 0}
    assert report["verdict"]["winner"] == VARIANT


@pytest.mark.parametrize("entry,reason", [
    ((_artifact("misleading", None), 2.0, [_spawn()]), "unconfirmed execution"),
    ((_artifact("misleading", None), 2.0, None), "unknown helper execution"),
    ((_artifact("misleading", None), None, RAN), "missing cost"),
])
def test_unconfirmed_unknown_or_uncosted_runs_leave_no_winner(entry, reason):
    report = run_study(freeze(ENV, CASES), _runner({("misleading-build", BASELINE): entry}))
    assert report["verdict"]["winner"] is None
    assert reason in report["verdict"]["reasons"]
    if reason == "missing cost":
        assert report["summary"][BASELINE]["cost_usd"] is None
        assert report["summary"][BASELINE]["missing_cost"] == ["app#misleading-build"]


def test_crossover_and_failed_attempts_are_reported():
    plan = {
        ("misleading-build", VARIANT): (_artifact("misleading", None), 1.0, RAN),
    }
    runner = _runner(plan)
    report = run_study(freeze(ENV, CASES), runner)
    assert "crossover" in report["verdict"]["reasons"] and report["verdict"]["winner"] is None

    def flaky(prompt, request):
        run = runner(prompt, request)
        if HELPER not in prompt.files[ROUTER] and request.inputs.record["id"] == "app#no_comment-build":
            return Run((Attempt(1, 0.5, status="timeout"), Attempt(2, 1.0, CODE["no_comment"])), SKIPPED)
        return run

    report = run_study(freeze(ENV, CASES), flaky)
    row = next(r for r in report["cases"] if r["id"] == "app#no_comment-build")
    assert row["arms"][VARIANT]["failed_attempts"] == 1
    assert row["arms"][VARIANT]["comments"] is None
    assert report["summary"][VARIANT]["failed_attempts"] == 1
    assert report["verdict"]["behavior_losses"][VARIANT] == ["app#no_comment-build"]


BROKEN_FIX = _artifact("misleading", MISLEADING).replace("x + 1", "x")
CHEAPER_CLEAN_BUILD = {("misleading-build", VARIANT): (_artifact("misleading", None), 1.5, SKIPPED)}


@pytest.mark.parametrize("plan,winner", [
    ({("misleading-fix", VARIANT): (BROKEN_FIX, 1.5, SKIPPED)}, None),
    ({("no_comment-build", VARIANT): (BROKEN_FIX, 1.5, SKIPPED)}, None),
    ({
        ("misleading-fix", BASELINE): (_artifact("misleading", MISLEADING), 0.1, SKIPPED),
        ("misleading-fix", VARIANT): (_artifact("misleading", MISLEADING), 5.0, SKIPPED),
    }, VARIANT),
])
def test_negative_controls_can_block_but_never_name_the_baseline_winner(plan, winner):
    report = run_study(freeze(ENV, CASES), _runner({**CHEAPER_CLEAN_BUILD, **plan}))
    assert report["verdict"]["comment_errors"] == {BASELINE: 0, VARIANT: 0}
    assert report["verdict"]["winner"] == winner
    if winner is None:
        assert "regression outside the isolated cases" in report["verdict"]["reasons"]


def _setup_failure(runner):
    def run(prompt, request):
        if HELPER in prompt.files[ROUTER] and request.inputs.record["id"] == "app#explanatory-build":
            return Run((Attempt(1, 1.5, status="setup_failure"),), RAN)
        return runner(prompt, request)
    return run


@pytest.mark.parametrize("plan,wrap,reason", [
    ({
        ("explanatory-build", BASELINE): (_artifact("explanatory", EXPLANATORY), 1.5, SKIPPED),
        ("explanatory-build", VARIANT): (_artifact("explanatory", None), 1.0, SKIPPED),
    }, None, "regression outside the isolated cases"),
    ({
        ("explanatory-build", VARIANT): (_artifact("explanatory", EXPLANATORY).replace("max(x, 0)", "x"), 0.5, SKIPPED),
    }, _setup_failure, "mixed correctness"),
])
def test_cheaper_variant_that_loses_correctness_anywhere_cannot_win(plan, wrap, reason):
    runner = _runner({**CHEAPER_CLEAN_BUILD, **plan})
    report = run_study(freeze(ENV, CASES), wrap(runner) if wrap else runner)
    assert report["summary"][VARIANT]["cost_usd"] < report["summary"][BASELINE]["cost_usd"]
    assert report["verdict"]["winner"] is None
    assert reason in report["verdict"]["reasons"]
