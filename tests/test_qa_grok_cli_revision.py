"""Use two published commits on a local bare remote. No provider work."""

from dataclasses import fields, replace
from pathlib import Path

import pytest

from lib.qa_runners.grok_cli import ReadinessDecision, evaluate_production_readiness
from lib.qa_runners.grok_cli_qualification import (
    ControlVerification, QualifiedRevision, evaluate_revision, help_digest,
)
from lib.qa_runners.pool import AccountState
from tests.test_qa_grok_cli_accounts import Evidence
from tests.test_qa_grok_cli_plan import NOW, _git, git_fixture as git_fixture
from tests.test_qa_grok_cli_qualification import (
    POLICY, Authority, _authorize, control as control, no_send_or_fallback as no_send_or_fallback,
)
from tests.test_qa_grok_cli_worker import ready as ready


@pytest.fixture
def revisions(control):
    lane, opt, prepared, record = control
    auth = _authorize(
        prepared, login_digest=prepared.scope.login_digest,
        subscription_scope_digest=prepared.scope.subscription_scope_digest,
        help_digest=help_digest(opt.help_fixtures),
    )
    root = Path(opt.checkout.checkout_dir)
    (root / "file").write_text("B")
    _git(root, "commit", "-am", "B")
    _git(root, "push")
    head = _git(root, "rev-parse", "HEAD")
    new_lane = replace(lane, lane_id="new-lane", brief="test B", commits=(head, opt.checkout.trusted_base))
    new_opt = replace(opt, checkout=replace(opt.checkout, head=head), proof_bundle=None)
    return new_lane, new_opt, record, auth


def _decision(revisions, **changes):
    lane, opt, record, auth = revisions
    kwargs = dict(now=NOW, control=record, authority=Authority(auth), approval_policy_id=POLICY)
    return evaluate_revision(lane, opt, **{**kwargs, **changes})


def test_new_plan_has_its_own_revision_and_no_inherited_result(revisions):
    lane, opt, record, _ = revisions
    result = _decision(revisions)
    assert isinstance(result, QualifiedRevision)
    launch = result.preparation.launch_plan
    assert launch.lane == lane
    assert launch.head == opt.checkout.head != record.launch_plan.head
    assert launch.trusted_base == opt.checkout.trusted_base
    assert [f.name for f in fields(result)] == ["preparation"]
    assert [f.name for f in fields(result.preparation)] == ["resolved_pin", "contract_decision", "launch_plan", "scope"]
    assert repr(result) == "QualifiedRevision()"
    assert _decision(revisions, control=None) == evaluate_production_readiness(lane, opt, now=NOW)
    assert not _decision(revisions, control=None).allowed
    assert not evaluate_production_readiness(lane, replace(opt, proof_bundle=record.bundle), now=NOW).allowed


def test_no_control_keeps_the_original_same_head_path(control):
    lane, opt, _, _ = control
    old = evaluate_production_readiness(lane, opt, now=NOW)
    assert old.allowed
    assert evaluate_revision(lane, opt, now=NOW) == old


@pytest.mark.parametrize("changes", [
    {"login_digest": "c"*64}, {"subscription_scope_digest": "a"*64}, {"help_digest": "e"*64},
    {"cli_version": "2.0.25"}, {"expires_at": NOW}, {"approval_policy_id": "previous"},
    {"control_fixture_digest": "f"*64}, {"model": "grok-4.6"}, {"model_params": (("speed", "fast"),)},
    {"repo": "other/other"}, {"environment_fingerprint": "other"}, {"account": "other"},
])
def test_wrong_scope_refused(revisions, changes):
    result = _decision(revisions, authority=Authority(replace(revisions[3], **changes)))
    assert isinstance(result, ControlVerification) and not result.verified


def test_control_is_checked_even_when_b_looks_ready(revisions):
    _, _, record, auth = revisions
    assert _decision(revisions, authority=None).refusal_code == "qualification-unauthorized"
    assert _decision(revisions, authority=Authority(auth, revoked=True)).refusal_code == "qualification-revoked"
    for key in ("billing", "served_profile", "private_collection", "one_send_recovery", "unattended_cancellation"):
        partial = replace(record, bundle=replace(record.bundle, **{key: None}))
        assert _decision(revisions, control=partial).refusal_code == "control-proof-refused"


def test_recheck_real_selection_and_publication(revisions):
    lane, opt, record, auth = revisions
    for changed in (replace(lane, commits=record.launch_plan.lane.commits),
                    replace(lane, lane_id=record.launch_plan.lane.lane_id),
                    replace(lane, base_ref="dev"), replace(lane, repo="other/other"),
                    replace(lane, environment_name="other"), replace(lane, model_params=(("speed", "fast"),))):
        assert not isinstance(_decision((changed, opt, record, auth)), QualifiedRevision)
    candidate = opt.candidates[0]
    swapped = Evidence()
    swapped.enroll(candidate, "another-valid-login")
    assert _decision((lane, replace(opt, evidence=swapped), record, auth)).refusal_code == "qualification-scope-mismatch"
    for changed_opt in (replace(opt, states=None), replace(opt, enabled=False), replace(opt, evidence=None),
                        replace(opt, checkout=replace(opt.checkout, head=record.launch_plan.head)),
                        replace(opt, states=lambda names: {k: AccountState(limited=True) for k in names})):
        result = _decision((lane, changed_opt, record, auth))
        assert isinstance(result, ReadinessDecision) and not result.allowed


@pytest.mark.parametrize("change,expected", [
    ({"observed_at": NOW}, True),
    ({"observed_at": NOW-101}, False),
    ({"spend_blocked_until": NOW+900, "max_billable_seconds": 300}, False),
    ({"paid_credits_blocked": False}, False),
    ({"overages_blocked": False}, False),
    ({"topups_blocked": False}, False),
])
def test_independently_refreshed_subscription(revisions, change, expected):
    lane, opt, record, auth = revisions
    original = opt.candidates[0]
    renewed = replace(original, proof={**original.proof, **change})
    evidence = Evidence()
    evidence.enroll(renewed, "login-7439")
    opt = replace(opt, candidates=(renewed,), evidence=evidence)
    assert isinstance(_decision((lane, opt, record, auth)), QualifiedRevision) is expected
