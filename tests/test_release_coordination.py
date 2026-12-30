import ast
import base64
import inspect
import json
import logging
import socket
import subprocess
import sys
import time
import traceback
from dataclasses import asdict, fields, replace
from itertools import product
from typing import get_args

import pytest

from lib import release_coordination
from lib.artifact_store import scan_public_text
from lib.commands import ops
from lib.contract_packet import (
    VERSIONS, bind_private_record, check_binding, export_packet, generate_synthetic_example, verify_packet,
)
from lib.factory_md import DEFAULT_BACKLOG_LABEL, FactoryConfig, FactoryContext, parse_factory_md
from lib.feeder.runner import _Candidate, _in_backlog
from lib.feeder.template import IntakeIssue, parse_intake
from lib.feeder_gates import Progress, Ref, RefStatus
from lib.orch_yml import Intake, OrchConfig, Project, load_orch_yml
from lib.release_coordination import (
    COORDINATION_REASON_CODES, CoordinationLedger, CoordinationReasonCode, CoordinationRefused, IntakeAction,
    IntakePort, IntakeRequest, LedgerError, NativeReader, ReleasePair, ReleaseSide, SidePreview, TrustedSource,
    check_side_source, intake_side, preview_release, reconcile_side, render_preview, side_consumer_id, submit_side,
    trusted_source,
)
from lib.verified_dependency import evaluate_verified_dependency, verify_review_target
from tests.test_verified_dependency import GOOD, NOW, POLICY, PR, READ, TRACKER

PACKET = export_packet(generate_synthetic_example("issue-state", seed=1), contract="issue-state")
EVIDENCE = b"private-evidence-body"
CONSUMER = "consumer-tracker"
OTHER_REPO = "other-owner/other-synthetic"
MALFORMED_REPO = "private-sentinel not a slug"
PIN = evaluate_verified_dependency(POLICY, GOOD, now=NOW)
RECORD = bind_private_record(
    PACKET, EVIDENCE, source_repo=PR.repo, source_revision=PR.head_sha, consumer=CONSUMER,
)


def check(record=RECORD, pin=PIN, evidence=EVIDENCE):
    return check_side_source(record, PACKET, evidence, consumer=CONSUMER, pin=pin)


def test_reason_codes_closed():
    assert COORDINATION_REASON_CODES == frozenset(get_args(CoordinationReasonCode)) == {
        "pin-missing", "pin-unsatisfied", "pin-stale", "binding-refused", "source-mismatch",
    }


def test_different_repo_identical_sha_refused_without_source_details(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    trusted = check()
    assert trusted == TrustedSource("org/repo", PR.head_sha)
    assert repr(trusted) == "TrustedSource()"
    assert check(replace(RECORD, source_repo="ORG/repo")) == trusted

    changed = replace(RECORD, source_repo=OTHER_REPO)
    check_binding(changed, PACKET, EVIDENCE, source_revision=PR.head_sha, consumer=CONSUMER)
    sentinels = (
        PR.repo, OTHER_REPO, MALFORMED_REPO, PR.head_sha, PIN.artifact_digest,
        RECORD.packet_digest, RECORD.evidence_sha256, CONSUMER,
    )
    for reason, record, evidence in (
        ("source-mismatch", changed, EVIDENCE),
        ("source-mismatch", replace(RECORD, source_repo=MALFORMED_REPO), EVIDENCE),
        ("binding-refused", RECORD, b"other-evidence"),
        ("binding-refused", replace(RECORD, source_revision="c" * 40), EVIDENCE),
    ):
        with pytest.raises(CoordinationRefused) as refused:
            check(record, evidence=evidence)
        exc = refused.value
        assert exc.reason == reason and exc.args == (reason,)
        assert exc.__cause__ is None and exc.__context__ is None
        surfaces = (str(exc), repr(exc), "".join(traceback.format_exception(exc)))
        assert not [s for s in sentinels for surface in surfaces if s.lower() in surface.lower()]
    assert caplog.text == "" and capsys.readouterr() == ("", "")
    assert verify_packet(PACKET).keys() == VERSIONS[1].top_level_fields


UNAPPROVED = evaluate_verified_dependency(
    POLICY, replace(GOOD, reviews=replace(GOOD.reviews, reviews=())), now=NOW,
)
STALE_READ = evaluate_verified_dependency(POLICY, GOOD, now=NOW + 10_000)
MOVED_HEAD = evaluate_verified_dependency(replace(POLICY, expected_source_sha="c" * 40), GOOD, now=NOW)


@pytest.mark.parametrize("reason,pin", [
    pytest.param("pin-missing", None, id="missing"),
    pytest.param("pin-missing", RECORD, id="record-as-pin"),
    pytest.param("pin-unsatisfied", UNAPPROVED, id="unapproved"),
    pytest.param("pin-unsatisfied", replace(PIN, satisfied=1), id="truthy-satisfied"),
    pytest.param("pin-stale", STALE_READ, id="stale-read"),
    pytest.param("pin-stale", MOVED_HEAD, id="moved-head"),
    pytest.param("pin-stale", verify_review_target(POLICY, TRACKER, PR, now=NOW), id="review-target-only"),
    pytest.param("pin-stale", replace(PIN, reason_code="moved-base"), id="satisfied-with-reason"),
    pytest.param("pin-stale", replace(PIN, source_sha="c" * 40), id="source-sha-replaced"),
    pytest.param("pin-stale", replace(PIN, artifact_digest=None), id="no-artifact-digest"),
    pytest.param(
        "pin-stale",
        replace(PIN, source_sha="main", verified_policy=replace(POLICY, expected_source_sha="main")),
        id="partial-sha",
    ),
    pytest.param("pin-stale", replace(PIN, verified_policy=replace(POLICY, expected_pr_repo=" ")), id="blank-repo"),
    pytest.param("pin-stale", replace(PIN, verified_policy=replace(POLICY, expected_pr_repo=None)), id="no-repo"),
])
def test_source_check_requires_satisfied_pin(monkeypatch, reason, pin):
    check_binding(RECORD, PACKET, EVIDENCE, source_revision=RECORD.source_revision, consumer=CONSUMER)
    assert isinstance(check(), TrustedSource)
    calls = []
    monkeypatch.setattr(release_coordination, "check_binding", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(CoordinationRefused) as refused:
        check(pin=pin)
    assert refused.value.reason == reason and refused.value.__context__ is None
    assert calls == []
    with pytest.raises(CoordinationRefused, match=f"^{reason}$"):
        trusted_source(pin)


BLOCKER = POLICY.dependency
STATUSES = {BLOCKER: RefStatus(Progress.OPEN)}
LINEAR_ACTOR, GITHUB_ACTOR = "linear-actor-sentinel", "github-actor-sentinel"
LINEAR_REPO, GITHUB_REPO = "sentinel-org/linear-consumer", "sentinel-org/github-consumer"
LINEAR_PROJECT, LINEAR_USER = "linear-project-sentinel", "linear-user-sentinel"
CONFIG = OrchConfig(
    poll_seconds=60, projects=(),
    trusted_logins={GITHUB_ACTOR: frozenset()}, trusted_linear_users={f"linear:{LINEAR_ACTOR}": frozenset()},
)
FACTORY = FactoryConfig(
    base_branch="base-sentinel", tickets="github", builder_harness="builder-sentinel",
    reviewer_harness="reviewer-sentinel", rounds_low=1, rounds_high=3, verify="verify-sentinel", ship="handoff",
    skills=(),
)


def bind(consumer):
    return bind_private_record(
        PACKET, EVIDENCE, source_repo=PR.repo, source_revision=PR.head_sha, consumer=side_consumer_id(consumer),
    )


def side(consumer, project, receipt):
    return ReleaseSide(
        consumer=consumer, project=project, config=CONFIG, factory=FACTORY, record=bind(consumer), packet_text=PACKET,
        evidence=EVIDENCE, receipt=receipt, policy=POLICY, dependency_evidence=GOOD,
    )


LINEAR = side(
    Ref("linear", LINEAR_REPO, "SENT-11"),
    Project(LINEAR_REPO, linear_project_ids=frozenset({LINEAR_PROJECT}), intake=Intake(
        linear_state="Todo", linear_assignees={LINEAR_PROJECT: frozenset({LINEAR_USER})},
    )),
    IntakeIssue(
        repo=LINEAR_REPO, tracker="linear", key="SENT-11", title="linear-title-sentinel",
        body="linear-body-sentinel", labels=("linear-label-sentinel",), created_at=900.0, applied_by=LINEAR_ACTOR,
        url="https://linear.example/sentinel", linear_id="linear-id-sentinel", branch="sent-11-branch-sentinel",
        priority=2, linear_project=LINEAR_PROJECT, assignee=LINEAR_USER,
    ),
)
GITHUB = side(
    Ref("github", GITHUB_REPO, "731"),
    Project(GITHUB_REPO, intake=Intake(label="factory:ready", github_assignees=frozenset({"github-taker-sentinel"}))),
    IntakeIssue(
        repo=GITHUB_REPO, tracker="github", key="731", title="github-title-sentinel", body="github-body-sentinel",
        labels=("Factory:Ready",), created_at=901.0, applied_by=GITHUB_ACTOR,
        url="https://github.example/sentinel", assignees=("github-taker-sentinel",), applied_at=902.0,
        author="github-author-sentinel",
    ),
)
SIDES = {"linear": LINEAR, "github": GITHUB}


def preview(linear=LINEAR, github=GITHUB, *, authorized=True, statuses=STATUSES, now=NOW):
    return preview_release(ReleasePair(linear, github, BLOCKER, authorized), statuses=statuses, now=now)


def with_receipt(tracker, /, **changes):
    return replace(SIDES[tracker], receipt=replace(SIDES[tracker].receipt, **changes))


def with_project(tracker, /, **changes):
    return replace(SIDES[tracker], project=replace(SIDES[tracker].project, **changes))


def with_factory(tracker, /, **changes):
    own = SIDES[tracker]
    return replace(own, factory=replace(own.factory, **changes))


def with_record(tracker, /, **changes):
    return replace(SIDES[tracker], record=replace(SIDES[tracker].record, **changes))


def with_blocker(tracker, number):
    return with_receipt(tracker, body=f"Blocked by private-sentinel/upstream#{number}")


NO_PIN = {"policy": None, "dependency_evidence": None}
UNAPPROVED_EVIDENCE = replace(GOOD, reviews=replace(GOOD.reviews, reviews=()))
BLOCKED_STATUSES = {
    **STATUSES,
    Ref("github", "private-sentinel/upstream", "1"): RefStatus(Progress.OPEN),
    Ref("github", "private-sentinel/upstream", "2"): RefStatus(Progress.UNFINISHED, detail="detail-sentinel"),
    Ref("github", "private-sentinel/upstream", "3"): RefStatus(Progress.MISSING),
}
SHARED_CASES = [
    case
    for tracker, own in SIDES.items()
    for case in (
        (tracker, replace(own, **NO_PIN), ("blocker-open", "pin-missing")),
        (tracker, replace(own, dependency_evidence=None), ("blocker-open", "provider-unavailable", "pin-unsatisfied")),
        (
            tracker, replace(own, dependency_evidence=UNAPPROVED_EVIDENCE),
            ("blocker-open", "missing-approval", "pin-unsatisfied"),
        ),
        (
            tracker, replace(own, policy=replace(POLICY, expected_source_sha="c" * 40)),
            ("blocker-open", "moved-head", "pin-stale"),
        ),
        (
            tracker, replace(own, policy=replace(POLICY, dependency=Ref("linear", "org/repo", "TEAM-8"))),
            ("blocker-open", "incomplete-policy", "pin-unsatisfied"),
        ),
        (tracker, with_blocker(tracker, 1), ("blocker-open",)),
        (tracker, with_blocker(tracker, 2), ("blocker-closed",)),
        (tracker, with_blocker(tracker, 3), ("blocker-missing",)),
        (tracker, with_blocker(tracker, 4), ("blocker-unreadable",)),
        (tracker, with_record(tracker, source_repo=OTHER_REPO), ("source-mismatch",)),
        (tracker, with_record(tracker, consumer="consumer-sentinel"), ("binding-refused",)),
        (tracker, replace(own, evidence=b"other-evidence-sentinel"), ("binding-refused",)),
        (tracker, with_receipt(tracker, repo=OTHER_REPO), ("repo-mismatch",)),
        (tracker, with_receipt(tracker, repo=MALFORMED_REPO), ("repo-mismatch",)),
        (tracker, with_receipt(tracker, applied_by="intruder-sentinel"), ("untrusted-actor",)),
        (tracker, with_receipt(tracker, applied_by=None), ("untrusted-actor",)),
        (tracker, with_receipt(tracker, assignee="other-sentinel", assignees=("other-sentinel",)), (
            "disallowed-assignee",
        )),
        (tracker, with_project(tracker, intake=None), ("intake-disabled",)),
    )
]
NATIVE_CASES = [
    ("linear", with_receipt("linear", tracker="github"), ("tracker-mismatch",)),
    ("linear", with_receipt("linear", key="SENT-12", branch="sent-12-x"), ("invalid-ticket-key",)),
    ("linear", with_receipt("linear", linear_project="other-project-sentinel"), (
        "wrong-linear-project", "disallowed-assignee",
    )),
    ("linear", replace(
        with_receipt("linear", linear_project="other-project-sentinel"),
        project=replace(LINEAR.project, intake=Intake(linear_state="Todo")),
    ), ("wrong-linear-project",)),
    *(("linear", with_receipt("linear", linear_id=blank), ("missing-linear-id",)) for blank in (None, "", " \t")),
    ("linear", with_receipt("linear", branch=None), ("invalid-branch",)),
    ("linear", with_receipt("linear", branch="sent-99-other"), ("invalid-branch",)),
    ("github", with_receipt("github", tracker="linear"), ("tracker-mismatch",)),
    ("github", with_receipt("github", key="732"), ("invalid-ticket-key",)),
    ("github", replace(
        with_receipt("github", key="0731"), consumer=Ref("github", GITHUB_REPO, "0731"),
        record=bind(Ref("github", GITHUB_REPO, "0731")),
    ), ("invalid-ticket-key",)),
    ("github", replace(
        with_receipt("github", repo=MALFORMED_REPO), consumer=Ref("github", MALFORMED_REPO, "731"),
        project=replace(GITHUB.project, repo=MALFORMED_REPO), record=bind(Ref("github", MALFORMED_REPO, "731")),
    ), ("repo-mismatch",)),
    ("github", with_project("github", linear_project_ids=frozenset({LINEAR_PROJECT})), ("intake-disabled",)),
    ("linear", with_project("linear", linear_project_ids=frozenset()), ("intake-disabled",)),
    ("github", with_receipt("github", labels=("bug",)), ("missing-intake-label",)),
    ("github", with_receipt("github", branch="factory/issue-732"), ("invalid-branch",)),
    ("github", with_factory("github", tickets="linear"), ("intake-disabled",)),
    ("github", replace(
        with_factory("github", mode="bootstrap"),
        receipt=replace(GITHUB.receipt, labels=("factory:ready", DEFAULT_BACKLOG_LABEL.upper())),
    ), ("in-backlog",)),
    ("github", replace(
        with_factory("github", mode="hardening", follow_up_backlog_label="later-sentinel"),
        receipt=replace(GITHUB.receipt, labels=("factory:ready", "Later-Sentinel")),
    ), ("in-backlog",)),
    *(
        (tracker, with_receipt(tracker, body=f"Target branch: {target}"), ("invalid-branch",))
        for tracker, target in (
            ("linear", "two words"), ("github", "two words"),
            ("linear", LINEAR.receipt.branch), ("github", "factory/issue-731"),
        )
    ),
]
ONE_SIDE_BLOCKED = SHARED_CASES + NATIVE_CASES


def blocked_preview(tracker, changed, **options):
    return preview(**{tracker: changed}, statuses=BLOCKED_STATUSES, **options)


def test_preview_shows_each_side_and_its_own_blockers(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("the preview must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)

    ready = preview(statuses=BLOCKED_STATUSES)
    for tracker, shown in (("linear", ready.linear), ("github", ready.github)):
        assert isinstance(shown, SidePreview)
        assert (shown.tracker, shown.status, shown.reasons) == (tracker, "ready", ())

    for tracker, changed, reasons in ONE_SIDE_BLOCKED:
        other = "github" if tracker == "linear" else "linear"
        shown = blocked_preview(tracker, changed)
        blocked = getattr(shown, tracker)
        assert (blocked.status, blocked.reasons) == ("waits", reasons)
        assert getattr(shown, other) == getattr(ready, other)
        rendered = render_preview(shown).splitlines()
        assert {f"- {tracker}: waits ({', '.join(reasons)})", f"- {other}: ready"} <= set(rendered)

        default_off = blocked_preview(tracker, changed, authorized=False)
        assert getattr(default_off, tracker).reasons == ("coordination-unauthorized", *reasons)
        assert getattr(default_off, other).reasons == ("coordination-unauthorized",)

    assert ReleasePair(LINEAR, GITHUB, BLOCKER).authorized is False
    assert preview(authorized=1).linear.reasons == ("coordination-unauthorized",)
    with pytest.raises(ValueError, match="^each side must name a consumer on its own tracker$"):
        ReleasePair(GITHUB, LINEAR, BLOCKER)


def test_mutually_blocked_sides_keep_their_own_reasons():
    peer = Ref("github", LINEAR_REPO, "731")
    linear = with_receipt("linear", body="Blocked by #731")
    github = replace(
        with_receipt("github", repo=LINEAR_REPO, blocked_by=((LINEAR.consumer.key, "started"),)), consumer=peer,
    )
    statuses = {**STATUSES, peer: RefStatus(Progress.OPEN), LINEAR.consumer: RefStatus(Progress.OPEN)}
    alone = preview(linear=linear, statuses=statuses).linear
    assert alone.reasons == ("blocker-open",)
    assert preview(linear=linear, github=github, statuses=statuses).linear == alone


def test_linear_relation_to_the_shared_blocker_is_one_wait():
    related = with_receipt("linear", blocked_by=((BLOCKER.key, "started"),))
    shown = preview(linear=related)
    assert (shown.linear.status, shown.linear.reasons) == ("ready", ())
    assert shown.github == preview().github
    for statuses in (STATUSES, {}):
        unpinned = preview(linear=replace(related, **NO_PIN), statuses=statuses).linear
        assert unpinned.reasons == preview(linear=replace(LINEAR, **NO_PIN), statuses=statuses).linear.reasons

    other = with_receipt("linear", blocked_by=((BLOCKER.key, "started"), ("TEAM-8", "started")))
    other_ref = Ref("linear", LINEAR_REPO, "TEAM-8")
    assert preview(linear=other).linear.reasons == ("blocker-unreadable",)
    for progress, reasons in ((Progress.OPEN, ("blocker-open",)), (Progress.DONE, ())):
        assert preview(linear=other, statuses={**STATUSES, other_ref: RefStatus(progress)}).linear.reasons == reasons


def test_shared_repo_github_branch_names_its_factory():
    shared = replace(
        with_project("github", shared_repo=True), config=replace(CONFIG, factory_owner="owner-sentinel"),
    )
    for branch, reasons in (
        ("factory/owner-sentinel/issue-731", ()),
        ("factory/issue-731", ("invalid-branch",)),
        ("factory/other/issue-731", ("invalid-branch",)),
    ):
        changed = replace(shared, receipt=replace(shared.receipt, branch=branch))
        assert preview(github=changed).github.reasons == reasons


def test_preview_never_claims_atomic_write():
    tracker, changed, _ = ONE_SIDE_BLOCKED[0]
    for shown in (preview(), blocked_preview(tracker, changed), preview(authorized=False)):
        assert shown.atomic is False
        text = render_preview(shown)
        assert text.count("atomic") == 1
        assert text.endswith("Each tracker is written separately; no cross-service write is atomic.\n")


def nested_text(value):
    if hasattr(value, "__dataclass_fields__"):
        return {found for item in fields(value) for found in nested_text(getattr(value, item.name))}
    if isinstance(value, (tuple, list, frozenset)):
        return {found for item in value for found in nested_text(item)}
    if isinstance(value, dict):
        return nested_text((*value.keys(), *value.values()))
    if isinstance(value, bytes):
        return {value.decode()}
    return {value} if isinstance(value, str) else set()


WORDS_ALSO_IN_FIXED_VOCABULARY = {"linear", "github", "open", "review", "author", "project"}


def test_preview_hides_private_source_details(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    previews = [(preview(), LINEAR, GITHUB), (preview(authorized=False), LINEAR, GITHUB)]
    for tracker, changed, _ in ONE_SIDE_BLOCKED:
        sides = {**SIDES, tracker: changed}
        previews.append((blocked_preview(tracker, changed), sides["linear"], sides["github"]))
    for shown, linear, github in previews:
        pair = ReleasePair(linear, github, BLOCKER)
        sentinels = {
            word.lower() for word in nested_text(pair) | {str(PR.number), "sentinel", "private"}
            if word.strip() and word.lower() not in WORDS_ALSO_IN_FIXED_VOCABULARY
        }
        sentinels |= {shown.fingerprint, shown.linear.fingerprint, shown.github.fingerprint}
        assert {PR.head_sha, "org/repo"} <= sentinels
        text = render_preview(shown)
        scan_public_text(text)
        for surface in (text, repr(shown), repr(shown.linear), repr(shown.github)):
            assert not [word for word in sentinels if word in surface.lower()]
        for surface in (repr(pair), repr(linear), repr(github), caplog.text):
            assert not [word for word in ("sentinel", "org/repo", PR.head_sha) if word in surface.lower()]
    assert capsys.readouterr() == ("", "")

    forged = replace(preview(), linear=SidePreview("linear", ("code-sentinel",), "f" * 64))
    with pytest.raises(ValueError) as refused:
        render_preview(forged)
    assert "sentinel" not in str(refused.value)


OTHER_VALUES = {
    "labels": ("factory:ready", "extra"), "created_at": 1.0, "applied_at": 1.0, "priority": 4,
    "blocked_by": (("SENT-1", "completed"),), "assignees": ("someone",),
}


def bound_input_changes(own):
    receipt, record, policy = own.receipt, own.record, own.policy
    for item in fields(receipt):
        yield f"receipt.{item.name}", replace(
            own, receipt=replace(receipt, **{item.name: OTHER_VALUES.get(item.name, "changed")}),
        )
    for item in fields(record):
        yield f"record.{item.name}", replace(own, record=replace(record, **{item.name: "changed"}))
    mapping = policy.state_mapping
    for name, value in {
        "dependency": Ref("linear", "org/repo", "TEAM-8"), "mode": "merged", "authorized": False,
        "state_mapping": None, "expected_pr_repo": "org/other", "expected_pr_number": 43,
        "expected_base_ref": "release", "expected_source_sha": "c" * 40, "expected_base_sha": "c" * 40,
        "max_read_age_seconds": 200.0, "required_checks": ("ci",), "expected_artifact_id": "contract-2",
    }.items():
        yield f"policy.{name}", replace(own, policy=replace(policy, **{name: value}))
    for item in fields(mapping):
        changed = replace(mapping, **{item.name: False if item.name == "trusted" else "changed"})
        yield f"mapping.{item.name}", replace(own, policy=replace(policy, state_mapping=changed))
    yield "policy", replace(own, policy=None)
    yield "pin result", replace(own, dependency_evidence=UNAPPROVED_EVIDENCE)
    yield "packet_text", replace(own, packet_text=PACKET + " ")
    yield "evidence", replace(own, evidence=b"changed")
    yield "consumer", replace(own, consumer=replace(own.consumer, key="9"))
    for name, value in {
        "tickets": "changed", "base_branch": "changed", "mode": "bootstrap", "follow_up_backlog_label": "changed",
    }.items():
        yield f"factory.{name}", with_factory(own.consumer.tracker, **{name: value})
    yield "project.repo", replace(own, project=replace(own.project, repo="org/changed"))
    yield "project.factory_ref", replace(own, project=replace(own.project, factory_ref="ref-changed"))
    yield "project.shared_repo", replace(own, project=replace(own.project, shared_repo=True))
    yield "linear_project_ids", replace(
        own, project=replace(own.project, linear_project_ids=own.project.linear_project_ids | {"changed"}),
    )
    yield "trusted actors", replace(own, config=replace(
        own.config, trusted_logins={"changed": frozenset()}, trusted_linear_users={"linear:changed": frozenset()},
    ))
    intake = own.project.intake
    for name, value in {
        "label": "changed", "linear_state": "changed", "github_assignees": frozenset({"changed"}),
        "linear_assignees": {LINEAR_PROJECT: frozenset({"changed"})},
    }.items():
        if name.startswith(("github", "linear")) and not name.startswith(own.consumer.tracker):
            continue
        yield f"intake.{name}", replace(
            own, project=replace(own.project, intake=replace(intake, **{name: value})),
        )
    yield "intake", replace(own, project=replace(own.project, intake=None))
    yield "factory_owner", replace(own, config=replace(own.config, factory_owner="changed"))


def test_fingerprint_changes_with_each_bound_input():
    base = preview()
    assert preview() == base
    reread = replace(READ, read_at=NOW + 1)
    fresh = replace(
        GOOD, tracker=replace(GOOD.tracker, read=reread), pull_request=replace(GOOD.pull_request, read=reread),
        reviews=replace(GOOD.reviews, read=reread), checks=replace(GOOD.checks, read=reread),
        contract_artifact=replace(GOOD.contract_artifact, read=reread),
    )
    assert preview(
        replace(LINEAR, dependency_evidence=fresh), replace(GITHUB, dependency_evidence=fresh), now=NOW + 2,
    ) == base

    policy_fields = {f"policy.{item.name}" for item in fields(POLICY)}
    for tracker, own in SIDES.items():
        other = "github" if tracker == "linear" else "linear"
        seen = {getattr(base, tracker).fingerprint}
        changes = dict(bound_input_changes(own))
        assert policy_fields <= changes.keys()
        for name, changed in changes.items():
            assert changed != own, name
            shown = preview(**{tracker: changed})
            fingerprint = getattr(shown, tracker).fingerprint
            assert fingerprint not in seen, name
            seen.add(fingerprint)
            assert shown.fingerprint != base.fingerprint, name
            assert getattr(shown, other) == getattr(base, other), name
            for surface in (render_preview(shown), repr(shown)):
                assert fingerprint not in surface and shown.fingerprint not in surface

    unpinned = ReleasePair(replace(LINEAR, **NO_PIN), replace(GITHUB, **NO_PIN), BLOCKER)
    moved = replace(unpinned, blocker=replace(BLOCKER, key="TEAM-8"))
    before, after = (preview_release(pair, statuses={}, now=NOW) for pair in (unpinned, moved))
    assert (before.linear, before.github) == (after.linear, after.github)
    assert before.fingerprint != after.fingerprint

    unauthorized = preview(authorized=False)
    assert unauthorized.linear.fingerprint == base.linear.fingerprint
    assert unauthorized.fingerprint != base.fingerprint
    assert base.linear.fingerprint != base.github.fingerprint


ACTIONS = get_args(IntakeAction)
OTHER = {"linear": "github", "github": "linear"}


class RecordingPort:
    def __init__(self):
        self.requests = []

    def submit(self, request):
        self.requests.append(request)


def run_intake(shown, tracker, actions=ACTIONS, *, authorized=True, statuses=STATUSES, **sides):
    port = RecordingPort()
    fresh = ReleasePair(**{**SIDES, **sides}, blocker=BLOCKER, authorized=authorized)
    results = [
        intake_side(fresh, tracker, action, preview=shown, statuses=statuses, now=NOW, port=port)
        for action in actions
    ]
    assert [(result.tracker, result.action) for result in results] == [(tracker, action) for action in actions]
    assert [result.action for result in results if result.status == "applied"] == [
        request.action for request in port.requests
    ]
    (reasons,) = {result.reasons for result in results}
    assert {result.status for result in results} == {"refused" if reasons else "applied"}
    return reasons, port.requests


APPLIED = {tracker: run_intake(preview(), tracker) for tracker in SIDES}


def test_clean_pair_applies_each_action_once_per_side():
    for tracker, branch in (("linear", LINEAR.receipt.branch), ("github", "factory/issue-731")):
        consumer = SIDES[tracker].consumer
        reasons, requests = APPLIED[tracker]
        assert reasons == ()
        assert [request.action for request in requests] == ["open_branch", "open_draft_pr", "post_brief", "post_go"]
        assert {(r.tracker, r.repo, r.key, r.branch) for r in requests} == {
            (tracker, consumer.repo, consumer.key, branch),
        }


def test_different_repo_identical_sha_blocks_only_that_side(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    for tracker, own in SIDES.items():
        changed = with_record(tracker, source_repo=OTHER_REPO)
        assert changed.record.source_revision == own.record.source_revision == PR.head_sha
        check_binding(
            changed.record, PACKET, EVIDENCE, source_revision=PR.head_sha, consumer=side_consumer_id(own.consumer),
        )
        for shown, first in (
            (preview(), "changed-since-preview"), (preview(**{tracker: changed}), "preview-waits"),
        ):
            assert run_intake(shown, tracker, **{tracker: changed}) == ((first, "source-mismatch"), [])
            assert run_intake(shown, OTHER[tracker], **{tracker: changed}) == APPLIED[OTHER[tracker]]

        fresh = ReleasePair(**{**SIDES, tracker: changed}, blocker=BLOCKER, authorized=True)
        result = intake_side(
            fresh, tracker, "open_branch", preview=preview(), statuses=STATUSES, now=NOW, port=RecordingPort(),
        )
        assert result.status == "refused"
        for surface in (repr(result), caplog.text):
            assert not [word for word in (OTHER_REPO, PR.repo, PR.head_sha) if word in surface]
    assert capsys.readouterr() == ("", "")


CHANGES_AFTER_PREVIEW = [
    *(
        case for tracker, own in SIDES.items() for case in (
            (tracker, with_record(tracker, source_repo=OTHER_REPO), ("source-mismatch",)),
            (tracker, replace(own, policy=replace(POLICY, expected_source_sha="c" * 40)), (
                "blocker-open", "moved-head", "pin-stale",
            )),
            (tracker, with_receipt(tracker, title="changed"), ()),
        )
    ),
    ("linear", with_receipt("linear", branch="sent-11-renamed"), ()),
    ("github", with_receipt("github", labels=("bug",)), ("missing-intake-label",)),
    ("linear", with_project("linear", intake=replace(
        LINEAR.project.intake, base_branches={LINEAR_PROJECT: "release"},
    )), ()),
    *(
        case for tracker in SIDES for case in (
            (tracker, with_project(tracker, factory_ref="release"), ()),
            (tracker, with_factory(tracker, base_branch="release"), ()),
            (tracker, with_receipt(tracker, body="Target branch: release"), ()),
        )
    ),
]


@pytest.mark.parametrize("tracker,changed,fresh_reasons", CHANGES_AFTER_PREVIEW)
def test_change_between_preview_and_intake_blocks_affected_side(tracker, changed, fresh_reasons):
    shown, other = preview(), OTHER[tracker]
    for name in SIDES:
        assert run_intake(shown, name, ACTIONS[:1]) == ((), APPLIED[name][1][:1])

    refused = ("changed-since-preview", *fresh_reasons)
    assert run_intake(shown, tracker, ACTIONS[1:], **{tracker: changed}) == (refused, [])
    assert run_intake(shown, other, ACTIONS[1:], **{tracker: changed}) == ((), APPLIED[other][1][1:])


def renamed_consumer(tracker, key):
    consumer = replace(SIDES[tracker].consumer, key=key)
    branch = f"{key.lower()}-branch" if tracker == "linear" else None
    return replace(with_receipt(tracker, key=key, branch=branch), consumer=consumer, record=bind(consumer))


@pytest.mark.parametrize("tracker,key", [("linear", "SENT-12"), ("github", "732")])
def test_replaced_peer_consumer_is_not_the_authorized_pair(tracker, key):
    replaced = {tracker: renamed_consumer(tracker, key)}
    assert preview(**replaced).linear.status == preview(**replaced).github.status == "ready"
    assert run_intake(preview(), OTHER[tracker], **replaced) == (("preview-mismatch",), [])
    assert run_intake(preview(), tracker, **replaced) == (("preview-mismatch", "changed-since-preview"), [])
    for name in SIDES:
        assert run_intake(preview(**replaced), name, **replaced)[0] == ()


def test_base_change_that_keeps_the_resolved_base_still_applies():
    pinned = with_receipt("github", body="Target branch: release")
    moved = replace(pinned, project=replace(pinned.project, factory_ref="elsewhere"))
    assert run_intake(preview(github=pinned), "github", github=moved) == APPLIED["github"]
    mapped = with_project("linear", intake=replace(
        LINEAR.project.intake, base_branches={LINEAR_PROJECT: FACTORY.base_branch, "other": "release"},
    ))
    assert run_intake(preview(), "linear", linear=mapped) == APPLIED["linear"]


def test_base_and_backlog_match_the_native_feeder():
    mapped = replace(LINEAR, project=replace(LINEAR.project, intake=replace(
        LINEAR.project.intake, base_branches={LINEAR_PROJECT: "mapped"},
    )))
    seen = set()
    for own, target, factory_ref, mode, label in product(
        (LINEAR, mapped, GITHUB), ("none", "Target branch: release", "Target branch: default"), (None, "ref"),
        (None, "bootstrap", "hardening"), ("bug", DEFAULT_BACKLOG_LABEL.upper()),
    ):
        own = replace(
            own, project=replace(own.project, factory_ref=factory_ref), factory=replace(FACTORY, mode=mode),
            receipt=replace(own.receipt, body=target, labels=("factory:ready", label)),
        )
        context = FactoryContext(own.factory, "")
        native = _Candidate(own.project, context, own.receipt, template=parse_intake(target, own.receipt.labels))
        held, tracker = _in_backlog(context, own.receipt), own.consumer.tracker
        assert release_coordination._base_branch(own) == native.base
        assert getattr(preview(**{tracker: own}), tracker).reasons == (("in-backlog",) if held else ())
        seen.add((native.base, held))
    assert seen == {
        *((base, False) for base in ("base-sentinel", "ref", "mapped", "release")),
        *((base, True) for base in ("base-sentinel", "ref", "release")),
    }


@pytest.mark.parametrize("mode", ["bootstrap", "hardening"])
def test_backlog_label_holds_only_github_intake_in_a_mode(mode):
    labels = ("factory:ready", DEFAULT_BACKLOG_LABEL)
    for tracker in SIDES:
        unset = with_receipt(tracker, labels=labels)
        in_mode = replace(with_factory(tracker, mode=mode), receipt=unset.receipt)
        assert run_intake(preview(**{tracker: unset}), tracker, **{tracker: unset}) == APPLIED[tracker]
        held = tracker == "github"
        assert run_intake(preview(**{tracker: in_mode}), tracker, **{tracker: in_mode}) == (
            (("preview-waits", "in-backlog"), []) if held else APPLIED[tracker]
        )
        assert run_intake(preview(**{tracker: unset}), tracker, **{tracker: in_mode}) == (
            ("changed-since-preview", *(("in-backlog",) if held else ())), [],
        )
        unlabelled = with_factory(tracker, mode=mode)
        assert run_intake(preview(**{tracker: unlabelled}), tracker, **{tracker: unlabelled}) == APPLIED[tracker]


@pytest.mark.parametrize("tracker", SIDES)
def test_blocker_status_is_read_again_at_intake(tracker):
    waiting = {tracker: with_blocker(tracker, 1)}
    blocker = Ref("github", "private-sentinel/upstream", "1")
    done, reopened = ({**STATUSES, blocker: RefStatus(progress)} for progress in (Progress.DONE, Progress.OPEN))
    shown = preview(**waiting, statuses=done)
    assert run_intake(shown, tracker, statuses=done, **waiting) == APPLIED[tracker]
    assert run_intake(shown, tracker, statuses=reopened, **waiting) == (("blocker-open",), [])
    assert run_intake(shown, OTHER[tracker], statuses=reopened, **waiting) == APPLIED[OTHER[tracker]]

    held = preview(**waiting, statuses=reopened)
    assert run_intake(held, tracker, statuses=done, **waiting) == (("preview-waits",), [])


@pytest.mark.parametrize("tracker,changed,native", [
    *((name, with_receipt(name, applied_by="intruder-sentinel"), "untrusted-actor") for name in SIDES),
    ("linear", replace(
        with_receipt("linear", linear_project="other-project-sentinel"),
        project=replace(LINEAR.project, intake=Intake(linear_state="Todo")),
    ), "wrong-linear-project"),
    *(
        (name, with_receipt(name, assignee="other-sentinel", assignees=("other-sentinel",)), "disallowed-assignee")
        for name in SIDES
    ),
    ("linear", with_receipt("linear", branch="sent-99-other"), "invalid-branch"),
    ("github", with_receipt("github", branch="factory/issue-732"), "invalid-branch"),
    ("github", with_receipt("github", labels=("bug",)), "missing-intake-label"),
    ("github", replace(
        with_factory("github", mode="bootstrap"),
        receipt=replace(GITHUB.receipt, labels=("factory:ready", DEFAULT_BACKLOG_LABEL)),
    ), "in-backlog"),
    *((name, with_receipt(name, body="Target branch: two words"), "invalid-branch") for name in SIDES),
])
def test_native_rules_refuse_untrusted_actor_wrong_project_assignee_branch_label(tracker, changed, native):
    for shown, first in ((preview(), "changed-since-preview"), (preview(**{tracker: changed}), "preview-waits")):
        assert run_intake(shown, tracker, **{tracker: changed}) == ((first, native), [])
        assert run_intake(shown, OTHER[tracker], **{tracker: changed}) == APPLIED[OTHER[tracker]]


def test_no_authority_delegation_across_sides():
    shown = preview()
    for tracker, own in SIDES.items():
        other = OTHER[tracker]
        for borrowed, reason in (
            (with_receipt(tracker, applied_by=SIDES[other].receipt.applied_by), "untrusted-actor"),
            (replace(own, record=SIDES[other].record), "binding-refused"),
        ):
            assert run_intake(shown, other, **{tracker: borrowed}) == APPLIED[other]
            assert run_intake(shown, tracker, **{tracker: borrowed}) == (("changed-since-preview", reason), [])
            assert run_intake(preview(**{tracker: borrowed}), tracker, **{tracker: borrowed}) == (
                ("preview-waits", reason), [],
            )

        swapped = replace(getattr(shown, tracker), fingerprint=getattr(shown, other).fingerprint)
        assert run_intake(replace(shown, **{tracker: swapped}), tracker) == (
            ("preview-mismatch", "changed-since-preview"), [],
        )
        for unapproved in (False, 1):
            assert run_intake(preview(authorized=unapproved), tracker) == (("preview-mismatch", "preview-waits"), [])
            assert run_intake(shown, tracker, authorized=unapproved) == (("coordination-unauthorized",), [])

        elsewhere = preview_release(
            ReleasePair(LINEAR, GITHUB, replace(BLOCKER, key="TEAM-8"), True), statuses=STATUSES, now=NOW,
        )
        assert run_intake(elsewhere, tracker)[0][:1] == ("preview-mismatch",)
        same_sides = replace(shown, fingerprint=elsewhere.fingerprint)
        assert run_intake(same_sides, tracker) == (("preview-mismatch",), [])


def test_intake_bodies_carry_no_cross_links():
    def linked(tracker):
        peer = SIDES[OTHER[tracker]]
        links = f"{peer.consumer.key} {peer.receipt.url} {peer.consumer.repo} {BLOCKER.repo} {BLOCKER.key}"
        return with_receipt(tracker, title=f"title {links}", body=f"See {links}")

    sides = {tracker: linked(tracker) for tracker in SIDES}
    shown = preview(**sides)
    for tracker, ticket in (("linear", "SENT-11"), ("github", "#731")):
        own, peer = sides[tracker], sides[OTHER[tracker]]
        reasons, requests = run_intake(shown, tracker, **sides)
        assert reasons == () and len(requests) == len(ACTIONS)
        private = nested_text((peer.consumer, peer.receipt, peer.project, peer.record, BLOCKER)) | {
            own.receipt.title, own.receipt.body, own.receipt.url, PR.repo, PR.head_sha,
        }
        private = {word.lower() for word in private if word.strip()} - WORDS_ALSO_IN_FIXED_VOCABULARY
        assert {peer.consumer.key.lower(), peer.consumer.repo, peer.receipt.url, BLOCKER.key.lower()} <= private
        for request in requests:
            assert (request.tracker, request.repo, request.key) == (tracker, own.consumer.repo, own.consumer.key)
            surface = "\n".join(nested_text(request)).lower()
            assert not [word for word in private if word in surface]
            assert repr(request) == f"IntakeRequest(tracker='{tracker}', action='{request.action}')"
            if request.action == "open_branch":
                assert request.body is None
            else:
                assert ticket in request.body
                scan_public_text(request.body)


def test_intake_refuses_values_outside_its_vocabulary():
    port, pair = RecordingPort(), ReleasePair(LINEAR, GITHUB, BLOCKER, True)
    for tracker, action in (("linear", "merge"), ("blocker", "open_branch"), ("both", "post_go"), ("github", None)):
        with pytest.raises(ValueError, match="^intake names a tracker or action outside its vocabulary$"):
            intake_side(pair, tracker, action, preview=preview(), statuses=STATUSES, now=NOW, port=port)
    assert port.requests == []
    assert {item.name for item in fields(IntakeRequest)} == {"tracker", "repo", "key", "action", "branch", "body"}


APPROVER = "approver-sentinel"
LINEAR_USER_ID = "00000000-0000-4000-8000-000000000011"
ORCH_PROJECTS = f"""\
poll_seconds: 60
projects:
  - repo: {LINEAR_REPO}
    factory_ref: {FACTORY.base_branch}
    linear_project_id: {LINEAR_PROJECT}
    intake:
      linear_state: Todo
      linear_assignees: {{{LINEAR_PROJECT}: [{LINEAR_USER_ID}]}}
  - repo: {GITHUB_REPO}
    factory_ref: {FACTORY.base_branch}
    intake: {{label: "factory:ready", github_assignees: [github-taker-sentinel]}}
linear: {{api_key_env: TEST_LINEAR_KEY}}
trusted_logins: {{{GITHUB_ACTOR}: [claude-bot]}}
trusted_linear_users: {{{LINEAR_ACTOR}: [claude-bot]}}
"""
ORCH_SETTINGS = f"""\
dashboard:
  settings: {{spool: /srv/spool, spool_owner: dash, approver: {APPROVER}}}
"""
CLI_LINEAR = with_receipt("linear", assignee=LINEAR_USER_ID)
FACTORY_MD = f"""\
---
base_branch: {FACTORY.base_branch}
tickets: github
builder: {{harness: claude}}
reviewer: {{harness: codex}}
review: {{rounds: {{low: 1, high: 3}}, verify: none}}
ship: handoff
skills: []
---
"""
UNREADABLE = "release preview: a pair, receipt or factory.md input is missing, unreadable or refused\n"


def as_json(value):
    if isinstance(value, dict):
        return {key: as_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, frozenset)):
        return [as_json(item) for item in value]
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return value.value if isinstance(value, Progress) else value


def side_json(own):
    return {
        item.name: as_json(asdict(value) if hasattr(value, "__dataclass_fields__") else value)
        for item in fields(own) if item.name not in ("project", "config", "factory", "receipt")
        for value in [getattr(own, item.name)]
    }


@pytest.fixture
def release_cli(tmp_path, monkeypatch, capsys):
    orch, pair_path, receipts = tmp_path / "orch.yml", tmp_path / "pair.json", tmp_path / "receipts"
    orch.write_text(ORCH_PROJECTS + ORCH_SETTINGS, encoding="utf-8")
    receipts.mkdir()
    factories = {LINEAR_REPO: tmp_path / "linear.md", GITHUB_REPO: tmp_path / "github.md"}
    for path in factories.values():
        path.write_text(FACTORY_MD, encoding="utf-8")

    def write(linear=CLI_LINEAR, github=GITHUB, *, statuses=STATUSES, **top):
        data = {
            "schema": "factory-release-pair/v1", "authorized": True, "blocker": asdict(BLOCKER),
            "statuses": [as_json([asdict(ref), asdict(status)]) for ref, status in statuses.items()],
            "linear": side_json(linear), "github": side_json(github), **top,
        }
        pair_path.write_text(json.dumps(data), encoding="utf-8")
        for own in (linear, github):
            path = receipts / f"{own.consumer.tracker}.json"
            path.write_text(json.dumps(as_json(asdict(own.receipt))), encoding="utf-8")
        return data

    def run(actor=APPROVER, pair=pair_path, named=None):
        if named is None:
            named = [f"{repo}={path}" for repo, path in factories.items()]
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: NOW)
            for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
                patch.setattr(owner, name, lambda *a, **kw: pytest.fail("the preview must stay offline"))
            code = ops.release_preview_command([
                "--actor", actor, "--pair", str(pair), "--receipts", str(receipts), "--orch", str(orch),
                *(word for value in named for word in ("--factory", value)),
            ])
        out, err = capsys.readouterr()
        return code, out, err

    run.write, run.orch, run.pair, run.receipts, run.factories = write, orch, pair_path, receipts, factories
    return run


def test_release_preview_cli_default_off_and_unauthorized(release_cli, capsys, tmp_path):
    assert ops.release_preview_command([]) == 2
    assert ops.release_preview_command(["--help"]) == 0
    assert "--receipts" in capsys.readouterr().out
    module = subprocess.run(
        [sys.executable, "-W", "error", "-m", "lib.commands.ops", "release-preview", "--help"],
        cwd=ops.ROOT, capture_output=True, text=True, timeout=60,
    )
    assert (module.returncode, module.stderr) == (0, "") and "--receipts" in module.stdout

    unauthorized = (1, "", "release preview: unauthorized\n")
    data = release_cli.write()
    assert release_cli(actor="intruder-sentinel") == unauthorized
    assert release_cli(actor="intruder-sentinel", pair=tmp_path / "missing.json") == unauthorized
    assert release_cli(actor="intruder-sentinel", named=["sentinel"]) == unauthorized
    configured = release_cli.orch.read_text(encoding="utf-8")
    release_cli.orch.write_text(ORCH_PROJECTS, encoding="utf-8")
    assert release_cli() == unauthorized
    release_cli.orch.unlink()
    assert release_cli() == unauthorized
    release_cli.orch.write_text(configured, encoding="utf-8")

    waiting = render_preview(preview(authorized=False))
    assert waiting.count("waits (coordination-unauthorized)") == 2
    release_cli.write(authorized=False)
    assert release_cli() == (3, waiting, "")
    release_cli.pair.write_text(
        json.dumps({key: value for key, value in data.items() if key != "authorized"}), encoding="utf-8",
    )
    assert release_cli() == (3, waiting, "")

    linear = data["linear"]
    status = data["statuses"][0]
    for changed in (
        {"schema": "factory-release-pair/v2"},
        {"extra-sentinel": "value-sentinel"},
        {"authorized": 1},
        {"statuses": [status, status]},
        {"statuses": [[status[0], {"progress": "sentinel"}]]},
        {"linear": None},
        {"linear": {**linear, "project": {"repo": LINEAR_REPO}}},
        {"linear": {**linear, "config": {}}},
        {"linear": {**linear, "factory": {"mode": None, "tickets": "github"}}},
        {"linear": {**linear, "tickets": "github"}},
        {"linear": {**linear, "evidence": "sentinel not base64"}},
        {"linear": {**linear, "consumer": {**linear["consumer"], "tracker": "sentinel"}}},
        {"linear": {**linear, "consumer": {**linear["consumer"], "repo": OTHER_REPO}}},
        {"linear": {**linear, "consumer": {**linear["consumer"], "repo": MALFORMED_REPO}}},
        {"linear": {**linear, "policy": {**linear["policy"], "max_read_age_seconds": float("nan")}}},
        {"linear": {**linear, "policy": {**linear["policy"], "max_read_age_seconds": 10**400}}},
        {"linear": {key: value for key, value in linear.items() if key != "record"}},
        {"linear": data["github"], "github": linear},
    ):
        release_cli.pair.write_text(json.dumps({**data, **changed}), encoding="utf-8")
        assert release_cli() == (2, "", UNREADABLE), changed

    whole = json.dumps(data)
    for text in (
        "{sentinel", "[" * 100_000, "[]",
        whole.replace('"authorized": true', '"authorized": false, "authorized": true', 1),
    ):
        release_cli.pair.write_text(text, encoding="utf-8")
        assert release_cli() == (2, "", UNREADABLE)
    release_cli.pair.write_text(whole, encoding="utf-8")
    assert release_cli()[0] == 0
    (release_cli.receipts / "github.json").unlink()
    assert release_cli() == (2, "", UNREADABLE)


def test_release_preview_cli_reports_both_sides(release_cli):
    release_cli.write()
    config, findings = load_orch_yml(release_cli.orch)
    assert findings == []
    projects = {project.repo: project for project in config.projects}

    def trusted(own):
        factory, _ = parse_factory_md(release_cli.factories[own.consumer.repo].read_text(encoding="utf-8"))
        return replace(own, project=projects[own.consumer.repo], config=config, factory=factory)

    mismatch = {"source_repo": OTHER_REPO}
    cases = [
        ({}, "ready", "ready"),
        ({"linear": replace(CLI_LINEAR, receipt=replace(
            CLI_LINEAR.receipt, body="Blocked by private-sentinel/upstream#1",
        ))}, "waits (blocker-open)", "ready"),
        ({"github": with_blocker("github", 1)}, "ready", "waits (blocker-open)"),
        ({"linear": replace(CLI_LINEAR, record=replace(CLI_LINEAR.record, **mismatch))},
         "waits (source-mismatch)", "ready"),
        ({"github": with_record("github", **mismatch)}, "ready", "waits (source-mismatch)"),
        ({"linear": with_receipt("linear")}, "waits (disallowed-assignee)", "ready"),
    ]
    for changed, linear_line, github_line in cases:
        sides = {"linear": CLI_LINEAR, "github": GITHUB, **changed}
        release_cli.write(**sides, statuses=BLOCKED_STATUSES)
        code, out, err = release_cli()
        assert (code, err) == (0, "")
        assert out == render_preview(preview(
            trusted(sides["linear"]), trusted(sides["github"]), statuses=BLOCKED_STATUSES,
        ))
        assert out.splitlines()[1:3] == [f"- linear: {linear_line}", f"- github: {github_line}"]
        assert out.endswith("Each tracker is written separately; no cross-service write is atomic.\n")
        private = nested_text(ReleasePair(sides["linear"], sides["github"], BLOCKER))
        private |= {"sentinel", str(release_cli.pair)}
        assert not [
            word for word in private
            if word.strip() and word.lower() not in WORDS_ALSO_IN_FIXED_VOCABULARY and word.lower() in out.lower()
        ]


def test_release_preview_cli_matches_statuses_to_canonical_tickets(release_cli):
    done, still_open = RefStatus(Progress.DONE), RefStatus(Progress.OPEN)
    upstream = Ref("github", "private-sentinel/upstream", "1")
    mixed = replace(upstream, repo="Private-Sentinel/Upstream")
    related = replace(CLI_LINEAR, receipt=replace(CLI_LINEAR.receipt, blocked_by=(("TEAM-8", "started"),)))
    relation = Ref("linear", LINEAR_REPO, "TEAM-8")

    for sides, ref, waiting in (
        ({"github": with_blocker("github", 1)}, upstream, 2),
        ({"github": with_blocker("github", 1)}, mixed, 2),
        ({"linear": related}, relation, 1),
        ({"linear": related}, replace(relation, repo=LINEAR_REPO.upper()), 1),
        ({"linear": related}, replace(relation, repo=BLOCKER.repo), 1),
    ):
        for status, shown in ((still_open, "waits (blocker-open)"), (done, "ready")):
            release_cli.write(**sides, statuses={**STATUSES, ref: status})
            code, out, err = release_cli()
            assert (code, err) == (0, "")
            lines = out.splitlines()
            assert lines[waiting].endswith(f": {shown}") and lines[3 - waiting].endswith(": ready"), ref

    ready = render_preview(preview())
    mixed_blocker = replace(BLOCKER, repo=BLOCKER.repo.upper())
    for blocker, statuses in ((mixed_blocker, STATUSES), (BLOCKER, {mixed_blocker: still_open})):
        release_cli.write(blocker=asdict(blocker), statuses=statuses)
        assert release_cli() == (0, ready, "")
    release_cli.write(statuses={**STATUSES, relation: still_open, replace(relation, repo=GITHUB_REPO): still_open})
    assert release_cli() == (0, ready, "")

    for rows in (
        {upstream: done, mixed: still_open},
        {upstream: done, mixed: done},
        {relation: done, replace(relation, repo=GITHUB_REPO): still_open},
        {replace(upstream, key="01"): still_open},
        {replace(upstream, key="1 "): still_open},
        {replace(upstream, repo=MALFORMED_REPO): still_open},
        {replace(relation, key="team-8"): still_open},
    ):
        release_cli.write(github=with_blocker("github", 1), statuses={**STATUSES, **rows})
        assert release_cli() == (2, "", UNREADABLE), rows

    release_cli.write(blocker=asdict(replace(BLOCKER, key=BLOCKER.key.lower())))
    assert release_cli() == (2, "", UNREADABLE)
    lower = replace(related, receipt=replace(related.receipt, blocked_by=(("team-8", "started"),)))
    release_cli.write(linear=lower, statuses={**STATUSES, relation: still_open})
    assert release_cli() == (2, "", UNREADABLE)


@pytest.mark.parametrize("related", ["linear", "github"])
@pytest.mark.parametrize("filed", [BLOCKER.repo, LINEAR_REPO, GITHUB_REPO])
def test_release_preview_cli_relation_on_one_side_never_changes_the_other(release_cli, related, filed):
    blocker = replace(BLOCKER, repo=filed)
    policy = replace(POLICY, dependency=blocker)
    pinned = {"linear": replace(CLI_LINEAR, policy=policy), "github": replace(GITHUB, policy=policy)}
    own = pinned[related]
    named = {**pinned, related: replace(own, receipt=replace(own.receipt, blocked_by=((BLOCKER.key, "started"),)))}
    for statuses, shown in (
        (STATUSES, "ready"),
        ({BLOCKER: RefStatus(Progress.UNFINISHED)}, "waits (blocker-closed)"),
        ({}, "waits (blocker-unreadable)"),
    ):
        for sides in (pinned, named):
            release_cli.write(**sides, blocker=asdict(blocker), statuses=statuses)
            code, out, err = release_cli()
            assert (code, err) == (0, "")
            assert out.splitlines()[1:3] == [f"- linear: {shown}", f"- github: {shown}"]

    def relation(side, **changes):
        return replace(side, receipt=replace(side.receipt, blocked_by=(("TEAM-8", "started"),), **changes))

    misfiled = relation(own, repo=(GITHUB_REPO if related == "linear" else LINEAR_REPO))
    lines = []
    for across in (pinned, {tracker: relation(side) for tracker, side in pinned.items()}):
        release_cli.write(**{**across, related: misfiled}, blocker=asdict(blocker), statuses={
            **STATUSES, Ref("linear", OTHER_REPO, "TEAM-8"): RefStatus(Progress.OPEN),
        })
        code, out, err = release_cli()
        assert (code, err) == (0, "")
        lines.append(out.splitlines()[1 if related == "linear" else 2])
    assert lines == [f"- {related}: waits (blocker-open, repo-mismatch)"] * 2


def test_release_preview_cli_takes_native_rules_from_each_sides_factory_md(release_cli):
    ready = render_preview(preview())
    backlog = with_receipt("github", labels=("factory:ready", DEFAULT_BACKLOG_LABEL))
    renamed = "mode: hardening\nfollow_up: {backlog_label: later-sentinel}\n"
    for github, extra, shown in (
        (backlog, "", "ready"),
        (backlog, "mode: bootstrap\n", "waits (in-backlog)"),
        (backlog, renamed, "ready"),
        (with_receipt("github", labels=("factory:ready", "later-sentinel")), renamed, "waits (in-backlog)"),
    ):
        release_cli.write(github=github)
        release_cli.factories[GITHUB_REPO].write_text(
            FACTORY_MD.replace("skills: []\n", f"skills: []\n{extra}"), encoding="utf-8",
        )
        code, out, err = release_cli()
        assert (code, err) == (0, "")
        assert out.splitlines()[1:3] == ["- linear: ready", f"- github: {shown}"]

    release_cli.write()
    release_cli.factories[GITHUB_REPO].write_text(
        FACTORY_MD.replace("tickets: github", "tickets: linear"), encoding="utf-8",
    )
    assert release_cli()[1].splitlines()[1:3] == ["- linear: ready", "- github: waits (intake-disabled)"]
    release_cli.factories[GITHUB_REPO].write_text(FACTORY_MD, encoding="utf-8")
    linear, github = (f"{repo}={path}" for repo, path in release_cli.factories.items())
    assert release_cli(named=[linear, github.replace(GITHUB_REPO, GITHUB_REPO.upper())]) == (0, ready, "")


def test_release_preview_cli_refuses_a_factory_md_the_feeder_would_not_use(release_cli):
    release_cli.write()
    linear, github = (f"{repo}={path}" for repo, path in release_cli.factories.items())
    for named in (
        [linear], [github], [linear, github, github], [linear, str(release_cli.factories[GITHUB_REPO])],
        [linear, f"{MALFORMED_REPO}=x"], [linear, f"{GITHUB_REPO}="], [linear, f"{GITHUB_REPO}=missing-sentinel.md"],
    ):
        assert release_cli(named=named) == (2, "", UNREADABLE), named

    path = release_cli.factories[GITHUB_REPO]
    for text in (
        FACTORY_MD.replace(FACTORY.base_branch, "other-base"),
        FACTORY_MD.replace("ship: handoff\n", ""),
        FACTORY_MD.replace("skills: []\n", "skills: []\nmin_factory_version: \"9999.0\"\n"),
        "no front matter",
    ):
        path.write_text(text, encoding="utf-8")
        assert release_cli() == (2, "", UNREADABLE), text

    path.write_text(FACTORY_MD, encoding="utf-8")
    assert release_cli()[0] == 0
    orch = release_cli.orch.read_text(encoding="utf-8")
    release_cli.orch.write_text(orch.replace(f"    factory_ref: {FACTORY.base_branch}\n", ""), encoding="utf-8")
    assert release_cli() == (2, "", UNREADABLE)


class FakePort(RecordingPort):
    error = None

    def submit(self, request):
        super().submit(request)
        if self.error is not None:
            raise self.error


class FakeLedger:
    def __init__(self):
        self.entries, self.fail_next = {}, []

    def _maybe_fail(self, call):
        if call in self.fail_next:
            self.fail_next.remove(call)
            raise LedgerError("private-sentinel")

    def get(self, key):
        self._maybe_fail("get")
        return self.entries.get(key)

    def put(self, entry):
        self._maybe_fail(entry.state)
        self.entries[entry.key] = entry


class FakeNative:
    def __init__(self):
        self.states, self.error = {}, None

    def read(self, request):
        if self.error is not None:
            raise self.error
        return self.states.get(request, "unknown")


class Watched:
    def __init__(self, target, touched):
        self._target, self._touched = target, touched

    def __getattr__(self, name):
        self._touched.add(name)
        return getattr(self._target, name)


PRIVATE_WORDS = {
    word.lower() for word in nested_text(ReleasePair(LINEAR, GITHUB, BLOCKER)) | {"sentinel", "c" * 40}
    if len(word.strip()) > 2 and word.lower() not in WORDS_ALSO_IN_FIXED_VOCABULARY
}


class Desk:
    touched, submitted = set(), set()

    def __init__(self):
        self.port, self.ledger, self.native = FakePort(), FakeLedger(), FakeNative()

    def submit(self, tracker, action="open_draft_pr", *, shown=None, **sides):
        return self._run(
            submit_side, tracker, action, sides, preview=shown or preview(**sides),
            port=Watched(self.port, self.touched),
        )

    def reconcile(self, tracker, action="open_draft_pr", **sides):
        before = list(self.port.requests)
        result = self._run(reconcile_side, tracker, action, sides)
        assert self.port.requests == before
        return result

    def _run(self, call, tracker, action, sides, **options):
        fresh = ReleasePair(**{**SIDES, **sides}, blocker=BLOCKER, authorized=True)
        result = call(
            fresh, tracker, action, statuses=STATUSES, now=NOW, ledger=Watched(self.ledger, self.touched),
            native=Watched(self.native, self.touched), **options,
        )
        self.submitted.update(request.action for request in self.port.requests)
        assert (result.tracker, result.action) == (tracker, action)
        assert result.operator_required is (result.decision in ("suppress_ambiguous", "needs_operator"))
        for surface in (repr(result), *map(repr, self.ledger.entries.values())):
            private = PRIVATE_WORDS | {entry.fingerprint for entry in self.ledger.entries.values()}
            assert not [word for word in private if word in surface.lower()]
        return result

    def entry(self, tracker, action="open_draft_pr"):
        return self.ledger.entries.get(f"{side_consumer_id(SIDES[tracker].consumer)}:{action}")


def native_request(tracker, action="open_draft_pr"):
    return APPLIED[tracker][1][ACTIONS.index(action)]


def test_duplicate_request_suppressed():
    for tracker, action in product(SIDES, ACTIONS):
        desk = Desk()
        assert [desk.submit(tracker, action).decision for _ in range(3)] == [
            "applied", "suppress_duplicate", "suppress_duplicate",
        ]
        assert desk.reconcile(tracker, action).decision == "suppress_duplicate"
        assert desk.port.requests == [native_request(tracker, action)]
        assert list(desk.ledger.entries.values()) == [desk.entry(tracker, action)]
        assert desk.entry(tracker, action).state == "acknowledged"
        assert desk.submit(OTHER[tracker], action).decision == "applied"


def test_partial_success_keeps_done_side_and_retries_other():
    for finished, failed in OTHER.items():
        desk = Desk()
        assert desk.submit(finished).decision == "applied"
        kept = desk.entry(finished)
        desk.port.error = TimeoutError("private-sentinel")
        assert desk.submit(failed).decision == "suppress_ambiguous"
        assert desk.entry(failed).state == "intended"
        desk.port.error = None

        desk.native.states[native_request(failed)] = "absent"
        assert desk.submit(finished).decision == "suppress_duplicate"
        assert desk.reconcile(failed).decision == "allow_submit"
        assert desk.submit(failed).decision == "applied"
        assert desk.submit(failed).decision == "suppress_duplicate"
        assert desk.port.requests == [native_request(finished), *[native_request(failed)] * 2]
        assert desk.entry(finished) == kept
        assert desk.entry(failed).state == "acknowledged"


def test_missed_event_reconciles_from_native_read():
    for tracker in SIDES:
        desk = Desk()
        desk.ledger.fail_next = ["acknowledged"]
        assert desk.submit(tracker).decision == "suppress_ambiguous"
        assert desk.entry(tracker).state == "intended"

        desk.native.states[native_request(tracker)] = "present"
        desk.ledger.fail_next = ["acknowledged"]
        assert desk.reconcile(tracker).decision == "suppress_ambiguous"
        assert desk.reconcile(tracker).decision == "acknowledged"
        assert desk.entry(tracker).state == "acknowledged"
        assert desk.reconcile(tracker).decision == desk.submit(tracker).decision == "suppress_duplicate"
        assert desk.port.requests == [native_request(tracker)]


def test_lost_ack_unknown_native_state_suppresses_and_needs_operator():
    for tracker in SIDES:
        desk = Desk()
        desk.port.error = TimeoutError("private-sentinel")
        assert desk.submit(tracker).operator_required
        desk.port.error = None
        for error, state in ((None, "unknown"), (None, "state-sentinel"), (OSError("private-sentinel"), "absent")):
            desk.native.error, desk.native.states[native_request(tracker)] = error, state
            for call in (desk.submit, desk.reconcile):
                assert call(tracker).decision == "suppress_ambiguous"
        assert desk.entry(tracker).state == "intended"
        assert desk.port.requests == [native_request(tracker)]

        unread = Desk()
        unread.ledger.fail_next = ["get", "get"]
        assert unread.submit(tracker).decision == unread.reconcile(tracker).decision == "suppress_ambiguous"
        assert unread.port.requests == []


def test_changed_pin_is_drift_needing_operator():
    for tracker, own in SIDES.items():
        changed = {tracker: replace(own, policy=replace(POLICY, expected_source_sha="c" * 40))}
        for state in ("acknowledged", "intended"):
            desk = Desk()
            desk.ledger.fail_next = ["acknowledged"] if state == "intended" else []
            desk.submit(tracker)
            original = desk.entry(tracker)
            assert (original.state, original.fingerprint) == (state, getattr(preview(), tracker).fingerprint)

            for native in ("present", "absent", "unknown"):
                desk.native.states[native_request(tracker)] = native
                for call in (desk.submit, desk.reconcile):
                    result = call(tracker, **changed)
                    assert (result.decision, result.reasons) == (
                        "needs_operator", ("blocker-open", "moved-head", "pin-stale"),
                    )
            assert desk.ledger.entries == {original.key: original}
            assert desk.port.requests == [native_request(tracker)]
            assert desk.submit(OTHER[tracker], **changed).decision == "applied"


def test_changed_side_that_is_ready_again_is_still_drift():
    for tracker in SIDES:
        desk, changed = Desk(), {tracker: with_receipt(tracker, title="changed")}
        desk.submit(tracker)
        result = desk.submit(tracker, **changed)
        assert (result.decision, result.reasons) == ("needs_operator", ())
        assert len(desk.port.requests) == 1


def test_drift_after_one_action_holds_every_action_on_that_side():
    sha = "c" * 40
    repinned = {
        "policy": replace(POLICY, expected_source_sha=sha),
        "dependency_evidence": replace(
            GOOD,
            pull_request=replace(GOOD.pull_request, head_sha=sha),
            reviews=replace(GOOD.reviews, reviews=tuple(replace(r, head_sha=sha) for r in GOOD.reviews.reviews)),
            checks=replace(GOOD.checks, checks=tuple(replace(c, head_sha=sha) for c in GOOD.checks.checks)),
            contract_artifact=replace(GOOD.contract_artifact, head_sha=sha),
        ),
    }
    changes = [(name, replace(with_record(name, source_revision=sha), **repinned)) for name in SIDES]
    changes.append(("linear", with_receipt("linear", branch="sent-11-branch-v2")))
    for (tracker, side), first, state in product(changes, ACTIONS, ("acknowledged", "intended")):
        desk, changed = Desk(), {tracker: side}
        assert getattr(preview(**changed), tracker).status == "ready"
        desk.ledger.fail_next = ["acknowledged"] if state == "intended" else []
        desk.submit(tracker, first)
        original = desk.entry(tracker, first)
        assert original.state == state
        for action, call in product(ACTIONS, (desk.reconcile, desk.submit)):
            assert (action, call(tracker, action, **changed).decision) == (action, "needs_operator")
        assert desk.ledger.entries == {original.key: original}
        assert desk.port.requests == [native_request(tracker, first)]
        assert desk.submit(OTHER[tracker], first, **changed).decision == "applied"


def test_unchanged_side_submits_every_action_in_turn():
    for tracker in SIDES:
        desk = Desk()
        assert [desk.submit(tracker, action).decision for action in ACTIONS] == ["applied"] * len(ACTIONS)
        assert desk.port.requests == APPLIED[tracker][1]


def test_refused_or_unrecorded_intent_never_reaches_the_port():
    for tracker in SIDES:
        desk, changed = Desk(), {tracker: with_record(tracker, source_repo=OTHER_REPO)}
        result = desk.submit(tracker, shown=preview(), **changed)
        assert (result.decision, result.reasons) == ("refused", ("changed-since-preview", "source-mismatch"))
        assert desk.reconcile(tracker, **changed).reasons == ("source-mismatch",)

        desk.ledger.fail_next = ["intended"]
        assert desk.submit(tracker).decision == "suppress_ambiguous"
        assert (desk.port.requests, desk.ledger.entries) == ([], {})


def test_reconcile_refuses_values_outside_its_vocabulary():
    for call in (Desk().submit, Desk().reconcile):
        for tracker, action in (("linear", "merge"), ("blocker", "open_branch"), ("github", None)):
            with pytest.raises(ValueError, match="^intake names a tracker or action outside its vocabulary$"):
                call(tracker, action)


def test_module_has_no_merge_done_or_qa_waiver_path(caplog, capsys):
    names = set()
    for node in ast.walk(ast.parse(inspect.getsource(release_coordination))):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    assert {"submit_side", "_LedgeredPort", "submit", "put"} <= names
    forbidden = ("merge", "close", "done", "waive", "qa", "delete")
    assert not [name for name in names if any(word in name.lower() for word in forbidden)]
    for protocol, methods in ((IntakePort, {"submit"}), (CoordinationLedger, {"get", "put"}), (NativeReader, {"read"})):
        declared = {name for name, value in vars(protocol).items() if inspect.isfunction(value)}
        assert {name for name in declared if not name.startswith("_")} == methods
    assert get_args(IntakeAction) == ("open_branch", "open_draft_pr", "post_brief", "post_go")

    caplog.set_level(logging.DEBUG)
    Desk.touched.clear()
    Desk.submitted.clear()
    for scenario in (
        test_duplicate_request_suppressed, test_partial_success_keeps_done_side_and_retries_other,
        test_missed_event_reconciles_from_native_read,
        test_lost_ack_unknown_native_state_suppresses_and_needs_operator, test_changed_pin_is_drift_needing_operator,
    ):
        scenario()
    assert Desk.touched == {"submit", "get", "put", "read"}
    assert Desk.submitted == set(ACTIONS)
    assert not [word for word in PRIVATE_WORDS if word in caplog.text.lower()]
    assert capsys.readouterr() == ("", "")
