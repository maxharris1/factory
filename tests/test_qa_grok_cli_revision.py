"""Use two published commits on a local bare remote. No provider work."""

import json
import time
from copy import deepcopy
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.commands import qa as qa_command
from lib.qa_runners import Launched, LaunchFailed, RunnerOutage, grok_cli_send, submission_uncertain
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_runners.grok_cli import (
    GrokCliTransport, LaunchPreparation, ReadinessDecision, evaluate_production_readiness, plan_production_launch,
)
from lib.qa_runners.grok_cli_contract import AbsenceDecision, grok_cli_2_0_25_help
from lib.qa_runners.grok_cli_lifecycle import GrokCliLifecycle
from lib.qa_runners.grok_cli_plan import CheckoutSpec, PinRequest
from lib.qa_runners.grok_cli_qualification import (
    ControlVerification, QualifiedRevision, RevisionControl, evaluate_revision, help_digest,
    revision_submission_gate, verify_control,
)
from lib.qa_runners.grok_cli_send import GrokCliSender
from lib.qa_runners.pool import AccountState
from tests.test_qa_grok_cli_accounts import Evidence
from tests.test_qa_grok_cli_help import CLAP_CLOUD_HELP, CLAP_SEND_HELP
from tests.test_qa_grok_cli_lifecycle import CANCEL_HELP, STOP_HELP, _make_lifecycle, _raw
from tests.test_qa_grok_cli_plan import ACCOUNT, NOW, _git, _row, git_fixture as git_fixture
from tests.test_qa_grok_cli_qualification import (
    POLICY, Authority, _authorize, control as control, no_send_or_fallback as no_send_or_fallback,
)
from tests.test_qa_grok_cli_send import _config, fake_cli as fake_cli, work_root as work_root
from tests.test_qa_grok_cli_worker import (
    cloud_worker as cloud_worker, _status_reply, _TrustedHost,
    _BOUND_MAX_AGE, _EMPTY_LISTING, _LIVE_HELP, _PINNED_PARAMS, _allow_lifecycle_cli, _clap_help, _cli_calls, _receipts,
    _with_2_0_25_help, no_rest as no_rest, ready as ready,
)

_REAL_LAUNCH = CursorCloudRunner.launch
_REAL_LIFECYCLE = {name: getattr(GrokCliLifecycle, name) for name in ("stop", "stop_run", "observe_run")}

_SENDER_CALLS = [
    (owner, name, getattr(owner, name))
    for owner, name in (
        (grok_cli_send, "build_send"), (grok_cli_send, "probe_send_capabilities"),
        (GrokCliSender, "send"), (GrokCliSender, "reconcile"),
    )
]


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


def _reply(run_id):
    return {"id": run_id, "url": f"https://grok.x.ai/runs/{run_id}"}


def _listing(*runs):
    return {"": json.dumps({"runs": runs, "next_cursor": None})}


def _run(lane, run_id):
    return {
        **_reply(run_id), "account": ACCOUNT, "lane_id": lane.lane_id, "environment": lane.environment_name,
        "head": lane.commits[0], "repo": lane.repo,
    }


@pytest.fixture
def unpublished(control, fake_cli, work_root, no_rest, tmp_path, monkeypatch):
    for owner, name, original in _SENDER_CALLS:
        monkeypatch.setattr(owner, name, original)
    monkeypatch.setattr(time, "time", lambda: NOW)
    lane_a, opt_a, prepared, record = control
    base = opt_a.checkout.trusted_base
    authority = Authority(_authorize(
        prepared, login_digest=prepared.scope.login_digest,
        subscription_scope_digest=prepared.scope.subscription_scope_digest,
        help_digest=help_digest(opt_a.help_fixtures),
    ))

    def configure(run_id="run-b", **changes):
        fake_cli.configure({
            "help": _LIVE_HELP, "list_pages": _EMPTY_LISTING, "stdout": json.dumps(_reply(run_id)), **changes,
        })

    def transport(opt_in, control=None, clock=lambda: NOW, lifecycle=None):
        return GrokCliTransport(
            opt_in, GrokCliSender(_config(fake_cli.binary, work_root)), revision_control=control, clock=clock,
            lifecycle=lifecycle,
        )

    def publish():
        remote = _git(Path(opt_a.checkout.checkout_dir), "remote", "get-url", "origin")
        second = tmp_path / "second-checkout"
        _git(tmp_path, "clone", remote, str(second))
        _git(second, "switch", "qa/disposable-1")
        (second / "file").write_text("B")
        _git(second, "commit", "-am", "B")
        _git(second, "push")
        head = _git(second, "rev-parse", "HEAD")
        rig.lane_b = replace(lane_a, lane_id="lane-b", brief="REVISION_B_BRIEF", commits=(head, base))
        rig.opt_b = replace(opt_a, checkout=CheckoutSpec(second, base, head, "factory-qa"), proof_bundle=None)

    configure()
    rig = SimpleNamespace(
        lane_a=lane_a, opt_a=opt_a, prepared_a=prepared, record=record, authority=authority,
        control=RevisionControl(record, authority, POLICY),
        cli=fake_cli, work_root=work_root, configure=configure, transport=transport, publish=publish,
    )
    return rig


@pytest.fixture
def rig(unpublished):
    unpublished.publish()
    return unpublished


def test_transport_sends_b_once_with_its_own_lane_and_receipt(unpublished):
    rig = unpublished
    rig.configure("run-a")
    assert rig.transport(rig.opt_a).launch(rig.lane_a).agent_id == "run-a"
    [receipt_a] = _receipts(rig.work_root)
    saved_a, bundle_a = receipt_a.read_bytes(), deepcopy(rig.record.bundle)

    def verify_a():
        return verify_control(
            rig.record, rig.authority, rig.prepared_a.contract_decision, approval_policy_id=POLICY, now=NOW,
            max_age_seconds=_BOUND_MAX_AGE,
        )

    verdict_a = verify_a()
    assert verdict_a.verified

    rig.publish()
    rig.configure("run-b", list_pages=_listing(_run(rig.lane_a, "run-a")))
    launched = rig.transport(rig.opt_b, rig.control).launch(rig.lane_b)
    assert launched == Launched(agent_id="run-b", url=_reply("run-b")["url"]) and launched.adopted is False
    send_a, send_b = rig.cli.invocations()
    assert (send_a["cwd"], send_b["cwd"]) == (str(rig.opt_a.checkout.checkout_dir), str(rig.opt_b.checkout.checkout_dir))
    assert rig.lane_b.brief in send_b["stdin"] and rig.opt_b.checkout.head in send_b["stdin"]
    assert rig.lane_a.brief not in send_b["stdin"] and rig.opt_a.checkout.head not in send_b["stdin"]
    assert not any(rig.lane_b.brief in value for value in (*send_b["argv"], *send_b["env"].values()))

    [receipt_b] = set(_receipts(rig.work_root)) - {receipt_a}
    saved_b = json.loads(receipt_b.read_bytes())
    assert (saved_b["state"], saved_b["agent_id"]) == ("launched", "run-b")
    assert (saved_b["binding"]["lane_id"], saved_b["binding"]["head"]) == ("lane-b", rig.opt_b.checkout.head)

    assert receipt_a.read_bytes() == saved_a and rig.record.bundle == bundle_a and verify_a() == verdict_a
    for bundle, code in ((None, "missing-proof"), (rig.record.bundle, "scope-mismatch")):
        credit = evaluate_production_readiness(rig.lane_b, replace(rig.opt_b, proof_bundle=bundle), now=NOW)
        assert (credit.allowed, credit.first_missing_proof, credit.refusal_code) == (
            False, "settled-zero-paid-billing", code
        )

    calls = _cli_calls(rig.cli)
    again = rig.transport(rig.opt_b, rig.control).launch(rig.lane_b)
    assert again == launched and again.adopted is True
    assert _cli_calls(rig.cli) == calls


def test_transport_with_control_and_unrelated_bundle_still_needs_the_control(rig):
    opt_in = replace(rig.opt_b, proof_bundle=rig.record.bundle)
    rig.authority.revoked = True
    with pytest.raises(LaunchFailed, match="^grok-transport-qualification-revoked$"):
        rig.transport(opt_in, rig.control).launch(rig.lane_b)
    assert _cli_calls(rig.cli) == (0, 0, 0)
    rig.authority.revoked = False
    assert rig.transport(opt_in, rig.control).launch(rig.lane_b).agent_id == "run-b"
    assert _cli_calls(rig.cli) == (1, 1, 1)


def test_transport_without_control_keeps_exact_head(unpublished):
    rig = unpublished
    rig.configure("run-a")
    assert rig.transport(rig.opt_a).launch(rig.lane_a).agent_id == "run-a"
    assert _cli_calls(rig.cli) == (1, 0, 1)
    receipts = _receipts(rig.work_root)

    rig.publish()
    for bundle, code in ((None, "missing-proof"), (rig.record.bundle, "scope-mismatch")):
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            rig.transport(replace(rig.opt_b, proof_bundle=bundle)).launch(rig.lane_b)
    for invalid in (rig.record, rig.authority, {"record": rig.record}, True):
        with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
            rig.transport(rig.opt_b, invalid)
    assert _cli_calls(rig.cli) == (1, 0, 1) and _receipts(rig.work_root) == receipts


def _revoke(rig, live):
    rig.authority.revoked = True


def _expire(rig, live):
    live["now"] = rig.authority.auth.expires_at


def _lose_protection(rig, live):
    [candidate] = rig.opt_b.candidates
    candidate.proof["paid_credits_blocked"] = False
    rig.opt_b.evidence.enroll(candidate, "login-7439")


def _exhaust(rig, live):
    live["state"] = AccountState(limited=True)


def _change_login(rig, live):
    rig.opt_b.evidence.enroll(rig.opt_b.candidates[0], "login-changed")


def _commit_newer(rig, live):
    checkout = Path(rig.opt_b.checkout.checkout_dir)
    (checkout / "file").write_text("C")
    _git(checkout, "commit", "-am", "C")


def _move_branch(rig, live):
    _git(Path(rig.opt_b.checkout.checkout_dir), "switch", "-c", "qa/disposable-2")
    _git(Path(rig.opt_b.checkout.checkout_dir), "push", "-u", "origin", "HEAD")


@pytest.mark.parametrize(
    ("change", "code", "step"),
    [
        pytest.param(_revoke, "qualification-revoked", "settled-zero-paid-billing", id="revoked"),
        pytest.param(_expire, "qualification-expired", "settled-zero-paid-billing", id="expired"),
        pytest.param(
            _lose_protection, "spend-unprotected", "included-only-protection", id="subscription-protection-lost"
        ),
        pytest.param(_exhaust, "exhausted", "included-only-protection", id="quota-exhausted"),
        pytest.param(_change_login, "qualification-scope-mismatch", "settled-zero-paid-billing", id="login-changed"),
        pytest.param(_commit_newer, "checkout-mismatched", "revision-and-environment", id="checkout-moved"),
        pytest.param(_move_branch, "plan-drift", "included-only-protection", id="branch-changed"),
        pytest.param(None, None, None, id="unchanged"),
    ],
)
def test_changed_state_at_submission_prevents_send(rig, change, code, step):
    live = {"now": NOW, "state": AccountState()}
    ticks = []

    def clock():
        ticks.append(_cli_calls(rig.cli))
        if len(ticks) == 2 and change is not None:
            [receipt] = _receipts(rig.work_root)
            assert json.loads(receipt.read_bytes())["state"] == "submitting"
            change(rig, live)
        return live["now"]

    opt_in = replace(rig.opt_b, states=lambda names: {name: live["state"] for name in names})
    transport = rig.transport(opt_in, rig.control, clock)
    if change is None:
        assert transport.launch(rig.lane_b).agent_id == "run-b"
        assert len(rig.cli.invocations()) == 1
    else:
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$") as info:
            transport.launch(rig.lane_b)
        assert not submission_uncertain(info.value)
        status = transport.transport_status()
        assert (status.first_missing_proof, status.refusal_code) == (step, code)
        assert rig.cli.invocations() == [] and _receipts(rig.work_root) == []
    assert ticks[0] == (0, 0, 0) and set(ticks[1:]) == {(1, 1, 0)}


@pytest.mark.parametrize("read", ["states", "is_revoked"])
@pytest.mark.parametrize("remaining", [0, 1], ids=["expired", "still-valid"])
def test_authority_expiring_during_submission_reads_prevents_send(rig, monkeypatch, read, remaining):
    live, calls = {"now": NOW}, []
    monkeypatch.setattr(time, "time", lambda: live["now"])

    def advance(name):
        calls.append(name)
        if calls.count(read) == 2:
            live["now"] = rig.authority.auth.expires_at - remaining

    def states(names):
        advance("states")
        return {name: AccountState() for name in names}

    def is_revoked(_qualification_id):
        advance("is_revoked")
        return False

    monkeypatch.setattr(rig.authority, "is_revoked", is_revoked)
    transport = rig.transport(replace(rig.opt_b, states=states), rig.control, lambda: live["now"])
    if remaining:
        assert transport.launch(rig.lane_b).agent_id == "run-b"
        assert len(rig.cli.invocations()) == 1
    else:
        with pytest.raises(LaunchFailed, match="^grok-transport-qualification-expired$") as info:
            transport.launch(rig.lane_b)
        assert not submission_uncertain(info.value)
        assert rig.cli.invocations() == [] and _receipts(rig.work_root) == []
    assert live["now"] == rig.authority.auth.expires_at - remaining


def _date_control(rig, slot, when):
    served = replace(rig.record.bundle.served_profile, started_at=when - 1)
    if slot == "receipt":
        served = replace(served, receipts=(replace(served.receipts[0], recorded_at=when),))
    bundle = replace(rig.record.bundle, served_profile=served)
    if slot != "receipt":
        bundle = replace(bundle, **{slot: replace(getattr(bundle, slot), recorded_at=when)})
    rig.record = replace(rig.record, bundle=bundle)
    rig.control = replace(rig.control, record=rig.record)


def _date_login(rig, table, when):
    records = getattr(rig.opt_b.evidence, table)
    for key, [record] in records.items():
        records[key] = [replace(record, observed_at=when)]


def _date_subscription(rig, _name, when):
    [candidate] = rig.opt_b.candidates
    candidate.proof["observed_at"] = when
    rig.opt_b.evidence.enroll(candidate, "login-7439")


@pytest.mark.parametrize("age", [_BOUND_MAX_AGE, _BOUND_MAX_AGE - 1], ids=["goes-stale", "still-fresh"])
@pytest.mark.parametrize(
    ("date", "name", "code", "step"),
    [
        *(
            pytest.param(_date_control, slot, "control-proof-refused", step, id=slot)
            for slot, step in (
                ("billing", "settled-zero-paid-billing"), ("served_profile", "served-grok-profile"),
                ("receipt", "served-grok-profile"), ("private_collection", "private-collection"),
                ("one_send_recovery", "one-send-recovery"), ("unattended_cancellation", "unattended-cancellation"),
            )
        ),
        pytest.param(_date_login, "logins", "stale-binding", "included-only-protection", id="login"),
        pytest.param(_date_login, "bindings", "stale-binding", "included-only-protection", id="login-binding"),
        pytest.param(_date_subscription, None, "qualification-expired", "included-only-protection", id="subscription"),
    ],
)
def test_evidence_going_stale_during_the_authority_read_prevents_send(rig, monkeypatch, date, name, code, step, age):
    live, reads = {"now": NOW}, []
    monkeypatch.setattr(time, "time", lambda: live["now"])

    def is_revoked(_qualification_id):
        reads.append(live["now"])
        if len(reads) == 2:
            live["now"] += 1
        return False

    monkeypatch.setattr(rig.authority, "is_revoked", is_revoked)
    date(rig, name, NOW - age)
    transport = rig.transport(rig.opt_b, rig.control, lambda: live["now"])
    if age < _BOUND_MAX_AGE:
        assert transport.launch(rig.lane_b).agent_id == "run-b"
        assert len(rig.cli.invocations()) == 1
    else:
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$") as info:
            transport.launch(rig.lane_b)
        assert not submission_uncertain(info.value)
        assert rig.cli.invocations() == [] and _receipts(rig.work_root) == []
        status = transport.transport_status()
        assert (status.state, status.first_missing_proof, status.refusal_code) == ("refused", step, code)
        assert transport.transport_status(rig.lane_b).first_missing_proof == step
        del reads[2:]
    assert reads == [NOW, NOW] and live["now"] == NOW + 1
    fresh_check = evaluate_revision(
        rig.lane_b, rig.opt_b, now=live["now"], control=rig.record, authority=rig.authority, approval_policy_id=POLICY
    )
    assert isinstance(fresh_check, QualifiedRevision) is (age < _BOUND_MAX_AGE)


_STOP_ROW = "  stop <id>  end a cloud task\n"
_CANCEL_ROW = "  cancel <id>  end a cloud task\n"


@pytest.mark.parametrize(
    ("rows", "changes", "sends"),
    [
        pytest.param("", {}, 0, id="no-stop-command"),
        pytest.param(_CANCEL_ROW, {}, 0, id="only-an-unverified-command"),
        pytest.param(_STOP_ROW, {"cloud_help_exit": 2}, 0, id="probe-failed"),
        pytest.param(_STOP_ROW, {}, 1, id="verified-command"),
        pytest.param(_CANCEL_ROW + _STOP_ROW, {}, 1, id="verified-command-beside-another"),
    ],
)
def test_live_cli_must_offer_the_verified_stop_command(rig, rows, changes, sends):
    approved = rig.opt_b.help_fixtures.cloud
    assert _STOP_ROW in approved
    rig.configure(cloud_help=approved.replace(_STOP_ROW, rows), **changes)
    transport = rig.transport(rig.opt_b, rig.control)
    if sends:
        assert transport.launch(rig.lane_b).agent_id == "run-b"
        [sent] = rig.cli.invocations()
        [probe] = rig.cli.cloud_probes()
        assert all(probe[key] == sent[key] for key in ("cwd", "env")) and probe["argv"][0] == sent["argv"][0]
    else:
        with pytest.raises(LaunchFailed, match="^grok-transport-consumer-gate-refused$") as info:
            transport.launch(rig.lane_b)
        assert not submission_uncertain(info.value)
        assert _receipts(rig.work_root) == []
    assert len(rig.cli.invocations()) == sends


@pytest.mark.parametrize(("cloud_help", "sends"), [(CANCEL_HELP, 0), (CLAP_CLOUD_HELP, 0), (STOP_HELP, 1)])
def test_lifecycle_cli_must_offer_the_verified_stop_command(rig, tmp_path, monkeypatch, cloud_help, sends):
    _allow_lifecycle_cli(monkeypatch)
    lifecycle, _, _ = _make_lifecycle(tmp_path, {"help": _raw(cloud_help)}, bind=False, work_root=rig.work_root)
    transport = rig.transport(rig.opt_b, rig.control, lifecycle=lifecycle)
    if sends:
        assert transport.launch(rig.lane_b).agent_id == "run-b"
    else:
        with pytest.raises(LaunchFailed, match="^grok-transport-consumer-gate-refused$"):
            transport.launch(rig.lane_b)
        assert _receipts(rig.work_root) == []
    assert len(rig.cli.invocations()) == sends


def test_actual_2_0_25_help_never_sends(rig):
    for fixtures in (_clap_help(), grok_cli_2_0_25_help()):
        with pytest.raises(LaunchFailed, match="^grok-transport-contract-unverified$"):
            rig.transport(_with_2_0_25_help(rig.opt_b, fixtures), rig.control).launch(rig.lane_b)
    assert _cli_calls(rig.cli) == (0, 0, 0)

    qualified = evaluate_revision(
        rig.lane_b, rig.opt_b, now=NOW, control=rig.record, authority=rig.authority, approval_policy_id=POLICY
    )
    assert isinstance(qualified, QualifiedRevision)
    for probes, live_help in enumerate((CLAP_SEND_HELP, grok_cli_2_0_25_help().send), start=1):
        rig.configure(help=live_help)
        with pytest.raises(LaunchFailed, match="^grok-send-private-delivery-unavailable$"):
            rig.transport(rig.opt_b, rig.control).launch(rig.lane_b)
        assert _cli_calls(rig.cli) == (probes, 0, 0)
    assert _receipts(rig.work_root) == []


def test_b_duplicate_check_is_its_own_and_survives_restart(rig):
    run_b = _run(rig.lane_b, "run-b")
    endless = {
        cursor: json.dumps({"runs": [], "next_cursor": f"page-{index}"})
        for index, cursor in enumerate(["", *(f"page-{index}" for index in range(10))])
    }

    def launch(control=rig.control, opt=rig.opt_b):
        return rig.transport(opt, control).launch(rig.lane_b)

    for pages, code in ((_listing(run_b), "duplicate-listed"), (endless, "reconcile-list-truncated")):
        rig.configure(list_pages=pages)
        with pytest.raises(RunnerOutage, match=f"^grok-send-{code}$"):
            launch()

    calls = _cli_calls(rig.cli)
    rig.configure()
    no_stop_proof = replace(rig.record, bundle=replace(rig.record.bundle, unattended_cancellation=None))
    help_a = rig.opt_b.help_fixtures
    no_stop_help = replace(help_a, cloud=help_a.cloud.replace("  stop <id>  end a cloud task\n", ""))
    assert no_stop_help != help_a
    for changes, code in (
        ({"control": replace(rig.control, record=no_stop_proof)}, "control-proof-refused"),
        ({"opt": replace(rig.opt_b, help_fixtures=no_stop_help)}, "contract-(incompatible|unverified)"),
    ):
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            launch(**changes)
    assert _cli_calls(rig.cli) == calls
    assert rig.cli.invocations() == [] and _receipts(rig.work_root) == []

    rig.configure(exit_code=1)
    with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$") as info:
        launch()
    assert submission_uncertain(info.value)
    [receipt] = _receipts(rig.work_root)
    calls = _cli_calls(rig.cli)
    assert calls[2] == 1

    rig.configure("run-second", list_pages=_listing(_run(rig.lane_a, "run-a"), run_b), get=json.dumps(run_b))
    with pytest.raises(RunnerOutage, match="^grok-send-submission-unresolved$") as info:
        launch()
    assert submission_uncertain(info.value)
    assert _cli_calls(rig.cli) == calls and json.loads(receipt.read_bytes())["state"] == "submitting"

    rig.authority.revoked = True
    adopted = rig.transport(rig.opt_b, rig.control).reconcile(rig.lane_b)
    assert adopted == Launched(agent_id="run-b", url=run_b["url"]) and adopted.adopted is True
    rig.authority.revoked = False
    assert launch() == adopted
    assert len(rig.cli.invocations()) == 1


def _refusal(transport, lane=None):
    status = transport.transport_status(lane)
    return status.state, status.first_missing_proof, status.refusal_code


_READY = ("ready", None, None)


def test_recovery_refusal_stays_until_the_run_is_found(rig):
    transport = rig.transport(rig.opt_b, rig.control)

    def refuses(error, code, uncertain):
        with pytest.raises(error, match=f"^grok-send-{code}$") as info:
            transport.launch(rig.lane_b)
        assert submission_uncertain(info.value) is uncertain
        assert _refusal(transport) == ("refused", "one-send-recovery", code)

    assert _refusal(transport) == _READY
    run_b = _run(rig.lane_b, "run-b")
    rig.configure(list_pages=_listing(run_b))
    refuses(RunnerOutage, "duplicate-listed", True)
    assert rig.cli.invocations() == []
    rig.configure(list_pages=_listing(run_b, {**run_b, "url": None}))
    refuses(RunnerOutage, "reconcile-ambiguous", True)
    rig.configure(list_exit=1)
    refuses(RunnerOutage, "reconcile-list-cli-failed", True)
    rig.configure(exit_code=1)
    refuses(RunnerOutage, "cli-failed", True)
    refuses(RunnerOutage, "submission-unresolved", True)
    assert len(rig.cli.invocations()) == 1

    rig.configure(list_pages=_listing(run_b), get=json.dumps(run_b))
    assert transport.reconcile(rig.lane_b).agent_id == "run-b"
    assert _refusal(transport) == _READY

    [receipt] = _receipts(rig.work_root)
    saved = json.loads(receipt.read_bytes())
    receipt.write_text(json.dumps({**saved, "binding": {**saved["binding"], "head": "0" * 40}}))
    refuses(LaunchFailed, "receipt-binding-mismatch", False)
    receipt.write_text("{")
    refuses(RunnerOutage, "receipt-unreadable", True)
    receipt.write_text(json.dumps(saved))
    assert transport.launch(rig.lane_b).adopted is True
    assert _refusal(transport) == _READY
    assert len(rig.cli.invocations()) == 1


def test_adopting_another_lane_keeps_the_recovery_refusal(unpublished):
    rig = unpublished
    rig.configure("run-a")
    assert rig.transport(rig.opt_a).launch(rig.lane_a).agent_id == "run-a"
    rig.publish()
    rig.configure(list_pages=_listing(_run(rig.lane_b, "run-b")))
    transport = rig.transport(rig.opt_b, rig.control)
    with pytest.raises(RunnerOutage, match="^grok-send-duplicate-listed$"):
        transport.launch(rig.lane_b)
    assert transport.recover(rig.lane_a).agent_id == "run-a"
    assert _refusal(transport) == ("refused", "one-send-recovery", "duplicate-listed")
    rig.configure()
    assert transport.launch(rig.lane_b).adopted is False
    assert _refusal(transport) == _READY


@pytest.mark.parametrize(
    ("changes", "step"),
    [
        ({"billing": {"paid_credit_debit": 1}}, "settled-zero-paid-billing"),
        ({"unattended_cancellation": {"attended_only": True}}, "unattended-cancellation"),
    ],
)
def test_opt_in_check_reads_the_control_record_without_its_authority(rig, monkeypatch, changes, step):
    bundle = replace(
        rig.record.bundle, **{slot: replace(getattr(rig.record.bundle, slot), **new) for slot, new in changes.items()}
    )
    transport = rig.transport(rig.opt_b, replace(rig.control, record=replace(rig.record, bundle=bundle)))
    expected = ("refused", step, "control-proof-refused")
    assert _refusal(transport, rig.lane_b) == expected
    monkeypatch.setattr(rig.authority, "authorization_for", lambda _id: pytest.fail("read the authority"))
    assert _refusal(transport) == expected
    assert _refusal(rig.transport(rig.opt_b, rig.control)) == _READY


def _pinned_control(rig):
    """The same control, run with explicit settings that its receipt served."""
    plan, bundle = rig.record.launch_plan, rig.record.bundle
    [receipt] = bundle.served_profile.receipts
    receipt = replace(receipt, effort="effort=high,speed=fast", source="independent")
    record = replace(
        rig.record, launch_plan=replace(plan, lane=replace(plan.lane, model_params=_PINNED_PARAMS)),
        bundle=replace(bundle, served_profile=replace(bundle.served_profile, receipts=(receipt,))),
    )
    return RevisionControl(record, Authority(replace(rig.authority.auth, model_params=_PINNED_PARAMS)), POLICY)


def _unlist_effort(rig):
    [candidate] = rig.opt_b.candidates
    changed = replace(candidate, proof={**candidate.proof, "listing": [_row(efforts=["low"])]})
    rig.opt_b.evidence.enroll(changed, "login-7439")
    return replace(rig.opt_b, candidates=(changed,))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_unlist_effort, id="unlisted-settings"),
        pytest.param(lambda rig: replace(rig.opt_a, proof_bundle=None), id="control-head"),
    ],
)
def test_opt_in_check_needs_a_lane_the_control_can_cover(rig, change):
    control, lane = _pinned_control(rig), replace(rig.lane_b, model_params=_PINNED_PARAMS)
    allowed = rig.transport(rig.opt_b, control)
    assert _refusal(allowed) == _refusal(allowed, lane) == _READY

    opt_in = change(rig)
    transport = rig.transport(opt_in, control)
    assert _refusal(transport) == ("refused", "settled-zero-paid-billing", "qualification-scope-mismatch")
    commits = (opt_in.checkout.head, opt_in.checkout.trusted_base)
    for params in (_PINNED_PARAMS, (), (("effort", "low"),)):
        assert _refusal(transport, replace(lane, commits=commits, model_params=params))[0] == "refused"


def _refused_unsent(rig, opt_in, control, expected):
    transport = rig.transport(opt_in, control)
    assert _refusal(transport) == ("refused", *expected)
    for lane in (rig.lane_b, replace(rig.lane_b, lane_id="lane-other")):
        assert _refusal(transport, lane) == ("refused", *expected)
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{expected[1]}$"):
            transport.launch(lane)
    assert rig.cli.invocations() == []


@pytest.mark.parametrize("age", [_BOUND_MAX_AGE, _BOUND_MAX_AGE + 1])
def test_opt_in_check_holds_the_subscription_to_the_opt_in_age_limit(rig, age):
    _date_subscription(rig, None, NOW - age)
    if age > _BOUND_MAX_AGE:
        expired = ("included-only-protection", "qualification-expired")
        _refused_unsent(rig, rig.opt_b, rig.control, expired)
        unpaid = replace(rig.record.bundle, billing=None)
        _refused_unsent(rig, rig.opt_b, replace(rig.control, record=replace(rig.record, bundle=unpaid)), expired)
        return
    transport = rig.transport(rig.opt_b, rig.control)
    assert _refusal(transport) == _refusal(transport, rig.lane_b) == _READY
    assert transport.launch(rig.lane_b).agent_id == "run-b"
    assert len(rig.cli.invocations()) == 1


def test_opt_in_check_needs_the_controls_own_account_in_date(rig):
    [stale] = rig.opt_b.candidates
    other = replace(stale, account="other-account", proof={**stale.proof, "account": "other-account"})
    _date_subscription(rig, None, NOW - _BOUND_MAX_AGE - 1)
    transport = rig.transport(replace(rig.opt_b, candidates=(stale, other)), rig.control)
    assert _refusal(transport) == ("refused", "settled-zero-paid-billing", "qualification-scope-mismatch")
    _date_subscription(rig, None, NOW)
    assert _refusal(transport) == _READY


def _with_profile(opt_in, **changes):
    [candidate] = opt_in.candidates
    return replace(opt_in, candidates=(replace(candidate, profile=replace(candidate.profile, **changes)),))


@pytest.mark.parametrize(
    ("change", "step", "code"),
    [
        *(
            pytest.param(change, "included-only-protection", code, id=name)
            for name, change, code in (
                ("no-environ", lambda o: replace(o, environ=None), "missing-environ"),
                ("api-key", lambda o: replace(o, environ={"XAI_API_KEY": "synthetic"}), "api-key-override"),
                ("environ-name", lambda o: replace(o, environ={"A=B": "x"}), "invalid-environ"),
                ("profile-type", lambda o: replace(o, candidates=(replace(o.candidates[0], profile="x"),)),
                 "invalid-profile"),
                ("git-config", lambda o: _with_profile(o, approved_git_config={"OTHER": "/x"}), "invalid-profile"),
                ("relative-home", lambda o: _with_profile(o, home="home"), "profile-not-isolated"),
                ("shared-home", lambda o: _with_profile(o, home=o.candidates[0].profile.grok_home),
                 "profile-not-isolated"),
                ("evidence-readers", lambda o: replace(o, evidence=object()), "unbound"),
            )
        ),
        *(
            pytest.param(change, "revision-and-environment", code, id=name)
            for name, change, code in (
                ("no-directory", lambda o: replace(o, checkout=replace(o.checkout, checkout_dir="")),
                 "checkout-missing"),
                ("no-environment", lambda o: replace(o, checkout=replace(o.checkout, environment_name="")),
                 "environment-mismatch"),
                ("checkout-type", lambda o: replace(o, checkout="checkout"), "invalid-checkout"),
            )
        ),
    ],
)
def test_opt_in_check_reports_what_the_opt_in_alone_refuses(rig, change, step, code):
    assert _refusal(rig.transport(rig.opt_b, rig.control)) == _READY
    _refused_unsent(rig, change(rig.opt_b), rig.control, (step, code))


@pytest.mark.parametrize("field", ["lane_id", "brief", "repo", "base_ref"])
def test_opt_in_check_needs_a_control_that_names_its_lane(rig, field):
    plan = rig.record.launch_plan
    record = replace(rig.record, launch_plan=replace(plan, lane=replace(plan.lane, **{field: ""})))
    expected = ("settled-zero-paid-billing", "qualification-scope-mismatch")
    _refused_unsent(rig, rig.opt_b, replace(rig.control, record=record), expected)


def test_opt_in_check_ignores_an_operator_pin_that_explicit_lanes_never_use(rig):
    transport = rig.transport(replace(rig.opt_b, operator_pin=PinRequest("auto")), rig.control)
    assert _refusal(transport) == _refusal(transport, rig.lane_b) == _READY
    assert _refusal(transport, replace(rig.lane_b, model=None))[2] == "auto"
    assert transport.launch(rig.lane_b).agent_id == "run-b"


def test_another_lanes_refusal_replaces_the_recovery_refusal(rig):
    rig.configure(list_pages=_listing(_run(rig.lane_b, "run-b")))
    transport = rig.transport(rig.opt_b, rig.control)
    with pytest.raises(RunnerOutage, match="^grok-send-duplicate-listed$"):
        transport.launch(rig.lane_b)
    with pytest.raises(LaunchFailed, match="^grok-transport-missing-pin$"):
        transport.launch(replace(rig.lane_b, lane_id="lane-other", model=None, model_params=()))
    assert _refusal(transport) == ("refused", "explicit-grok-pin", "missing-pin")
    assert rig.cli.invocations() == []


def test_submission_gate_refuses_what_it_did_not_plan(rig):
    prepared = plan_production_launch(rig.lane_b, rig.opt_b, now=NOW)
    assert isinstance(prepared, LaunchPreparation)
    good = dict(
        control=rig.control, plan=prepared.launch_plan, contract=prepared.contract_decision,
        expected_pin=prepared.resolved_pin, absence=AbsenceDecision(True, ()), stop_command=("cloud", "stop"),
    )

    def gate(**changes):
        given = {**good, **changes}
        return revision_submission_gate(
            given["control"], rig.lane_b, rig.opt_b, given["plan"], given["contract"], given["expected_pin"],
            given["absence"], given["stop_command"], clock=lambda: NOW,
        )

    assert gate() is None
    gate(plan=replace(prepared.launch_plan, observed_at=prepared.launch_plan.observed_at - 1))
    for changes, code in (
        ({"control": rig.record}, "invalid-control"),
        ({"plan": None}, "plan-drift"),
        ({"plan": replace(prepared.launch_plan, cwd=str(rig.opt_a.checkout.checkout_dir))}, "plan-drift"),
        ({"plan": replace(prepared.launch_plan, spend_start_before=NOW + 1)}, "plan-drift"),
        ({"contract": None}, "plan-drift"),
        ({"expected_pin": replace(prepared.resolved_pin, effort="high")}, "plan-drift"),
        ({"absence": None}, "consumer-gate-refused"),
        ({"absence": AbsenceDecision(False, ("truncated-listing",))}, "consumer-gate-refused"),
        ({"stop_command": None}, "consumer-gate-refused"),
        ({"stop_command": ("cloud", "cancel")}, "consumer-gate-refused"),
    ):
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            gate(**changes)
    assert repr(rig.control).startswith("<") and POLICY not in repr(rig.control)


def _published_base(rig):
    head = rig.opt_b.checkout
    base = head.trusted_base
    root = Path(head.checkout_dir)
    folder = root.parent / "base-check"
    _git(root, "worktree", "add", "-b", "qa/disposable-base", str(folder), base)
    _git(folder, "push", "-u", "origin", "HEAD")
    return replace(head, checkout_dir=folder, head=base)


def _base_lane(rig):
    return replace(rig.lane_b, lane_id="base-check", commits=(rig.opt_b.checkout.trusted_base,), brief="BASE_BRIEF")


def test_one_transport_sends_and_adopts_distinct_head_and_base(rig):
    base = _published_base(rig)
    opt = replace(rig.opt_b, base_checkout=base)
    transport = rig.transport(opt, rig.control)
    base_lane = _base_lane(rig)
    rig.configure("run-head")
    assert transport.launch(rig.lane_b).agent_id == "run-head"
    rig.configure("run-base", list_pages=_listing(_run(rig.lane_b, "run-head")))
    assert transport.launch(base_lane).agent_id == "run-base"
    head_send, base_send = rig.cli.invocations()
    assert head_send["cwd"] == str(opt.checkout.checkout_dir)
    assert base_send["cwd"] == str(base.checkout_dir)
    assert f"tested commit: {opt.checkout.head}" in head_send["stdin"]
    assert f"tested commit: {base.head}" in base_send["stdin"]
    assert "kind: base" in base_send["stdin"] and rig.lane_b.brief not in base_send["stdin"]
    assert len(_receipts(rig.work_root)) == 2
    restarted = rig.transport(replace(opt, enabled=False), rig.control)
    for lane, agent in ((rig.lane_b, "run-head"), (base_lane, "run-base")):
        replay = restarted.launch(lane)
        assert replay.agent_id == agent and replay.adopted is True
    assert len(rig.cli.invocations()) == 2


@pytest.mark.parametrize(("bad", "code"), [
    ("absent", "lane-commits-mismatch"), ("wrong-head", "lane-commits-mismatch"),
    ("wrong-base", "lane-commits-mismatch"), ("wrong-env", "lane-commits-mismatch"),
    ("swapped-pair", "lane-commits-mismatch"), ("swapped-dir", "checkout-mismatched"),
    ("dirty", "checkout-dirty"), ("no-control", "missing-proof"),
])
def test_base_checkout_cannot_bypass_production_checks(rig, bad, code):
    spec = _published_base(rig)
    lanes = [_base_lane(rig)]
    if bad == "wrong-head":
        spec = replace(spec, head=rig.opt_b.checkout.head)
    elif bad == "wrong-base":
        spec = replace(spec, trusted_base=rig.opt_b.checkout.head)
    elif bad == "wrong-env":
        spec = replace(spec, environment_name="other")
    elif bad == "swapped-dir":
        spec = replace(spec, checkout_dir=rig.opt_b.checkout.checkout_dir)
    elif bad == "dirty":
        (Path(spec.checkout_dir) / "file").write_text("uncommitted")
    opt = replace(rig.opt_b, base_checkout=None if bad == "absent" else spec)
    if bad == "swapped-pair":
        opt = replace(opt, checkout=spec, base_checkout=rig.opt_b.checkout)
        lanes.append(rig.lane_b)
    transport = rig.transport(opt, None if bad == "no-control" else rig.control)
    for lane in lanes:
        with pytest.raises(LaunchFailed, match=f"^grok-transport-{code}$"):
            transport.launch(lane)
    assert not rig.cli.invocations() and not _receipts(rig.work_root)


def test_dispatcher_base_checkout_uses_distinct_checkout(tmp_path, rig, cloud_worker, monkeypatch):
    from tests import test_qa_cloud

    # The qualification fixtures normally forbid runner calls. Use real runner
    # methods here with the fake binaries only. no_rest still traps API calls.
    _allow_lifecycle_cli(monkeypatch)
    monkeypatch.setattr(CursorCloudRunner, "launch", _REAL_LAUNCH)
    for name, method in _REAL_LIFECYCLE.items():
        monkeypatch.setattr(GrokCliLifecycle, name, method)
    base = _published_base(rig)
    opt = replace(rig.opt_b, base_checkout=base)
    monkeypatch.setattr(test_qa_cloud, "BASE", base.head)
    lab = test_qa_cloud.Lab(tmp_path / "lab", lanes=1, runners=("cursor-cloud",), gate="block")
    trusted = lab.run.thread.base
    qa = trusted.factory.qa
    config = replace(qa.runners[0], environment=base.environment_name, model="grok-4.7")
    factory = replace(trusted.factory, qa=replace(qa, runners=(config,)))
    lab.run.thread.base = replace(trusted, factory=factory)
    lab.current_head = opt.checkout.head
    lab.head_outcome["qa-1"] = "failed"

    rig.configure("run-head")
    cloud_worker.use_lifecycle({"help": _raw(STOP_HELP), **_status_reply("run-head", "stopped")})
    host = _TrustedHost(tmp_path, cloud_worker)
    source = cloud_worker.source(opt, revision_control=rig.control)
    # Start with the Lab's initialized dispatch database, before enqueueing.
    argv = ["--db", str(lab.run.queue.path), "--orch", str(host.orch), "--once"]
    driver = host._started(lambda: qa_command.run_trusted_qa_worker(argv, personal_cli=source))
    lab.worker.runners = {"cursor-cloud": driver}
    lab.enqueue(ids=1, runner="cursor-cloud", head=lab.current_head)
    lab.tick()
    assert len(rig.cli.invocations()) == 1
    [(lane_id,)] = lab.run.rows("SELECT lane_id FROM qa_lanes WHERE kind = 'head'")
    first = replace(rig.lane_b, lane_id=lane_id)
    rig.configure("run-base", list_pages=_listing(_run(first, "run-head")))
    cloud_worker.use_lifecycle({"help": _raw(STOP_HELP), **_status_reply("run-base", "stopped")})
    lab.tick(6)

    head_send, base_send = rig.cli.invocations()
    for sent, checkout, kind in ((head_send, opt.checkout, "head"), (base_send, base, "base")):
        assert sent["cwd"] == str(checkout.checkout_dir)
        assert f"kind: {kind}" in sent["stdin"]
        assert f"tested commit: {checkout.head}" in sent["stdin"]
        assert f"Test commit `{checkout.head}`" in sent["stdin"]
    assert lab.lanes() == [
        (0, "head", 1, "reported", None, "cursor-cloud"),
        (1, "base-check", 1, "reported", None, "cursor-cloud"),
    ]
    assert lab.header()["result"] == "FAIL" and lab.header()["cause"] == "product"
    assert not lab.logs


@pytest.mark.parametrize("with_control", [True, False], ids=["control", "bundle"])
def test_static_status_includes_a_base_when_only_it_is_eligible(unpublished, with_control):
    rig = unpublished
    rig.opt_b, rig.lane_b = rig.opt_a, rig.lane_a
    base = _published_base(rig)
    control, bundle = rig.control, None
    if not with_control:
        control = None
        proof = rig.record.bundle
        bundle = replace(proof, **{
            field.name: replace(getattr(proof, field.name), head=base.head)
            for field in fields(proof) if hasattr(getattr(proof, field.name), "head")
        })
    opt = replace(rig.opt_a, proof_bundle=bundle, base_checkout=base)
    transport = rig.transport(opt, control)
    lane = _base_lane(rig)
    assert _refusal(transport) == _refusal(transport, lane) == _READY
    assert _refusal(transport, rig.lane_a)[0] == "refused"
    for bad in (replace(base, environment_name="other"), replace(base, checkout_dir=""), replace(base, head="0" * 40)):
        assert _refusal(rig.transport(replace(opt, base_checkout=bad), control))[0] == "refused"
    assert not rig.cli.invocations()
    rig.configure("run-base")
    assert transport.launch(lane).agent_id == "run-base"
    assert _refusal(transport) == _READY
    assert len(rig.cli.invocations()) == 1


def test_personal_cli_source_positional_arguments_preserve_main_order(rig, cloud_worker):
    from lib.qa_runners import cursor_cloud, grok_cli

    clock = lambda: NOW
    src = grok_cli.PersonalCliSource(
        rig.opt_b, cloud_worker.sender, lambda _k: cloud_worker.login,
        cloud_worker.lifecycle, None, clock, rig.control,
    )
    assert src.clock is clock
    assert src.revision_control is rig.control
    assert src.read_synthetic is None
    runner = cursor_cloud.create_for_worker(lambda _: {ACCOUNT: AccountState()}, personal_cli=src)
    assert isinstance(runner, CursorCloudRunner)

    hook = lambda _key, _binding: None
    with_hook = grok_cli.PersonalCliSource(
        rig.opt_b, cloud_worker.sender, lambda _k: cloud_worker.login,
        cloud_worker.lifecycle, None, clock, rig.control, read_synthetic=hook,
    )
    assert with_hook.read_synthetic is hook
    assert isinstance(
        cursor_cloud.create_for_worker(lambda _: {ACCOUNT: AccountState()}, personal_cli=with_hook),
        CursorCloudRunner,
    )
