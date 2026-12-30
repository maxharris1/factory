import base64
import json
import logging
import socket
import subprocess
import sys
import time
import traceback
from dataclasses import asdict, fields, replace
from typing import get_args

import pytest

from lib import release_coordination
from lib.artifact_store import scan_public_text
from lib.commands import ops
from lib.contract_packet import (
    VERSIONS, bind_private_record, check_binding, export_packet, generate_synthetic_example, verify_packet,
)
from lib.feeder.template import IntakeIssue
from lib.feeder_gates import Progress, Ref, RefStatus
from lib.orch_yml import Intake, OrchConfig, Project, load_orch_yml
from lib.release_coordination import (
    COORDINATION_REASON_CODES, CoordinationReasonCode, CoordinationRefused, ReleasePair, ReleaseSide, SidePreview,
    TrustedSource, check_side_source, preview_release, render_preview, side_consumer_id, trusted_source,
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


def bind(consumer):
    return bind_private_record(
        PACKET, EVIDENCE, source_repo=PR.repo, source_revision=PR.head_sha, consumer=side_consumer_id(consumer),
    )


def side(consumer, project, receipt):
    return ReleaseSide(
        consumer=consumer, project=project, config=CONFIG, record=bind(consumer), packet_text=PACKET,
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
    ("github", replace(GITHUB, tickets="linear"), ("intake-disabled",)),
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
    yield "tickets", replace(own, tickets="github")
    yield "project.repo", replace(own, project=replace(own.project, repo="org/changed"))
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


APPROVER = "approver-sentinel"
LINEAR_USER_ID = "00000000-0000-4000-8000-000000000011"
ORCH_PROJECTS = f"""\
poll_seconds: 60
projects:
  - repo: {LINEAR_REPO}
    linear_project_id: {LINEAR_PROJECT}
    intake:
      linear_state: Todo
      linear_assignees: {{{LINEAR_PROJECT}: [{LINEAR_USER_ID}]}}
  - repo: {GITHUB_REPO}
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
UNREADABLE = "release preview: pair or receipt fixture is unreadable\n"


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
        for item in fields(own) if item.name not in ("project", "config", "receipt")
        for value in [getattr(own, item.name)]
    }


@pytest.fixture
def release_cli(tmp_path, monkeypatch, capsys):
    orch, pair_path, receipts = tmp_path / "orch.yml", tmp_path / "pair.json", tmp_path / "receipts"
    orch.write_text(ORCH_PROJECTS + ORCH_SETTINGS, encoding="utf-8")
    receipts.mkdir()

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

    def run(actor=APPROVER, pair=pair_path):
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: NOW)
            for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
                patch.setattr(owner, name, lambda *a, **kw: pytest.fail("the preview must stay offline"))
            code = ops.release_preview_command([
                "--actor", actor, "--pair", str(pair), "--receipts", str(receipts), "--orch", str(orch),
            ])
        out, err = capsys.readouterr()
        return code, out, err

    run.write, run.orch, run.pair, run.receipts = write, orch, pair_path, receipts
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
        return replace(own, project=projects[own.consumer.repo], config=config)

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
