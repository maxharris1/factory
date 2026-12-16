import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace

import pytest

from lib import routing_settings
from lib.factory_md import QaAllocation, QaConfig, QaLane, QaRunner
from lib.qa_mixed_policy import (
    ProjectMixOptIn,
    ProviderReadiness,
    QaProfile,
    read_saved_qa_mix,
    saved_mix_from_live_routing,
    stage_mixed_allocation,
    verify_candidate,
)
from lib.role_router import ReviewShare, ShareTable, central_routing

PROFILES = (
    QaProfile("claude-cloud", "claude", "claude-opus-5-5", "medium"),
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
    (dict(qa=replace(QA, runners=(*QA.runners, QaRunner("cursor", "web")))), "qa.runners"),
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
