import ast
import hashlib
import inspect
import json
import socket
import sqlite3
import subprocess
import sys
import urllib.request
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from itertools import permutations
from pathlib import Path

import pytest

import lib.qa_mixed_policy
from lib import queue, routing_settings
from lib.factory_md import QaAllocation, QaConfig, QaLane, QaRunner, load_factory_md
from lib.qa_mixed_policy import (
    MIXED_QA_RUNNERS,
    ProjectMixOptIn,
    ProviderReadiness,
    QaProfile,
    StagedAllocationCandidate,
    _select_from_draw,
    decide_mixed_qa_runner,
    preview_distribution,
    preview_effective_policy,
    read_saved_qa_mix,
    saved_mix_from_live_routing,
    stage_mixed_allocation,
    verify_candidate,
)
from lib.qa_runner_policy import MAX_RECORD_LENGTH, MAX_UNIT_LENGTH, decide_qa_runner
from lib.role_router import ReviewShare, ShareTable, central_routing

PROFILES = (
    QaProfile("claude-cloud", "claude", "claude-opus-5-6", "medium"),
    QaProfile("cursor-cloud", "cursor", "grok-4.7-xhigh", "high"),
    QaProfile("gemini-cloud", "gemini", "gemini-4-neon", "low"),
)
QA = QaConfig(
    runners=(QaRunner("cursor-cloud", "web"), QaRunner("claude-cloud", "ci")),
    lane=QaLane("boot", "http://localhost"),
    profile="none",
    gate="block",
)
ENVIRONMENTS = {"claude": "ci", "cursor-cloud": "web", "gemini": "ci"}
OPT_IN = ProjectMixOptIn(True, 7, ENVIRONMENTS)
READY = tuple(
    ProviderReadiness(p.provider, True, env, p.model, p.effort, 100, {"artifacts": "measured"})
    for p, env in zip(PROFILES, ("ci", "web", "ci"), strict=True)
)


def save_mix(db, expect=None):
    config = central_routing()
    value = {
        "shares": {
            "claude": {"difficulty": "any", "build": 100, "qa": 30},
            "codex": {"difficulty": "any", "review": 100},
            "cursor": {"difficulty": "any", "qa": 40},
            "gemini": {"difficulty": "any", "qa": 30},
        },
        "pools": {"qa": [
            {"harness": p.harness, "model": p.model, "effort": p.effort} for p in reversed(PROFILES)
        ]},
    }
    outcome = routing_settings.change(
        db, config, request_id=f"save-{expect}", actor="owner", approver="owner",
        action="save", expect=expect, value=value, now=99,
    )
    assert outcome.result == "applied", outcome
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        saved = read_saved_qa_mix(connection, config)
        assert saved == saved_mix_from_live_routing(*routing_settings.live_routing(connection, config))
        assert saved.version == outcome.new
        return saved


@pytest.fixture
def inputs(tmp_path):
    return dict(repo="Org/Repo", qa=QA, saved_mix=save_mix(tmp_path / "qa.db"), opt_in=OPT_IN, readiness=READY)


def test_policy_1_stages_exact_saved_profiles_and_project_limits(inputs):
    result = stage_mixed_allocation(**inputs)
    candidate = result.candidate
    assert candidate is not None and not result.refusals
    assert candidate.repo == "org/repo"
    assert candidate.saved_version == 1
    assert candidate.policy_revision == 7
    assert candidate.policy_version.startswith("qa-mixed-alloc/v1:s1:r7:")
    assert len(candidate.input_fingerprint) == 64
    assert candidate.weights == (("claude-cloud", 30), ("cursor-cloud", 40), ("gemini-cloud", 30))
    assert candidate.profiles == PROFILES
    assert candidate.allowed_environments == {"claude-cloud": "ci", "cursor-cloud": "web", "gemini-cloud": "ci"}
    assert candidate.gate == "block" and candidate.visual_hold
    assert verify_candidate(candidate, **inputs).valid
    assert stage_mixed_allocation(**dict(inputs, readiness=READY[::-1])).candidate == candidate
    with pytest.raises(FrozenInstanceError):
        candidate.saved_version = 2
    with pytest.raises(TypeError):
        candidate.allowed_environments["gemini-cloud"] = "other"


def test_claude_cloud_profile_follows_the_shipped_qa_pool_without_a_save(tmp_path):
    db = tmp_path / "empty.db"
    queue.SQLiteJobQueue(db, clock=lambda: 1.0)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        profiles = read_saved_qa_mix(connection, central_routing()).profiles
    assert QaProfile("claude-cloud", "claude", "claude-opus-5-6", "medium") in profiles


def test_policy_1_copies_caller_owned_mappings(inputs):
    environments = dict(ENVIRONMENTS)
    probes = {"artifacts": "measured"}
    inputs.update(
        opt_in=replace(OPT_IN, allowed_environments=environments),
        readiness=(*READY[:2], replace(READY[2], capabilities=probes)),
    )
    candidate = stage_mixed_allocation(**inputs).candidate
    environments.clear()
    probes.clear()
    assert inputs["opt_in"].allowed_environments == ENVIRONMENTS
    assert inputs["readiness"][2].capabilities == {"artifacts": "measured"}
    assert verify_candidate(candidate, **inputs).valid


@pytest.mark.parametrize("readiness", [
    READY[:2],
    (*READY[:2], replace(READY[2], capable=False)),
    (*READY[:2], replace(READY[2], effort="high")),
    (*READY[:2], replace(READY[2], model="/home/private/other")),
    (*READY[:2], replace(READY[2], environment="/home/private/other")),
    (*READY[:2], replace(READY[2], provider="/home/private/other")),
])
def test_policy_1_two_eligible_refuses_entire_mix_with_safe_reasons(inputs, readiness):
    result = stage_mixed_allocation(**dict(inputs, readiness=readiness))
    assert result.candidate is None
    assert result.effective_gate == "block" and not result.gate_weakened
    assert any(r.provider == "gemini-cloud" and r.reason for r in result.refusals)
    assert "private" not in repr(result)


@pytest.mark.parametrize(("changes", "field"), [
    (dict(qa=replace(QA, allocation=QaAllocation(1, (("cursor-cloud", 50), ("claude-cloud", 50))))), "qa.allocation"),
    (dict(qa=replace(QA, runners=(QaRunner("cursor-cloud", "web", "other"),))), "qa.runners.model"),
    (dict(qa=replace(QA, runners=(QaRunner("cursor-cloud", "elsewhere"),))), "qa.runners.environment"),
    (dict(readiness=(*READY, replace(READY[2], provider=" GEMINI "))), "readiness"),
    (dict(opt_in=replace(OPT_IN, allowed_environments={**ENVIRONMENTS, "gemini-cloud": "ci"})), "allowed_environments"),
])
def test_policy_1_ambiguous_precedence(inputs, changes, field):
    result = stage_mixed_allocation(**(inputs | changes))
    assert result.candidate is None
    assert any(r.field == field for r in result.refusals)


def test_policy_1_resaving_identical_mix_requires_new_proposal(inputs, tmp_path):
    first = stage_mixed_allocation(**inputs).candidate
    inputs["saved_mix"] = save_mix(tmp_path / "qa.db", first.saved_version)
    second = stage_mixed_allocation(**inputs).candidate
    assert second.policy_version != first.policy_version
    assert second.input_fingerprint != first.input_fingerprint
    assert not verify_candidate(first, **inputs).valid
    inputs["opt_in"] = replace(OPT_IN, saved_version=first.saved_version)
    assert stage_mixed_allocation(**inputs).candidate is None


@pytest.mark.parametrize("changes", [
    dict(repo="other/repo"),
    dict(qa=replace(QA, gate="report")),
    dict(qa=replace(QA, visual_hold=False)),
    dict(qa=replace(QA, runners=QA.runners[:1])),
    dict(opt_in=replace(OPT_IN, policy_revision=8)),
    dict(opt_in=replace(OPT_IN, saved_version=1)),
    dict(opt_in=replace(OPT_IN, enabled=False)),
    dict(opt_in=None),
    dict(readiness=(*READY[:2], replace(READY[2], recorded_at=101))),
    dict(readiness=(*READY[:2], replace(READY[2], capabilities={}))),
    dict(readiness=READY[:2]),
    dict(
        opt_in=replace(OPT_IN, allowed_environments={**ENVIRONMENTS, "gemini": "other"}),
        readiness=(*READY[:2], replace(READY[2], environment="other")),
    ),
])
def test_policy_1_verify_rejects_input_drift(inputs, changes):
    candidate = stage_mixed_allocation(**inputs).candidate
    verification = verify_candidate(candidate, **(inputs | changes))
    assert not verification.valid
    assert "inputs_changed" in {r.code for r in verification.refusals}


def test_policy_1_profile_and_weight_drift_and_edited_candidate(inputs):
    original = stage_mixed_allocation(**inputs).candidate
    saved = inputs["saved_mix"]
    profiles = (*PROFILES[:2], replace(PROFILES[2], effort="medium"))
    changed = dict(
        inputs, saved_mix=replace(saved, profiles=profiles),
        readiness=(*READY[:2], replace(READY[2], effort="medium")),
    )
    assert stage_mixed_allocation(**changed).candidate.profiles == profiles
    assert not verify_candidate(original, **changed).valid
    weights = (("claude-cloud", 40), ("cursor-cloud", 30), ("gemini-cloud", 30))
    assert not verify_candidate(original, **dict(inputs, saved_mix=replace(saved, shares=weights))).valid
    assert not verify_candidate(replace(original, weights=weights), **inputs).valid


@pytest.mark.parametrize("share", [0.301, -0.1, float("nan"), float("inf")])
def test_policy_1_never_rounds_invalid_percentages(share):
    table = ShareTable(version=1, qa=(ReviewShare("gemini", share),))
    with pytest.raises(ValueError, match="percentage"):
        saved_mix_from_live_routing(central_routing(), table)


@pytest.mark.parametrize("change", [
    dict(version=None),
    dict(shares_defaults=True),
    dict(shares=(("claude", 30), ("cursor", 40), ("gemini", 29))),
    dict(shares=(("claude", 30), ("cursor", 40), ("gemini", 30), ("GEMINI-cloud", 0))),
    dict(profiles=PROFILES[:2]),
    dict(profiles=(*PROFILES, replace(PROFILES[2], provider="gemini"))),
    dict(profiles=(*PROFILES[:2], replace(PROFILES[2], harness="cursor"))),
    dict(profiles=(*PROFILES[:2], replace(PROFILES[2], model="claude-opus-5-5"))),
    dict(off=frozenset({"gemini"})),
])
def test_policy_1_refuses_inconsistent_saved_mix(inputs, change):
    inputs["saved_mix"] = replace(inputs["saved_mix"], **change)
    result = stage_mixed_allocation(**inputs)
    assert result.candidate is None and result.refusals


def test_policy_1_requires_project_permission_for_every_provider(inputs):
    inputs["opt_in"] = replace(OPT_IN, allowed_environments={"cursor": "web", "claude": "ci"})
    result = stage_mixed_allocation(**inputs)
    assert result.candidate is None
    assert any(r.provider == "gemini-cloud" and r.field == "allowed_environments" for r in result.refusals)


def test_policy_1_invalid_readiness_cannot_verify(inputs):
    candidate = stage_mixed_allocation(**inputs).candidate
    inputs["readiness"] = (*READY[:2], replace(READY[2], recorded_at=float("nan")))
    result = verify_candidate(candidate, **inputs)
    assert not result.valid and any(r.provider == "gemini-cloud" for r in result.refusals)


def test_policy_1_two_provider_save_is_not_a_three_provider_proposal(inputs):
    inputs["saved_mix"] = replace(
        inputs["saved_mix"], shares=(("claude", 50), ("cursor", 50)), profiles=PROFILES[:2],
    )
    inputs["readiness"] = READY[:2]
    result = stage_mixed_allocation(**inputs)
    assert result.candidate is None
    assert any(r.provider == "gemini-cloud" and r.field == "shares" for r in result.refusals)


@pytest.fixture
def candidate(inputs):
    return stage_mixed_allocation(**inputs).candidate


@pytest.mark.parametrize(("ticket", "draw", "runner", "assignment_id"), [
    ("1", "502bd5f1bea776f6", "cursor-cloud", "a46e09aeb0478a01"),
    ("2", "2061bb8cce78d37f", "claude-cloud", "1883900d1e99bf0d"),
    ("3", "bd0fe175932fc3f2", "gemini-cloud", "bf7f9960dd5960ef"),
    ("APP-29", "2f30a7b88fbf4236", "claude-cloud", "f35e1ffc45d3805e"),
    ("10000", "c3ea51a283401339", "gemini-cloud", "c69a4d890153555f"),
])
def test_policy_2_fixed_vectors(candidate, ticket, draw, runner, assignment_id):
    decision = decide_mixed_qa_runner(candidate, " ORG/Repo ", f" {ticket} ")
    assert decision.policy_version == "qa-mixed-alloc/v1:s1:r7:6963473003d3123a"
    assert decision.unit == f"org/repo#{ticket}"
    assert decision.selected == runner
    assert decision.assignment_id == assignment_id
    record = decision.record()
    assert record["draw"] == draw
    profile = next(p for p in PROFILES if p.provider == runner)
    assert record["selected"] == {
        "runner": runner, "environment": candidate.allowed_environments[runner],
        "model": profile.model, "effort": profile.effort,
    }
    assert record["fallbacks"] == [p.provider for p in PROFILES if p.provider != runner]
    assert json.loads(json.dumps(record, allow_nan=False)) == record


def test_policy_2_record_and_repo_limits(candidate):
    ticket = "1" * (MAX_UNIT_LENGTH - len("org/repo#"))
    decision = decide_mixed_qa_runner(candidate, candidate.repo, ticket)
    assert len(json.dumps(decision.record())) <= MAX_RECORD_LENGTH
    with pytest.raises(ValueError):
        decide_mixed_qa_runner(candidate, candidate.repo, ticket + "1")
    with pytest.raises(ValueError):
        decide_mixed_qa_runner(candidate, "other/repo", "1")
    with pytest.raises(ValueError):
        replace(decision, model="x" * MAX_RECORD_LENGTH).record()


@pytest.mark.parametrize(("weights", "cut", "before", "at"), [
    ((30, 40, 30), 30, "claude-cloud", "cursor-cloud"),
    ((30, 40, 30), 70, "cursor-cloud", "gemini-cloud"),
    ((0, 50, 50), 50, "cursor-cloud", "gemini-cloud"),
    ((25, 0, 75), 25, "claude-cloud", "gemini-cloud"),
    ((75, 25, 0), 75, "claude-cloud", "cursor-cloud"),
])
def test_policy_2_exact_thresholds(weights, cut, before, at):
    allocation = tuple(zip(MIXED_QA_RUNNERS, weights, strict=True))
    scale = 1 << 64
    boundary = (scale * cut + 99) // 100
    eligible = [name for name, weight in allocation if weight]
    assert _select_from_draw(0, allocation) == eligible[0]
    assert _select_from_draw(boundary - 1, allocation) == before
    assert _select_from_draw(boundary, allocation) == at
    assert _select_from_draw(boundary + 1, allocation) == at
    assert _select_from_draw(scale - 1, allocation) == eligible[-1]


@pytest.mark.parametrize("winner", MIXED_QA_RUNNERS)
def test_policy_2_zero_weight_stays_in_fallbacks(inputs, winner):
    shares = tuple((name, 100 if name == winner else 0) for name in MIXED_QA_RUNNERS)
    inputs["saved_mix"] = replace(inputs["saved_mix"], shares=shares)
    staged = stage_mixed_allocation(**inputs).candidate
    decision = decide_mixed_qa_runner(staged, staged.repo, "42")
    assert decision.selected == winner
    assert decision.fallbacks == tuple(name for name, weight in shares if not weight)
    for draw in (0, (1 << 64) - 1):
        assert _select_from_draw(draw, shares) == winner


TICKETS = tuple(map(str, range(1, 10_001)))


def test_policy_2_all_provider_orders_and_aliases(inputs, candidate):
    expected = [decide_mixed_qa_runner(candidate, candidate.repo, t).selected for t in TICKETS]
    weights = dict(candidate.weights)
    for order in permutations(PROFILES):
        shares = tuple((f" {p.harness.upper()} ", weights[p.provider]) for p in order)
        profiles = tuple(replace(p, provider=p.harness) for p in order)
        saved = replace(inputs["saved_mix"], shares=shares, profiles=profiles)
        envs = {p.provider.upper(): candidate.allowed_environments[p.provider] for p in order}
        ready = tuple(replace(READY[PROFILES.index(p)], provider=p.harness) for p in order)
        staged = stage_mixed_allocation(
            **dict(inputs, saved_mix=saved, opt_in=replace(OPT_IN, allowed_environments=envs), readiness=ready)
        ).candidate
        assert staged == candidate
        assert [decide_mixed_qa_runner(staged, " ORG/REPO ", f" {t} ").selected for t in TICKETS] == expected


def test_policy_2_reconstruct_in_fresh_processes(candidate):
    payload = json.dumps(candidate.to_record(), sort_keys=True)
    restored = StagedAllocationCandidate.from_record(json.loads(payload))
    assert restored == candidate
    expected = [decide_mixed_qa_runner(candidate, candidate.repo, t).selected for t in TICKETS]
    script = """
import json, sys
from lib.qa_mixed_policy import StagedAllocationCandidate, decide_mixed_qa_runner
candidate = StagedAllocationCandidate.from_record(json.load(sys.stdin))
print(json.dumps([decide_mixed_qa_runner(candidate, candidate.repo, str(i)).selected for i in range(1, 10001)]))
"""
    for seed in ("1", "314159"):
        result = subprocess.run(
            [sys.executable, "-c", script], input=payload, text=True, capture_output=True,
            check=True, env={"PYTHONHASHSEED": seed},
        )
        assert json.loads(result.stdout) == expected


def test_policy_2_reconstruction_keeps_version_bound_to_canonical_policy(candidate):
    record = candidate.to_record()
    record["weights"].reverse()
    record["profiles"].reverse()
    assert StagedAllocationCandidate.from_record(record) == candidate
    record["weights"][0][1] += 1
    record["weights"][1][1] -= 1
    with pytest.raises(ValueError, match="version"):
        StagedAllocationCandidate.from_record(record)


def test_policy_2_lanes_retries_and_later_heads_share_one_unit(candidate):
    assert tuple(inspect.signature(decide_mixed_qa_runner).parameters) == ("candidate", "repo", "ticket")
    runs = [
        ("org/repo", "1", "head-a", 1, 1),
        ("Org/Repo", " 1 ", "head-a", 2, 1),
        ("org/repo", "1", "head-a", 1, 2),
        (" ORG/REPO ", "1", "head-b", 1, 1),
    ]
    decisions = [decide_mixed_qa_runner(candidate, repo, ticket) for repo, ticket, *_ in runs]
    assert decisions == [decisions[0]] * len(runs)
    preview = preview_distribution(candidate, (run[:2] for run in runs))
    assert preview.total == 1
    assert preview.requested == candidate.weights
    assert dict(preview.observed) == {"claude-cloud": 0, "cursor-cloud": 100, "gemini-cloud": 0}


def test_policy_2_batch_reports_actual_draws_without_quotas(candidate):
    preview = preview_distribution(candidate, ((candidate.repo, t) for t in TICKETS))
    assert preview.total == 10_000
    assert preview.requested == candidate.weights
    assert dict(preview.counts) == {"claude-cloud": 2932, "cursor-cloud": 3911, "gemini-cloud": 3157}
    assert dict(preview.observed) == pytest.approx({"claude-cloud": 29.32, "cursor-cloud": 39.11, "gemini-cloud": 31.57})
    doc = REPO_ROOT / "docs/architecture/qa-mixed-policy.md"
    cursor = dict(preview.observed)["cursor-cloud"]
    assert f"observe {cursor:.2f}% Cursor across tickets 1 through 10,000" in " ".join(doc.read_text().split())
    empty = preview_distribution(candidate, [])
    assert empty.total == 0 and not any(dict(empty.observed).values())


NOW = 160.0
WEIGHTED = replace(QA, allocation=QaAllocation(3, (("cursor-cloud", 60), ("claude-cloud", 40))))
REPO_ROOT = Path(__file__).resolve().parents[1]


def preview(inputs, ticket="1", **changes):
    return preview_effective_policy(**(inputs | dict(ticket=ticket, now=NOW) | changes))


@pytest.mark.parametrize("opt_in", [None, replace(OPT_IN, enabled=False)])
def test_policy_3_without_opt_in_preserves_ordered_and_weighted_byte_for_byte(inputs, opt_in):
    stale = tuple(replace(r, recorded_at=-1e9, source="declared", capabilities={}) for r in READY)
    inputs.update(opt_in=opt_in, readiness=stale)
    project, _ = load_factory_md(REPO_ROOT / "factory.md")
    for qa in (QA, project.qa):
        result = preview(inputs, qa=qa)
        assert (result.status, result.runner, result.assignment_record) == ("ordered", qa.runners[0].name, None)
        assert (result.candidate, result.refusals, result.effective_gate) == (None, (), "block")
    for ticket in map(str, range(1, 201)):
        result = preview(inputs, ticket, qa=WEIGHTED)
        decision = decide_qa_runner(WEIGHTED, inputs["repo"], ticket)
        assert (result.status, result.runner) == ("weighted", decision.selected)
        assert json.dumps(result.assignment_record).encode() == json.dumps(decision.record()).encode()
    assert preview(inputs, qa=None).status == "no_qa"


def test_policy_3_fresh_measured_readiness_previews_the_mixed_draw(inputs):
    candidate = stage_mixed_allocation(**inputs).candidate
    for now in (100, 100 + 3600):
        result = preview(inputs, "1", now=now)
        decision = decide_mixed_qa_runner(candidate, inputs["repo"], "1")
        assert (result.status, result.runner, result.candidate) == ("mixed", "cursor-cloud", candidate)
        assert result.assignment_record == decision.record()
        assert result.effective_gate == "block" and not result.gate_weakened


@pytest.mark.parametrize("changes", [
    dict(qa=None),
    dict(qa=replace(QA, shootout=True)),
    dict(qa=replace(QA, runners=(QaRunner("local-docker", "dev"),))),
    dict(qa=replace(QA, runners=(QaRunner("cursor-cloud", "web"), QaRunner("local-docker", "dev")))),
    dict(qa=replace(QA, runners=())),
    dict(qa=replace(QA, profile="fullstack")),
    dict(qa=replace(QA, profile=None)),
    dict(qa=replace(QA, runners=(*QA.runners, QaRunner("gemini-cloud", "ci")))),
    dict(qa=replace(QA, runners=(QaRunner("gemini-cloud", "ci"),))),
    dict(qa=replace(QA, runners=(QaRunner("claude", "ci"),))),
    dict(qa=replace(QA, runners=(*QA.runners, QaRunner("cursor", "web")))),
    dict(qa=replace(QA, runners=(QaRunner("claude-cloud", "ci"), QaRunner("claude-cloud", "ci")))),
])
def test_policy_3_excludes_local_execution_shootout_and_unsupported_configs(inputs, changes):
    result = preview(inputs, **changes)
    qa = changes["qa"]
    assert result.status == "refused" and result.candidate is None
    assert [r.code for r in result.refusals] == ["unsupported_config"]
    assert result.effective_gate == (qa.gate if qa else None) and not result.gate_weakened


@pytest.mark.parametrize("change", [
    dict(shares=(("claude", 30), ("cursor", 40), ("codex", 30))),
    dict(profiles=(*PROFILES[:2], QaProfile("codex", "codex", "gpt-6", "high"))),
])
def test_policy_3_excludes_unsupported_providers(inputs, change):
    result = preview(inputs, saved_mix=replace(inputs["saved_mix"], **change))
    assert result.status == "refused" and result.runner == "cursor-cloud" and result.assignment_record is None
    assert "unsupported_provider" in {r.code for r in result.refusals}
    assert result.effective_gate == "block" and not result.gate_weakened


@pytest.mark.parametrize(("changes", "code"), [
    (dict(now=100 + 3600.5), "stale_readiness"),
    (dict(readiness=(*READY[:2], replace(READY[2], recorded_at=NOW + 1))), "future_readiness"),
    (dict(readiness=(*READY[:2], replace(READY[2], recorded_at=float("nan")))), "invalid_time"),
    (dict(readiness=(*READY[:2], replace(READY[2], recorded_at=float("inf")))), "invalid_time"),
    (dict(readiness=(*READY[:2], replace(READY[2], recorded_at=True))), "invalid_time"),
    (dict(readiness=(*READY[:2], replace(READY[2], source="declared"))), "unmeasured_readiness"),
    (dict(readiness=(*READY[:2], replace(READY[2], capabilities={}))), "incomplete_capabilities"),
    (dict(readiness=(*READY[:2], replace(READY[2], capabilities={"artifacts": "unverified"}))), "incomplete_capabilities"),
    (dict(browser=True), "incomplete_capabilities"),
    (dict(qa=replace(QA, profile="full-stack")), "incomplete_capabilities"),
    (dict(now=float("nan")), "invalid_time"),
    (dict(max_age_seconds=float("inf")), "invalid_time"),
])
def test_policy_3_stale_or_underspecified_readiness_keeps_blocking_qa(inputs, changes, code):
    result = preview(inputs, **changes)
    assert result.status == "refused" and result.candidate is None
    assert code in {r.code for r in result.refusals}
    assert result.runner == "cursor-cloud" and result.assignment_record is None
    assert result.effective_gate == "block" and not result.gate_weakened


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _refuse(*_args, **_kwargs):
    raise AssertionError("preview attempted a side effect")


def test_policy_3_preview_cannot_enqueue_persist_or_contact_a_provider(inputs, tmp_path, monkeypatch):
    db = tmp_path / "qa.db"
    factory_md = REPO_ROOT / "factory.md"
    before = (_sha256(db), _sha256(factory_md))
    for target, name in [
        (socket, "socket"), (socket, "create_connection"), (subprocess, "Popen"), (subprocess, "run"),
        (urllib.request, "urlopen"), (routing_settings, "change"),
    ]:
        monkeypatch.setattr(target, name, _refuse)
    for cls in vars(queue).values():
        for attr in [a for a in vars(cls) if a.startswith("enqueue")] if isinstance(cls, type) else ():
            monkeypatch.setattr(cls, attr, _refuse)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        inputs["saved_mix"] = read_saved_qa_mix(connection, central_routing())
    project, _ = load_factory_md(factory_md)
    outcomes = {
        preview(inputs).status,
        preview(inputs, qa=project.qa).status,
        preview(inputs, qa=WEIGHTED, opt_in=None).status,
        preview(inputs, now=1e9).status,
    }
    assert outcomes == {"mixed", "refused", "weighted"}
    assert (_sha256(db), _sha256(factory_md)) == before


def test_policy_3_module_imports_no_side_effect_paths():
    tree = ast.parse(Path(lib.qa_mixed_policy.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{alias.name}" for alias in node.names} | {node.module}
    forbidden = ("socket", "subprocess", "urllib", "http", "requests", "lib.queue", "lib.dispatch", "lib.github")
    assert not [name for name in imported if name.startswith(forbidden)]
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not attributes & {"change", "execute", "executemany", "executescript", "commit", "enqueue", "write_text"}
    calls = {
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "routing_settings"
    }
    assert calls == {"live_routing"}
