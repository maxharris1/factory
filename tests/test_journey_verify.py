import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from lib import eval_parent_cohort, intent_snapshot, journey_assessment, journey_case, journey_challenge, journey_run
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.evidence.scenarios import Scenario
from lib.project_identity import ProjectIdentityRegistry, RepoBinding
from lib.qa_charter import Budget, Intent
from scripts.journey_verify import (
    CONTROL_BASE,
    DEFAULT_ADAPTER_CATALOG,
    LEDGER_VERSION,
    PROTOCOL_VERSION,
    ROOT,
    VERIFIER_ID,
    AdapterCatalog,
    Entry,
    EntryOutcome,
    FileStore,
    LedgerState,
    RegisteredAdapter,
    Selection,
    _map_run_result,
    _write_json_atomic,
    append_ledger,
    apply_batch_as_of,
    default_adapter_catalog,
    dispatch_eligible,
    event_id,
    execute_entry,
    load_batch,
    load_ledger,
    main,
    parse_adapter_bindings,
    resolve_adapter,
    run_batch,
    select,
    validate_out_dir,
    verify_case_record,
    verify_challenge_record,
    verify_intent_record,
)
from scripts.parent_verification_report import Refused, check_output, input_digest
from tests.dashboard_test_support import CHROME, needs_chrome

SUBJECT = journey_case.Subject("Acme/Shop", "a" * 40, "b" * 40)
PROJECTS = ProjectIdentityRegistry.from_bindings((RepoBinding("shop", SUBJECT.repo), RepoBinding("other", "Other/App")))
OUTCOME = "A shopper opens the cart, selects an item and sees its details."


def _make_intent(parent="7001", decisions=()):
    criteria = (Criterion("ac-1", OUTCOME), Criterion("ac-2", "A receipt is stored."))
    evidence = CriteriaEvidence(parent, None, "issue", None, "", criteria, None, ("ac-1",))
    return intent_snapshot.freeze(evidence, exclusions=("Payment",), decisions=decisions, authorities={"owner"})


def _make_case(intent, subject=SUBJECT, project="shop", effect="sees its details", dependencies=()):
    journey = journey_case.Journey(
        intent.requirements[0].id, "a shopper", "opens the cart", "selects an item", effect, dependencies
    )
    return journey_case.freeze_case([journey_case.Node(project, intent)], journey, subject, PROJECTS)


def _make_challenge(criterion="ac-1", write=False):
    scenario = Scenario("qa-1", criterion, "", "The selected details appear.", None, ())
    consequence = "duplicate-write" if write else "stale-view"
    transition = journey_challenge.Transition("select", "select an item", consequence, 1 if write else None)
    intent = Intent(
        scenario, "", frozenset({consequence}), frozenset({"network-fault"}), "local", "write" if write else "read"
    )
    plan = journey_challenge.plan(journey_challenge.Request(intent, [transition], "reset-cart", 1200), Budget(3))
    assert isinstance(plan, journey_challenge.Plan)
    return plan


def _digest(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _verify_case(raw, intent, subject=SUBJECT, project="shop"):
    return verify_case_record(raw, intent=intent, subject=subject, project=project, projects=PROJECTS)


@pytest.mark.parametrize("write", [False, True])
def test_verifiers_round_trip_frozen_records(write):
    decisions = (
        intent_snapshot.Decision("d1", "Which details?", "The item name.", "owner", None),
        intent_snapshot.Decision("d2", "Which details?", "The item price.", "guest", None),
    )
    intent = _make_intent(decisions=decisions)
    case = _make_case(intent, effect="item name")
    frozen = intent_snapshot.to_record(intent)
    for record in (frozen, json.loads(json.dumps(frozen))):
        assert verify_intent_record(record, parent="7001", intent_revision=intent.revision) == intent
    frozen = journey_case.to_record(case)
    for record in (frozen, json.loads(json.dumps(frozen))):
        assert _verify_case(record, intent) == case
    plan = _make_challenge(write=write)
    assert verify_challenge_record(json.loads(journey_challenge.serialize(plan)), case=case, intent=intent) == plan


@pytest.mark.parametrize("version", [2, None, True, 1.0])
def test_refuses_version_mismatch(version):
    intent = _make_intent()
    with pytest.raises(Refused, match="^version-mismatch$"):
        verify_intent_record(
            dict(intent_snapshot.to_record(intent), version=version), parent="7001", intent_revision=intent.revision
        )
    with pytest.raises(Refused, match="^version-mismatch$"):
        _verify_case(dict(journey_case.to_record(_make_case(intent)), version=version), intent)


def test_refuses_tampered_digests():
    intent = _make_intent()
    case = _make_case(intent)
    for edit in ({"revision": "stale"}, {"extra": 1}):
        raw = intent_snapshot.to_record(intent) | edit
        with pytest.raises(Refused, match="^tampered-intent$"):
            verify_intent_record(raw, parent="7001", intent_revision=intent.revision)
    for edit in ({"outcome": "changed"}, {"extra": 1}):
        with pytest.raises(Refused, match="^tampered-case$"):
            _verify_case(journey_case.to_record(case) | edit, intent)
    raw = json.loads(journey_challenge.serialize(_make_challenge()))
    raw["writes"] = "yes"
    with pytest.raises(Refused, match="^tampered-challenge$"):
        verify_challenge_record(raw, case=case, intent=intent)


def test_refuses_outcome_and_id_drift():
    decision = intent_snapshot.Decision("d1", "Which details?", "The name.", "owner", None)
    intent = _make_intent(decisions=(decision,))
    for section, field, value in (
        ("requirements", "outcome", "changed"),
        ("requirements", "id", "req-other"),
        ("decisions", "status", "missing-authority"),
    ):
        raw = intent_snapshot.to_record(intent)
        raw[section][0][field] = value
        with pytest.raises(Refused, match="^tampered-intent$"):
            verify_intent_record(raw, parent="7001", intent_revision=intent.revision)
    case = journey_case.to_record(_make_case(intent))
    case["outcome"] = "changed"
    case["case_id"] = "jc-" + _digest({k: v for k, v in case.items() if k not in ("version", "case_id")})[:24]
    with pytest.raises(Refused, match="^case-binding$"):
        _verify_case(case, intent)


def test_refuses_wrong_parent_revision_subject_and_project():
    intent = _make_intent()
    for parent, revision in (("7002", intent.revision), ("7001", "other")):
        with pytest.raises(Refused, match="^intent-binding$"):
            verify_intent_record(intent_snapshot.to_record(intent), parent=parent, intent_revision=revision)
    case = _make_case(intent)
    raw = journey_case.to_record(case)
    with pytest.raises(Refused, match="^case-binding$"):
        _verify_case(raw, _make_intent("7002"))
    with pytest.raises(Refused, match="^case-binding$"):
        _verify_case(raw, intent, replace(SUBJECT, head="c" * 40))
    foreign = replace(SUBJECT, repo="Other/App")
    with pytest.raises(Refused, match="^case-binding$"):
        _verify_case(journey_case.to_record(_make_case(intent, foreign, "other")), intent, foreign)
    other = ProjectIdentityRegistry.from_bindings([RepoBinding("other", SUBJECT.repo)])
    with pytest.raises(Refused, match="^case-binding$"):
        verify_case_record(raw, intent=intent, subject=SUBJECT, project="shop", projects=other)


def test_challenge_requires_the_same_parent_revision_and_criterion():
    intent = _make_intent()
    case = _make_case(intent)
    revised = _make_intent(decisions=(intent_snapshot.Decision("d1", "Which details?", "The name.", "owner", None),))
    with pytest.raises(Refused, match="^case-binding$"):
        _verify_case(journey_case.to_record(case), revised)
    for snapshot, ac in ((intent, "ac-2"), (_make_intent("7002"), "ac-1"), (revised, "ac-1")):
        raw = json.loads(journey_challenge.serialize(_make_challenge(ac)))
        with pytest.raises(Refused, match="^challenge-binding$"):
            verify_challenge_record(raw, case=case, intent=snapshot)


def test_refuses_malformed_records():
    intent = _make_intent()
    raw = intent_snapshot.to_record(intent)
    for ac in (None, "", "ac-2"):
        raw["requirements"][0]["ac"] = ac
        with pytest.raises(Refused, match="^invalid-intent$"):
            verify_intent_record(raw, parent="7001", intent_revision=intent.revision)
    with pytest.raises(Refused, match="^invalid-case$"):
        _verify_case({"version": journey_case.VERSION}, intent)


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        (None, "writes", 1),
        ("transition", "adds", True),
        ("budget", "arms", 3.0),
        ("budget", "minutes", 10.0),
        ("promise", "passes", None),
    ],
)
def test_refuses_wrong_challenge_types_with_valid_digest(section, key, value):
    intent = _make_intent()
    raw = json.loads(journey_challenge.serialize(_make_challenge(write=True)))
    del raw["digest"]
    target = raw[section] if section else raw
    target[key] = value
    raw["digest"] = _digest(raw)
    with pytest.raises(Refused, match="^invalid-challenge$"):
        verify_challenge_record(raw, case=_make_case(intent), intent=intent)


@pytest.mark.parametrize(
    ("write", "edit"),
    [
        (False, lambda r: r["arms"][0].update(oracle=["always passes"])),
        (False, lambda r: r["pins"].update(order="any")),
        (False, lambda r: r.update(fixtures=["network-fault", "extra"])),
        (False, lambda r: r["budget"].update(minutes=9)),
        (False, lambda r: r.update(writes=True)),
        (False, lambda r: r.update(challenge="hidden-content-bounds")),
        (True, lambda r: r["transition"].update(adds=None)),
    ],
    ids=["oracle", "pins", "fixtures", "minutes", "writes", "wrong-guard", "undeclared-write"],
)
def test_refuses_catalog_forgery_challenges(write, edit):
    intent = _make_intent()
    raw = json.loads(journey_challenge.serialize(_make_challenge(write=write)))
    del raw["digest"]
    edit(raw)
    raw["digest"] = _digest(raw)
    with pytest.raises(Refused, match="^catalog-forgery$"):
        verify_challenge_record(raw, case=_make_case(intent), intent=intent)


EXPORTED = "2026-12-10T00:00:00Z"
CUTOFF = "2026-12-09T00:00:00+00:00"
FUTURE = "2026-12-10T00:00:00.000001Z"


def _batch(*candidates):
    return {
        "schema_version": 1,
        "provenance": {
            "source_kind": "synthetic-fixture", "project_id": "shop", "repo": SUBJECT.repo, "exported_at": EXPORTED,
        },
        "candidates": list(candidates),
    }


def _candidate(**changes):
    intent = _make_intent()
    return {
        "parent": intent.issue_key, "journey": "cart.1", "project": "shop", "repo": "ACME/shop",
        "intent_revision": intent.revision, "implementation": "approved", "scenarios": 1, "required_qa": "pass",
        "base": SUBJECT.base, "head": SUBJECT.head, "builder": "build-1",
        "intent": intent_snapshot.to_record(intent), "case": journey_case.to_record(_make_case(intent)),
        "challenge": json.loads(journey_challenge.serialize(_make_challenge())),
    } | changes


def test_load_batch_validates_cohort_keys_digest_and_held_candidates():
    approved = _candidate()
    held = {k: v for k, v in approved.items() if k not in ("base", "head", "builder", "intent", "case", "challenge")}
    raw = _batch(
        approved, _candidate(implementation="integrated"), dict(held, implementation="pending"),
        dict(held, scenarios=0, intent=None),
    )
    digest = input_digest(raw)
    batch = load_batch(json.dumps(raw, sort_keys=True), project="shop", digest=digest)
    assert batch.input_digest == digest
    assert batch.source_kind == "synthetic-fixture"
    first, integrated, pending, empty = batch.candidates
    assert first.project == batch.project == batch.projects.resolve_project_id(SUBJECT.repo) == "shop"
    assert first.repo == batch.repo == "acme/shop"
    assert first.intent == _make_intent() and first.intent_revision == first.intent.revision
    assert first.case == _make_case(first.intent) and first.challenge == _make_challenge()
    assert integrated == replace(first, implementation="integrated")
    assert pending.implementation == "pending" and pending.case is None
    assert empty.scenarios == 0 and empty.challenge is None
    row = dict(
        parent=first.parent, journey=first.journey, project=first.project, created_at=CUTOFF,
        route="factory", original=True, user_facing=True, challenge=False,
    )
    register = eval_parent_cohort.parse_register(dict(schema_version=1, project=batch.project, rows=[row]))
    assert (register.rows[0].parent, register.rows[0].journey) == ("7001", "cart.1")
    approved["required_qa"] = "fail"
    with pytest.raises(Refused, match="^digest-mismatch$"):
        load_batch(json.dumps(raw), digest=digest)


@pytest.mark.parametrize(("text", "reason"), [
    ('{"a":{"b":0,"b":1}}', "duplicate-field"),
    ("NaN", "invalid-export"), ("Infinity", "invalid-export"), ("1e999", "invalid-export"),
    ("{", "invalid-batch"), ("[]", "invalid-batch"), ("[" * 2000 + "]" * 2000, "invalid-batch"),
])
def test_load_batch_requires_strict_json(text, reason):
    with pytest.raises(Refused, match=f"^{reason}$"):
        load_batch(text)


def test_load_batch_checks_envelope_and_timestamps():
    raw = _batch()
    source = raw["provenance"]
    for version in (True, 1.0, 2):
        with pytest.raises(Refused, match="^schema-version$"):
            load_batch(json.dumps(dict(raw, schema_version=version)))
    for bad in ({}, dict(raw, extra=1), dict(raw, provenance={}), _batch(None), dict(raw, candidates={})):
        with pytest.raises(Refused, match="^invalid-batch$"):
            load_batch(json.dumps(bad))
    for edit in ({"source_kind": "live"}, {"repo": "shop"}, {"project_id": "Shop"}, {"extra": 1}):
        with pytest.raises(Refused, match="^invalid-batch$"):
            load_batch(json.dumps(dict(raw, provenance=source | edit)))
    for stamp in (None, "2026-02-30T00:00:00Z", "2026-12-09T00:00:00+01:00", "2026-12-09T00:00:00.0000001Z"):
        with pytest.raises(Refused, match="^invalid-timestamp$"):
            load_batch(json.dumps(_batch(_candidate(created_at=stamp))))
    with pytest.raises(Refused, match="^invalid-timestamp$"):
        load_batch(json.dumps(_batch({"nested": [{"other_at": None}]})))


@pytest.mark.parametrize("edit", [
    {"parent": 1}, {"journey": "7001"}, {"journey": "j" * 65}, {"intent_revision": "bad id"},
    {"implementation": "done"}, {"scenarios": True}, {"scenarios": -1}, {"required_qa": " "},
    {"builder": " build"}, {"extra": 1}, {"base": SUBJECT.head}, {"head": "short"},
    {"implementation": "pending", "base": None}, {"scenarios": 0, "intent": None},
    {"implementation": "pending", "case": None}, {"implementation": "pending", "base": None, "head": None},
])
def test_load_batch_refuses_invalid_candidate(edit):
    with pytest.raises(Refused, match="^invalid-batch$"):
        load_batch(json.dumps(_batch(_candidate(**edit))))


def test_load_batch_requires_complete_approved_candidates():
    raw = _candidate()
    for missing in raw:
        with pytest.raises(Refused, match="^invalid-batch$"):
            load_batch(json.dumps(_batch({k: v for k, v in raw.items() if k != missing})))


def test_apply_batch_as_of_filters_after_validation_and_keeps_digest():
    later = _candidate(observed_at=FUTURE)
    raw = _batch(
        _candidate(created_at=CUTOFF, merged_at=EXPORTED), _candidate(created_at=EXPORTED),
        _candidate(observed_at=EXPORTED), later,
    )
    full = load_batch(json.dumps(raw))
    assert full.as_of == full.exported_at == EXPORTED and full.as_of_excluded == 1
    assert len(full.candidates) == 3 and full.candidates[0].merged_at == EXPORTED
    earlier = apply_batch_as_of(full, CUTOFF)
    direct = load_batch(json.dumps(raw), as_of=CUTOFF, digest=full.input_digest)
    assert earlier.as_of == CUTOFF and earlier.as_of_excluded == direct.as_of_excluded == 4
    assert earlier.candidates == direct.candidates == (replace(full.candidates[0], merged_at=None),)
    assert earlier.input_digest == direct.input_digest == input_digest(raw)
    assert apply_batch_as_of(earlier, CUTOFF) == earlier
    for cutoff, reason in ((EXPORTED, "as-of-after-cutoff"), (FUTURE, "as-of-after-export"), ("", "invalid-timestamp")):
        with pytest.raises(Refused, match=f"^{reason}$"):
            apply_batch_as_of(earlier, cutoff)
    later["case"]["outcome"] = "changed"
    with pytest.raises(Refused, match="^tampered-case$"):
        load_batch(json.dumps(raw))
    later["prompt"] = "hidden"
    with pytest.raises(Refused, match="^forbidden-field$"):
        load_batch(json.dumps(raw), as_of=CUTOFF)


def test_hygiene_permits_only_journey_case_actor():
    candidate = _candidate()
    actor = candidate["case"]["actor"]
    assert load_batch(json.dumps(_batch(candidate))).candidates[0].case.actor.text == actor["text"]
    for bad in (
        dict(candidate, actor=actor), _candidate(intent={"decisions": [{"author": "owner"}]}),
        _candidate(case={"Actor": actor}), _candidate(case={"actor": "shopper"}),
        _candidate(case={"actor": dict(actor, extra="value")}), _candidate(case={"actor": dict(actor, text=1)}),
        _candidate(case={"nested": {"actor": actor}}), _candidate(challenge={"case": {"actor": actor}}),
    ):
        with pytest.raises(Refused, match="^forbidden-field$"):
            load_batch(json.dumps(_batch(bad)))
    unsafe = "https://example.invalid/private"
    for bad in (
        _candidate(api_key="placeholder"), {unsafe: 0}, _candidate(intent={"exclusions": [unsafe]}),
        _candidate(journey="a" * 65),
        _candidate(case={"actor": dict(actor, text=unsafe)}), _candidate(case={"actor": dict(actor, source=unsafe)}),
    ):
        with pytest.raises(Refused, match="^unsafe-input$"):
            load_batch(json.dumps(_batch(bad)))


def test_load_batch_refuses_candidate_selected_adapters():
    for raw in (
        dict(_batch(), adapter="local"), _batch(_candidate(selected_adapter="local")),
        _batch(_candidate(challenge={"arms": [{"browser_Adapter_name": "local"}]})),
    ):
        with pytest.raises(Refused, match="^candidate-selected-adapter$"):
            load_batch(json.dumps(raw))


def test_load_batch_refuses_mixed_projects_before_hygiene():
    with pytest.raises(Refused, match="^project-mismatch$"):
        load_batch(json.dumps(_batch(_candidate(prompt="hidden"))), project="other")
    for edit in (
        {"project": "other"}, {"repo": "Other/App"}, {"repo": None}, {"case": {"project": "other"}},
        {"case": {"subject": {"repo": "Other/App"}}}, {"intent": {"project_id": "other"}},
    ):
        with pytest.raises(Refused, match="^project-mismatch$"):
            load_batch(json.dumps(_batch(_candidate(**edit))))


@pytest.mark.parametrize("implementation", ["integrated", "pending"])
def test_load_batch_verifies_even_held_records(implementation):
    for record, key in (("intent", "revision"), ("case", "case_id"), ("challenge", "digest")):
        candidate = _candidate(implementation=implementation)
        candidate[record][key] = "changed"
        with pytest.raises(Refused, match=f"^tampered-{record}$"):
            load_batch(json.dumps(_batch(candidate)))
    challenge = _candidate()["challenge"]
    del challenge["digest"]
    challenge["arms"][0]["oracle"] = ["always passes"]
    challenge["digest"] = _digest(challenge)
    with pytest.raises(Refused, match="^catalog-forgery$"):
        load_batch(json.dumps(_batch(_candidate(implementation=implementation, challenge=challenge))))


@pytest.fixture
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(sqlite3, "connect", blocked)


def test_load_batch_runs_offline(offline):
    raw = _batch(_candidate())
    raw["provenance"]["source_kind"] = "redacted-tracker-export"
    batch = load_batch(json.dumps(raw))
    assert apply_batch_as_of(batch, CUTOFF).candidates == batch.candidates


def _verified_candidate(
    *,
    parent="7001",
    journey="cart.1",
    project="shop",
    repo="ACME/shop",
    subject=SUBJECT,
    exclusions=("Payment",),
    dependencies=(),
    write=False,
    **changes,
):
    criteria = (Criterion("ac-1", OUTCOME), Criterion("ac-2", "A receipt is stored."))
    evidence = CriteriaEvidence(parent, None, "issue", None, "", criteria, None, ("ac-1",))
    intent = intent_snapshot.freeze(evidence, exclusions=exclusions, decisions=(), authorities={"owner"})
    case = _make_case(intent, subject=subject, project=project, dependencies=dependencies)
    challenge = _make_challenge(write=write)
    return {
        "parent": intent.issue_key, "journey": journey, "project": project, "repo": repo,
        "intent_revision": intent.revision, "implementation": "approved", "scenarios": 1, "required_qa": "pass",
        "base": subject.base, "head": subject.head, "builder": "build-1",
        "intent": intent_snapshot.to_record(intent), "case": journey_case.to_record(case),
        "challenge": json.loads(journey_challenge.serialize(challenge)),
    } | changes


def _held_candidate(**changes):
    drop = {"base", "head", "builder", "intent", "case", "challenge"}
    return {k: v for k, v in _candidate().items() if k not in drop} | changes


def test_frozen_batch_selects_eligible_and_preserves_held_work(tmp_path, offline, capsys):
    raw = _batch(
        _verified_candidate(journey="cart.1", implementation="approved", required_qa="never-ran"),
        _verified_candidate(
            parent="7002", journey="checkout.1", implementation="integrated", merged_at=CUTOFF, required_qa="pass",
        ),
        _held_candidate(journey="cart.empty", implementation="approved", scenarios=0, required_qa="not-required"),
        _verified_candidate(journey="cart.2", implementation="approved", required_qa="lane-unavailable"),
        _verified_candidate(
            journey="cart.3", implementation="integrated", merged_at=EXPORTED, required_qa="queued",
        ),
        _held_candidate(journey="cart.pending", implementation="pending", scenarios=1, required_qa="pending"),
    )
    batch_file = tmp_path / "batch.json"
    batch_text = json.dumps(raw, sort_keys=True)
    batch_file.write_text(batch_text, encoding="utf-8")

    batch = load_batch(batch_text)
    selection = select(batch)
    assert isinstance(selection, Selection)
    assert selection.reconciled
    assert selection.protocol_version == PROTOCOL_VERSION
    assert selection.counts == {"total": 6, "eligible": 4, "held": 2, "duplicate": 0}
    assert all(isinstance(entry, Entry) for entry in selection.entries)

    assert [(e.candidate.journey, e.status, e.reason, e.required_qa) for e in selection.entries] == [
        ("cart.1", "eligible", None, "never-ran"),
        ("checkout.1", "eligible", None, "pass"),
        ("cart.empty", "held", "no-scenarios", "not-required"),
        ("cart.2", "eligible", None, "lane-unavailable"),
        ("cart.3", "eligible", None, "queued"),
        ("cart.pending", "held", "pending-implementation", "pending"),
    ]
    for entry in selection.entries:
        if entry.status == "eligible":
            assert entry.protocol is not None and entry.protocol.startswith(f"{PROTOCOL_VERSION}:")
            assert entry.event_id is not None
            assert re.fullmatch(r"[0-9a-f]{16}(?::[0-9a-f]{16}){3}", entry.event_id)
        else:
            assert entry.protocol is None and entry.event_id is None

    executed = []

    def runner(entry: Entry) -> str:
        executed.append((entry.candidate.journey, entry.required_qa))
        return f"ran:{entry.candidate.journey}"

    outcomes = dispatch_eligible(selection, runner)
    assert executed == [
        ("cart.1", "never-ran"),
        ("checkout.1", "pass"),
        ("cart.2", "lane-unavailable"),
        ("cart.3", "queued"),
    ]
    assert [(entry.candidate.journey, result) for entry, result in outcomes] == [
        ("cart.1", "ran:cart.1"),
        ("checkout.1", "ran:checkout.1"),
        ("cart.empty", None),
        ("cart.2", "ran:cart.2"),
        ("cart.3", "ran:cart.3"),
        ("cart.pending", None),
    ]

    assert main(["select", "--batch", str(batch_file)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    assert not re.search(r"[0-9a-f]{32,}", captured.out)
    payload = json.loads(captured.out)
    assert payload["provenance"] == {
        "as_of": EXPORTED,
        "as_of_excluded": 0,
        "exported_at": EXPORTED,
        "input_digest": batch.input_digest,
        "mode": "offline-read-only",
        "project_id": "shop",
        "protocol_version": PROTOCOL_VERSION,
        "repo": "acme/shop",
        "source_kind": "synthetic-fixture",
    }
    assert payload["counts"] == {"total": 6, "eligible": 4, "held": 2, "duplicate": 0}
    assert len(payload["entries"]) == 6
    assert payload["entries"][0]["base"] == "aaaaaaaa:aaaaaaaa:aaaaaaaa:aaaaaaaa:aaaaaaaa"
    assert payload["entries"][0]["head"] == "bbbbbbbb:bbbbbbbb:bbbbbbbb:bbbbbbbb:bbbbbbbb"
    assert payload["entries"][1]["merged_at"] == CUTOFF
    assert payload["entries"][2]["base"] is None and payload["entries"][2]["head"] is None
    assert payload["entries"][4]["merged_at"] == EXPORTED and payload["entries"][4]["required_qa"] == "queued"
    assert payload["entries"][5]["status"] == "held" and payload["entries"][5]["reason"] == "pending-implementation"


def test_duplicate_events_are_suppressed_by_project_parent_intent_journey_head_protocol():
    base = _verified_candidate(implementation="approved", required_qa="never-ran")
    exact_repeat = _verified_candidate(implementation="approved", required_qa="never-ran")
    metadata_repeat = _verified_candidate(
        implementation="integrated", merged_at=EXPORTED, required_qa="queued", builder="build-2",
    )

    dup_selection = select(load_batch(json.dumps(_batch(base, exact_repeat, metadata_repeat))))
    assert dup_selection.reconciled
    assert dup_selection.counts == {"total": 3, "eligible": 1, "held": 0, "duplicate": 2}
    first, second, third = dup_selection.entries
    assert first.status == "eligible" and first.reason is None and first.required_qa == "never-ran"
    assert second.status == "duplicate" and second.reason == "duplicate-event" and second.required_qa == "never-ran"
    assert third.status == "duplicate" and third.reason == "duplicate-event" and third.required_qa == "queued"
    assert first.event_id == second.event_id == third.event_id
    assert first.event_id == event_id(
        first.candidate.project,
        first.candidate.parent,
        first.candidate.intent_revision,
        first.candidate.journey,
        first.candidate.head,
        first.protocol,
    )

    ran = []
    outcomes = dispatch_eligible(dup_selection, lambda entry: ran.append(entry.event_id) or entry.event_id)
    assert ran == [first.event_id]
    assert [res for _, res in outcomes] == [first.event_id, None, None]

    diff_parent = _verified_candidate(parent="7002")
    diff_intent = _verified_candidate(exclusions=("Payment", "Billing"))
    diff_journey = _verified_candidate(journey="cart.2")
    diff_head = _verified_candidate(subject=replace(SUBJECT, head="c" * 40))
    diff_plan = _verified_candidate(write=True)
    assert diff_parent["intent_revision"] == base["intent_revision"]
    assert diff_intent["intent_revision"] != base["intent_revision"]

    variants_selection = select(
        load_batch(json.dumps(_batch(base, diff_parent, diff_intent, diff_journey, diff_head, diff_plan)))
    )
    assert variants_selection.reconciled
    assert variants_selection.counts == {"total": 6, "eligible": 6, "held": 0, "duplicate": 0}
    variant_ids = [entry.event_id for entry in variants_selection.entries]
    assert len(set(variant_ids)) == 6
    executed = []
    dispatch_eligible(variants_selection, lambda entry: executed.append(entry.event_id))
    assert executed == variant_ids

    other_version = select(load_batch(json.dumps(_batch(base))), protocol_version="journey-verify/2")
    assert other_version.entries[0].protocol != first.protocol
    assert other_version.entries[0].event_id != first.event_id

    other_subject = replace(SUBJECT, repo="Other/App")
    other_candidate = _verified_candidate(project="other", repo="Other/App", subject=other_subject)
    other_batch = {
        "schema_version": 1,
        "provenance": {
            "source_kind": "synthetic-fixture", "project_id": "other", "repo": "Other/App", "exported_at": EXPORTED,
        },
        "candidates": [other_candidate],
    }
    other_project = select(load_batch(json.dumps(other_batch)))
    assert other_project.entries[0].protocol == first.protocol
    assert other_project.entries[0].event_id != first.event_id


def test_select_cli_options_and_refusals(tmp_path, capsys):
    raw = _batch(
        _verified_candidate(created_at=CUTOFF, merged_at=EXPORTED, implementation="integrated", required_qa="queued"),
        _verified_candidate(created_at=EXPORTED, journey="cart.2"),
    )
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")
    digest = input_digest(raw)

    assert main([
        "select", "--batch", str(batch_file), "--project", "shop", "--as-of", CUTOFF, "--digest", digest,
    ]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    payload = json.loads(captured.out)
    assert payload["provenance"]["as_of"] == CUTOFF
    assert payload["provenance"]["as_of_excluded"] == 2
    assert payload["provenance"]["input_digest"] == digest
    assert payload["counts"] == {"total": 1, "eligible": 1, "held": 0, "duplicate": 0}
    assert payload["entries"][0]["merged_at"] is None

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "journey_verify.py"
    proc = subprocess.run(
        [sys.executable, str(script_path), "select", "--batch", str(batch_file)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["counts"] == {"total": 2, "eligible": 2, "held": 0, "duplicate": 0}

    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe")
    for path in (tmp_path / "missing.json", bad_utf8):
        assert main(["select", "--batch", str(path)]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.strip() == "refused: unreadable"

    assert main(["select", "--batch", str(batch_file), "--project", "other"]) == 2
    assert capsys.readouterr().err.strip() == "refused: project-mismatch"

    assert main(["select", "--batch", str(batch_file), "--digest", "0" * 16]) == 2
    assert capsys.readouterr().err.strip() == "refused: digest-mismatch"

    loaded = load_batch(json.dumps(raw))
    for bad_protocol in ("", " ", "journey-verify/1 ", "journey verify/1", "https://example.invalid/v1", "a" * 32):
        with pytest.raises(Refused, match="^invalid-protocol$"):
            select(loaded, protocol_version=bad_protocol)

    for bad_candidate in (
        replace(loaded.candidates[0], base=None),
        replace(loaded.candidates[0], head=None),
        replace(loaded.candidates[0], challenge=None),
        replace(loaded.candidates[0], head="not-hex"),
    ):
        with pytest.raises(Refused, match="^invalid-batch$"):
            select(replace(loaded, candidates=(bad_candidate,)))


class _FakeAdapter:
    def __init__(self, name: str, *, isolated: bool = True, effects: frozenset[str] = frozenset({"read"})):
        self.name = name
        self.isolated = isolated
        self.effects = effects

    def open(self, target, fixtures, brief):
        raise AssertionError("adapter should not open during catalog resolution")


def test_adapter_catalog_refuses_foreign_unknown_and_never_falls_back():
    assert VERIFIER_ID == "journey-verify"
    assert DEFAULT_ADAPTER_CATALOG.names == ("browser-control",)
    binding = {"journey-control": "browser-control"}
    control = resolve_adapter("journey-control", binding, DEFAULT_ADAPTER_CATALOG)
    assert control.permitted == frozenset({"chromium"})
    assert control.adapter.isolated and control.adapter.effects == frozenset({"read"})
    assert resolve_adapter("journey-control", {}, DEFAULT_ADAPTER_CATALOG) is None
    assert resolve_adapter("shop", {}, DEFAULT_ADAPTER_CATALOG) is None
    with pytest.raises(Refused, match="^foreign-adapter$"):
        resolve_adapter("shop", {"shop": "browser-control"}, DEFAULT_ADAPTER_CATALOG)

    shop = RegisteredAdapter("shop", _FakeAdapter("shop-local"), frozenset({"loopback"}))
    other = RegisteredAdapter("other", _FakeAdapter("other-local"))
    catalog = AdapterCatalog.from_adapters((shop, other))
    assert len(catalog) == 2 and catalog.names == ("other-local", "shop-local")
    assert "shop-local" in catalog and catalog.get("shop-local") == shop and catalog.get("missing") is None

    for bad_project, bad_name, bad_permitted in (
        ("Shop", "ok", frozenset()),
        ("shop", "", frozenset()),
        ("shop", " bad", frozenset()),
        ("shop", "a b", frozenset()),
        ("shop", "a=b", frozenset()),
        ("shop", "https://example.invalid/a", frozenset()),
        ("shop", "ok", {"loopback"}),
        ("shop", "ok", frozenset({" "})),
    ):
        with pytest.raises(ValueError):
            RegisteredAdapter(bad_project, _FakeAdapter(bad_name), bad_permitted)
    with pytest.raises(ValueError):
        AdapterCatalog.from_adapters((shop, RegisteredAdapter("other", _FakeAdapter("shop-local"))))

    assert parse_adapter_bindings(None) == {}
    assert parse_adapter_bindings([]) == {}
    bindings = parse_adapter_bindings(["shop=shop-local", "other=other-local"])
    assert bindings == {"shop": "shop-local", "other": "other-local"}
    assert resolve_adapter("shop", bindings, catalog) == shop
    assert resolve_adapter("other", bindings, catalog) == other

    assert resolve_adapter("shop", {}, catalog) is None
    assert resolve_adapter("shop", {"other": "other-local"}, catalog) is None

    for bad_specs in (
        "shop=shop-local",
        [123],
        ["shop"],
        ["shop=a=b"],
        ["shop="],
        ["=shop-local"],
        ["Shop=shop-local"],
        ["shop=shop local"],
        ["shop=https://example.invalid/a"],
        ["shop=" + "a" * 32],
    ):
        with pytest.raises(Refused, match="^invalid-adapter-binding$"):
            parse_adapter_bindings(bad_specs)
    for dup in (["shop=shop-local", "shop=shop-local"], ["shop=shop-local", "shop=other-local"]):
        with pytest.raises(Refused, match="^duplicate-adapter-binding$"):
            parse_adapter_bindings(dup)

    for bad_project, bad_bindings, reason in (
        ("Shop", {"shop": "shop-local"}, "invalid-adapter-binding"),
        ("shop", {"Shop": "shop-local"}, "invalid-adapter-binding"),
        ("shop", {"shop": "bad name"}, "invalid-adapter-binding"),
        ("shop", {"shop": "missing"}, "unknown-adapter"),
        ("shop", {"other": "missing"}, "unknown-adapter"),
        ("shop", {"shop": "other-local"}, "foreign-adapter"),
        ("shop", {"shop": "shop-local", "other": "shop-local"}, "foreign-adapter"),
    ):
        with pytest.raises(Refused, match=f"^{reason}$"):
            resolve_adapter(bad_project, bad_bindings, catalog)


def test_out_dir_and_file_store_stay_private_and_confined(tmp_path, monkeypatch):
    monkeypatch.delenv("ORCH_STATE_DIR", raising=False)
    monkeypatch.delenv("ORCH_DASHBOARD_DIR", raising=False)

    private_out = tmp_path / "out"
    assert validate_out_dir(private_out) == private_out.resolve()
    assert validate_out_dir(str(private_out)) == private_out.resolve()

    repo_link = tmp_path / "to-repo"
    repo_link.symlink_to(ROOT)
    live_link = tmp_path / "to-live"
    live_link.symlink_to(Path("/srv/orch"))
    regular_file = tmp_path / "not-a-dir"
    regular_file.write_text("x", encoding="utf-8")

    for bad in (
        "",
        "   ",
        None,
        123,
        ROOT,
        ROOT / "out",
        repo_link,
        repo_link / "nested",
        Path.home() / ".local/state/factory",
        Path.home() / ".local/state/factory/sub",
        Path("/srv/orch"),
        Path("/srv/orch/sub"),
        live_link,
        live_link / "sub",
        regular_file,
        regular_file / "nested",
    ):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            validate_out_dir(bad)

    state_dir = tmp_path / "live-state"
    dash_dir = tmp_path / "live-dash"
    state_link = tmp_path / "to-state"
    state_link.symlink_to(state_dir)
    monkeypatch.setenv("ORCH_STATE_DIR", str(state_dir))
    monkeypatch.setenv("ORCH_DASHBOARD_DIR", str(dash_dir))
    for bad in (state_dir, state_dir / "sub", state_link, dash_dir, dash_dir / "sub"):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            validate_out_dir(bad)
    assert validate_out_dir(private_out) == private_out.resolve()

    with pytest.raises(Refused, match="^unsafe-output-dir$"):
        FileStore(ROOT / "artifacts")
    with pytest.raises(Refused, match="^unsafe-output-dir$"):
        FileStore(state_dir / "artifacts")

    store = FileStore(tmp_path / "artifacts")
    key = "journey-run/" + "a" * 32
    assert store.fetch(key) is None
    store.put(key, b"first")
    assert store.fetch(key) == b"first"
    stored_file = store.root / key
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(stored_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(stored_file.stat().st_mode) == 0o600
    store.put(key, b"updated")
    assert store.fetch(key) == b"updated"
    assert [p.name for p in stored_file.parent.iterdir()] == ["a" * 32]

    with pytest.raises(TypeError):
        store.put("plain", "not-bytes")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.bin"
    outside_file.write_bytes(b"secret")
    (store.root / "link-dir").symlink_to(outside)
    (store.root / "link-file").symlink_to(outside_file)

    for bad_key in (
        "",
        "/etc/passwd",
        "../escape",
        "journey-run/../escape",
        "./item",
        "journey-run/.",
        "a\\b",
        "a//b",
        "bad key",
        "a\x00b",
        "link-dir/secret.bin",
        "link-file",
        "journey-run",
    ):
        with pytest.raises(Refused, match="^unsafe-artifact-key$"):
            store.put(bad_key, b"data")
        with pytest.raises(Refused, match="^unsafe-artifact-key$"):
            store.fetch(bad_key)


def _ledger_started(eid: str, attempt: int = 1, project: str = "shop", **overrides) -> dict[str, object]:
    return {
        "version": LEDGER_VERSION,
        "event": "started",
        "project": project,
        "event_id": eid,
        "attempt": attempt,
        "protocol": f"{PROTOCOL_VERSION}:" + ":".join(["a" * 16] * 4),
        "base": ":".join(["a" * 8] * 5),
        "head": ":".join(["b" * 8] * 5),
        **overrides,
    }


def _ledger_finished(
    eid: str,
    attempt: int = 1,
    *,
    project: str = "shop",
    completed: bool = True,
    complete: bool = True,
    verdict: str = "passed",
    **overrides,
) -> dict[str, object]:
    return {
        "version": LEDGER_VERSION,
        "event": "finished",
        "project": project,
        "event_id": eid,
        "attempt": attempt,
        "completed": completed,
        "complete": complete,
        "verdict": verdict,
        "scope": "control",
        "rehearsal": True,
        "attribution": None,
        "unavailable": [],
        "incomplete_reasons": [],
        "artifacts_verified": 1,
        **overrides,
    }


def test_ledger_fsyncs_detects_incomplete_and_refuses_corruption(tmp_path, monkeypatch):
    monkeypatch.delenv("ORCH_STATE_DIR", raising=False)
    monkeypatch.delenv("ORCH_DASHBOARD_DIR", raising=False)

    ledger = tmp_path / "out" / "ledger.jsonl"
    empty = load_ledger(ledger, project="shop")
    assert isinstance(empty, LedgerState)
    assert empty.project is None and empty.records == 0
    assert dict(empty.completed) == {} and dict(empty.incomplete_attempts) == {} and dict(empty.next_attempts) == {}
    with pytest.raises(TypeError):
        empty.completed["x"] = {}

    ledger.parent.mkdir(mode=0o700)
    ledger.write_text("", encoding="utf-8")
    assert load_ledger(ledger).records == 0

    real_fsync = os.fsync
    synced_sizes: list[int] = []

    def spy_fsync(fd: int) -> None:
        synced_sizes.append(os.fstat(fd).st_size)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    eid1 = ":".join(["1" * 16] * 4)
    eid2 = ":".join(["2" * 16] * 4)
    eid3 = ":".join(["3" * 16] * 4)
    records = [
        _ledger_started(eid1, 1),
        _ledger_finished(eid1, 1, verdict="passed"),
        _ledger_started(eid2, 1),
        _ledger_started(eid2, 2),
        _ledger_finished(eid2, 2, verdict="rejected(same-author)", attribution="same-author"),
        _ledger_started(eid3, 1),
        _ledger_finished(
            eid3,
            1,
            completed=False,
            complete=False,
            verdict="unavailable(browser)",
            unavailable=["browser"],
            incomplete_reasons=["browser-missing"],
            artifacts_verified=0,
        ),
        _ledger_started(eid3, 2),
    ]
    for record in records:
        append_ledger(ledger, record)

    assert len(synced_sizes) == len(records) and synced_sizes == sorted(synced_sizes) and synced_sizes[0] > 0
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600
    raw_text = ledger.read_text(encoding="utf-8")
    check_output(raw_text)

    state = load_ledger(ledger, project="shop")
    assert state.project == "shop" and state.records == len(records)
    assert set(state.completed) == {eid1, eid2}
    assert state.completed[eid1]["verdict"] == "passed"
    assert state.completed[eid2]["verdict"] == "rejected(same-author)"
    assert dict(state.incomplete_attempts) == {eid2: (1,), eid3: (1, 2)}
    assert dict(state.next_attempts) == {eid1: 2, eid2: 3, eid3: 3}

    with pytest.raises(Refused, match="^project-mismatch$"):
        load_ledger(ledger, project="other")

    symlink_ledger = tmp_path / "link-ledger.jsonl"
    symlink_ledger.symlink_to(ledger)
    dir_ledger = tmp_path / "dir-ledger"
    dir_ledger.mkdir()
    for bad_path in (ROOT / "ledger.jsonl", Path("/srv/orch/ledger.jsonl"), symlink_ledger, dir_ledger):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            append_ledger(bad_path, _ledger_started(eid1, 1))
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            load_ledger(bad_path)

    unsafe_ledger = tmp_path / "unsafe.jsonl"
    for unsafe_record in (
        _ledger_finished(eid1, 1, attribution="/Users/alice/secret"),
        _ledger_finished(eid1, 1, attribution="a" * 40),
        _ledger_finished(eid1, 1, verdict="ghp_" + "a" * 20),
    ):
        with pytest.raises(Refused, match="^unsafe-output$"):
            append_ledger(unsafe_ledger, unsafe_record)
    assert not unsafe_ledger.exists()

    unsafe_disk = tmp_path / "unsafe-disk.jsonl"
    unsafe_disk.write_text(
        json.dumps(_ledger_started(eid1, 1)) + "\n"
        + json.dumps(_ledger_finished(eid1, 1, attribution="/Users/alice/secret")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(Refused, match="^unsafe-output$"):
        load_ledger(unsafe_disk)

    mixed_project = tmp_path / "mixed.jsonl"
    mixed_project.write_text(
        json.dumps(_ledger_started(eid1, 1, project="shop")) + "\n"
        + json.dumps(_ledger_started(eid2, 1, project="other")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(Refused, match="^project-mismatch$"):
        load_ledger(mixed_project)

    corrupted_cases = [
        json.dumps(_ledger_started(eid1, 1))[:-3],
        json.dumps(_ledger_started(eid1, 1)) + "\n\n",
        '{"version":1,"version":1,"event":"started"}\n',
        '{"version":1,"event":"started","attempt":NaN}\n',
        json.dumps(_ledger_started(eid1, 1, version=2)) + "\n",
        json.dumps(_ledger_started(eid1, 1, version=True)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n" + json.dumps(_ledger_finished(eid1, 1, rehearsal=False)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n"
        + json.dumps(_ledger_finished(eid1, 1, completed=True, complete=False)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n" + json.dumps(_ledger_finished(eid1, 1, scope="challenge")) + "\n",
        json.dumps(_ledger_finished(eid1, 1)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n"
        + json.dumps(_ledger_finished(eid1, 1, completed=False, complete=False)) + "\n"
        + json.dumps(_ledger_finished(eid1, 1, completed=False, complete=False)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n" + json.dumps(_ledger_finished(eid1, 2)) + "\n",
        json.dumps(_ledger_started(eid1, 2)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n" + json.dumps(_ledger_started(eid1, 3)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n" + json.dumps(_ledger_started(eid1, 1)) + "\n",
        json.dumps(_ledger_started(eid1, 1)) + "\n"
        + json.dumps(_ledger_finished(eid1, 1, completed=True, complete=True)) + "\n"
        + json.dumps(_ledger_started(eid1, 2)) + "\n",
    ]
    for index, body in enumerate(corrupted_cases):
        bad_file = tmp_path / f"corrupt-{index}.jsonl"
        bad_file.write_text(body, encoding="utf-8")
        with pytest.raises(Refused, match="^invalid-ledger$"):
            load_ledger(bad_file)

    bad_utf8 = tmp_path / "bad-utf8.jsonl"
    bad_utf8.write_bytes(b"\xff\xfe\n")
    with pytest.raises(Refused, match="^invalid-ledger$"):
        load_ledger(bad_utf8)


def _artifact(status="verified"):
    proof = EvidenceReceipt(
        issue_key="shop/cart#7001",
        intent_revision="1" * 16,
        requirement_id="req-" + "1" * 12,
        tested_head=SUBJECT.head,
        claim="Journey step observed.",
        observation="Observed the screen.",
        environment="local",
        kind="screenshot",
        object_key="evidence/arm-1.png",
        sha256="0" * 64,
        expires_at=None,
    )
    return journey_run.Artifact(proof, status, Verification(status, receipt=proof))


def _attempt(
    status="passed",
    *,
    artifacts=None,
    unavailable=(),
    role="subject",
    arm="control",
    index=1,
    effects=(),
    persisted=None,
    material_failure=False,
    simulated=(),
):
    if artifacts is None:
        artifacts = (_artifact(),) if status == "passed" else ()
    return journey_run.Attempt(
        arm=arm,
        index=index,
        steps=("open-cart",),
        effects=tuple(effects),
        elapsed_seconds=0.1,
        status=status,
        revision=SUBJECT.head if role == "subject" else SUBJECT.base,
        intent_revision="1" * 16,
        environment=journey_run.RunEnvironment("local-browser", ("read",), simulated=tuple(simulated)),
        before={},
        after={},
        artifacts=tuple(artifacts),
        unavailable=tuple(unavailable),
        persisted=persisted,
        role=role,
        material_failure=material_failure,
    )


def _finding(status="passed", *, material=False, attribution=None, obligation_id="ob-1"):
    return journey_assessment.Finding(
        obligation_id=obligation_id,
        revision=SUBJECT.head,
        status=status,
        material=material,
        attribution=attribution,
    )


def _assessment(outcome, findings, refused=()):
    subject = journey_assessment.Subject(
        project="shop",
        issue_key="shop/cart#7001",
        intent_revision="1" * 16,
        revision=SUBJECT.head,
        base_revision=SUBJECT.base,
        author="builder",
        verifier=VERIFIER_ID,
    )
    return journey_assessment.Assessment(
        subject=subject,
        outcome=outcome,
        cited=None,
        findings=tuple(findings),
        refused=tuple(refused),
        prior_findings=(),
    )


@pytest.mark.parametrize(
    ("name", "run_result", "expected"),
    [
        (
            "rejected-missing-isolation",
            journey_run.RunResult((), complete=False, rejected="missing-isolation"),
            EntryOutcome("rejected(missing-isolation)", False, False, incomplete_reasons=("missing-isolation",)),
        ),
        (
            "contradicted-introduced",
            journey_run.RunResult(
                (_attempt(),),
                complete=True,
                assessment=_assessment("contradicted", (_finding("failed", material=True, attribution="introduced"),)),
            ),
            EntryOutcome("contradicted", True, True, attribution="introduced", artifacts_verified=1),
        ),
        (
            "contradicted-with-later-unavailable",
            journey_run.RunResult(
                (_attempt(), _attempt("unavailable", unavailable=("sqlite",), index=2)),
                complete=False,
                assessment=_assessment("contradicted", (_finding("failed", material=True, attribution="inherited"),)),
            ),
            EntryOutcome(
                "contradicted",
                False,
                False,
                attribution="inherited",
                unavailable=("sqlite",),
                incomplete_reasons=("unavailable",),
                artifacts_verified=1,
            ),
        ),
        (
            "unavailable-sorted-deduped",
            journey_run.RunResult(
                (
                    _attempt("unavailable", unavailable=("sqlite",), index=1),
                    _attempt("unavailable", unavailable=("mail", "sqlite"), index=2),
                ),
                complete=False,
                assessment=_assessment("inconclusive", (_finding("missing"),)),
            ),
            EntryOutcome(
                "unavailable(mail,sqlite)",
                False,
                False,
                unavailable=("mail", "sqlite"),
                incomplete_reasons=("missing", "unavailable"),
            ),
        ),
        (
            "supported-unrepeated-complete",
            journey_run.RunResult(
                (_attempt(),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("supported", True, True, artifacts_verified=1),
        ),
        (
            "supported-verified",
            journey_run.RunResult(
                (_attempt(index=1), _attempt(index=2)),
                complete=True,
                assessment=_assessment("verified", (_finding("passed"),)),
            ),
            EntryOutcome("supported", True, True, artifacts_verified=2),
        ),
        (
            "inconclusive-verified-incomplete",
            journey_run.RunResult(
                (_attempt(),),
                complete=False,
                assessment=_assessment("verified", (_finding("passed"),)),
            ),
            EntryOutcome("inconclusive", False, False, incomplete_reasons=("incomplete",), artifacts_verified=1),
        ),
        (
            "inconclusive-digest-mismatch",
            journey_run.RunResult(
                (_attempt(artifacts=(_artifact("digest-mismatch"),)),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",)),
        ),
        (
            "inconclusive-timeout",
            journey_run.RunResult(
                (_attempt("timeout"),),
                complete=False,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, False, incomplete_reasons=("timeout",)),
        ),
        (
            "inconclusive-missing",
            journey_run.RunResult(
                (_attempt(),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("missing"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("missing",), artifacts_verified=1),
        ),
        (
            "inconclusive-refused",
            journey_run.RunResult(
                (_attempt(),),
                complete=True,
                assessment=_assessment(
                    "inconclusive",
                    (_finding("unrepeated"),),
                    refused=(journey_assessment.Refusal("obs-1", "replay"),),
                ),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("refused:replay",), artifacts_verified=1),
        ),
        (
            "supported-unrepeated-persisted-held",
            journey_run.RunResult(
                (_attempt(persisted="held"),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("supported", True, True, artifacts_verified=1),
        ),
        (
            "inconclusive-material-failure-unproven-retry",
            journey_run.RunResult(
                (
                    _attempt(index=1, persisted="broken", material_failure=True),
                    _attempt(index=2, persisted="unproven"),
                ),
                complete=True,
                first_failure=_attempt(index=1, persisted="broken", material_failure=True),
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",), artifacts_verified=2),
        ),
        (
            "inconclusive-unproven-persistence",
            journey_run.RunResult(
                (_attempt(persisted="unproven"),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",), artifacts_verified=1),
        ),
        (
            "inconclusive-failed-effect",
            journey_run.RunResult(
                (_attempt(effects=(journey_run.Effect("local-write", "err", failed=True),)),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",), artifacts_verified=1),
        ),
        (
            "inconclusive-simulated-unrepeated",
            journey_run.RunResult(
                (_attempt(simulated=("local-browser",)),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",), artifacts_verified=1),
        ),
        (
            "inconclusive-base-only-unrepeated",
            journey_run.RunResult(
                (_attempt(role="base"),),
                complete=True,
                assessment=_assessment("inconclusive", (_finding("unrepeated"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("unrepeated",), artifacts_verified=1),
        ),
        (
            "inconclusive-verified-with-dirty-attempt",
            journey_run.RunResult(
                (_attempt(index=1, persisted="held"), _attempt(index=2, persisted="unproven")),
                complete=True,
                assessment=_assessment("verified", (_finding("passed"),)),
            ),
            EntryOutcome("inconclusive", False, True, incomplete_reasons=("incomplete",), artifacts_verified=2),
        ),
        (
            "inconclusive-no-arms",
            journey_run.RunResult((), complete=False, assessment=None),
            EntryOutcome("inconclusive", False, False, incomplete_reasons=("no-arms",)),
        ),
    ],
)
def test_map_run_result_covers_every_verdict(name, run_result, expected):
    outcome = _map_run_result(run_result)
    assert outcome == expected, name
    assert outcome.scope == "control", name
    assert outcome.rehearsal is True, name
    assert not outcome.completed or outcome.complete, name

    with pytest.raises(ValueError):
        EntryOutcome(verdict="x", completed=True, complete=False)
    with pytest.raises(TypeError):
        EntryOutcome(verdict="x", completed=True, complete=True, scope="challenge")
    with pytest.raises(TypeError):
        EntryOutcome(verdict="x", completed=True, complete=True, rehearsal=False)


def _finished_outcome(eid, outcome):
    return _ledger_finished(
        eid,
        completed=outcome.completed,
        complete=outcome.complete,
        verdict=outcome.verdict,
        scope=outcome.scope,
        rehearsal=outcome.rehearsal,
        attribution=outcome.attribution,
        unavailable=list(outcome.unavailable),
        incomplete_reasons=list(outcome.incomplete_reasons),
        artifacts_verified=outcome.artifacts_verified,
    )


def test_map_run_result_rejects_failed_write_with_unproven_retry_and_keeps_clean_write_supported(tmp_path):
    intent = _make_intent()
    case = _make_case(intent)
    view, _ = journey_case.blind(
        case,
        journey_case.Environment(permitted=("local",), fixtures=("network-fault",)),
        journey_case.Claims(),
    )
    plan = _make_challenge(write=True)

    class _WriteSession:
        def __init__(self, arm_num: int, counts: dict[int, int | None], overrides: dict[int, int | None]):
            self._arm_num = arm_num
            self._counts = counts
            self._overrides = overrides

        def reset(self) -> None:
            self._counts[self._arm_num] = 0

        def read_state(self) -> dict[str, object]:
            return {"persisted_count": self._counts.get(self._arm_num, 0)}

        def perform(self, step: str) -> journey_run.Effect:
            self._counts[self._arm_num] = self._overrides.get(self._arm_num, 1)
            return journey_run.Effect("local-write", f"did {step}", artifact=b"proof")

        def release(self) -> None:
            return None

    class _WriteAdapter:
        name = "primary"
        isolated = True
        effects = frozenset({"read", "local-write"})

        def __init__(self, overrides: dict[int, int | None]):
            self._overrides = overrides
            self._counts: dict[int, int | None] = {}
            self._opened = 0

        def open(self, target, fixtures, brief):
            self._opened += 1
            return _WriteSession(self._opened, self._counts, self._overrides)

    def _run_with(overrides: dict[int, int | None], store_name: str) -> journey_run.RunResult:
        ticks = iter(float(i) for i in range(1, 100))
        req = journey_run.RunRequest(
            case=case,
            view=view,
            plan=plan,
            subject=SUBJECT,
            projects=PROJECTS,
            adapter="primary",
            verifier=VERIFIER_ID,
            author="builder-bot",
            clock=lambda: next(ticks),
            snapshot=intent,
            store=FileStore(tmp_path / store_name),
            now=lambda: 1_700_000_000,
        )
        return journey_run.run(req, journey_run.Registry.from_adapters((_WriteAdapter(overrides),)))

    failed_then_unproven = _run_with({1: 2, 2: None}, "store-failed")
    assert failed_then_unproven.complete is True
    assert failed_then_unproven.first_failure is not None
    assert failed_then_unproven.attempts[0].material_failure is True
    assert failed_then_unproven.attempts[1].persisted == "unproven"
    bad_outcome = _map_run_result(failed_then_unproven)
    assert bad_outcome == EntryOutcome(
        verdict="inconclusive",
        completed=False,
        complete=True,
        incomplete_reasons=("unrepeated",),
        artifacts_verified=sum(len(a.artifacts) for a in failed_then_unproven.attempts),
    )

    clean_write = _run_with({}, "store-clean")
    assert clean_write.complete is True
    assert clean_write.first_failure is None
    good_outcome = _map_run_result(clean_write)
    assert good_outcome == EntryOutcome(
        verdict="supported",
        completed=True,
        complete=True,
        artifacts_verified=sum(len(a.artifacts) for a in clean_write.attempts),
    )

    ledger = tmp_path / "out" / "ledger.jsonl"
    eid_bad = ":".join(["a" * 16] * 4)
    eid_good = ":".join(["b" * 16] * 4)
    for eid, outcome in ((eid_bad, bad_outcome), (eid_good, good_outcome)):
        append_ledger(ledger, _ledger_started(eid, 1))
        append_ledger(ledger, _finished_outcome(eid, outcome))
    state = load_ledger(ledger, project="shop")
    assert eid_bad not in state.completed
    assert state.incomplete_attempts[eid_bad] == (1,)
    assert eid_good in state.completed and state.completed[eid_good]["verdict"] == "supported"
    assert eid_good not in state.incomplete_attempts


class _RunClock:
    def __init__(self, start=0.0):
        self.seconds = start

    def __call__(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds


class _RunSession:
    def __init__(self, adapter, target):
        self.adapter = adapter
        self.target = target

    def reset(self):
        pass

    def read_state(self):
        return {}

    def perform(self, step):
        self.adapter.calls.append((self.target, step))
        if self.adapter.perform is not None:
            return self.adapter.perform(self.target, step)
        return journey_run.Effect("read", f"ok:{step}", artifact=b"proof")

    def release(self):
        pass


class _RunAdapter(_FakeAdapter):
    def __init__(self, name="primary", *, perform=None, on_open=None, **options):
        super().__init__(name, **options)
        self.perform = perform
        self.on_open = on_open
        self.opens = []
        self.calls = []

    def open(self, target, fixtures, brief):
        self.opens.append((target, fixtures, brief))
        if self.on_open is not None:
            self.on_open(target)
        return _RunSession(self, target)


def _registered(adapter, permitted=frozenset({"local"})):
    catalog = AdapterCatalog.from_adapters([RegisteredAdapter("shop", adapter, permitted)])
    return resolve_adapter("shop", {"shop": adapter.name}, catalog)


def _eligible_entry(**changes):
    batch = load_batch(json.dumps(_batch(_verified_candidate(**changes))))
    (entry,) = select(batch).entries
    assert entry.status == "eligible"
    return entry


def test_execute_entry_maps_supported_contradicted_and_inconclusive(tmp_path, offline):
    entry = _eligible_entry(dependencies=("local",), required_qa="never-ran")
    plan = entry.candidate.challenge
    store = FileStore(tmp_path / "out" / "artifacts")
    clock = _RunClock()

    def run(adapter):
        outcome = execute_entry(entry, _registered(adapter), store, projects=PROJECTS, clock=clock)
        assert outcome.scope == "control" and outcome.rehearsal is True
        assert not outcome.completed or outcome.complete
        return outcome

    adapter = _RunAdapter("shop-local")
    supported = run(adapter)
    assert supported.verdict == "supported" and supported.completed
    target, fixtures, brief = adapter.opens[0]
    assert target.revision == SUBJECT.head
    assert fixtures == plan.challenge.fixtures
    assert brief.environment == journey_case.Environment(permitted=("local",), fixtures=("network-fault",))
    assert brief.case_ref == entry.candidate.case.case_id
    assert brief.task.outcome == OUTCOME
    keys = [path.relative_to(store.root).as_posix() for path in (store.root / "journey-run").iterdir()]
    assert len(keys) == supported.artifacts_verified == len(adapter.calls) > 0
    assert all(store.fetch(key) == b"proof" for key in keys)

    ledger = tmp_path / "out" / "ledger.jsonl"
    append_ledger(ledger, _ledger_started(entry.event_id, protocol=entry.protocol))
    append_ledger(ledger, _finished_outcome(entry.event_id, supported))
    assert load_ledger(ledger, project="shop").completed[entry.event_id]["verdict"] == "supported"

    def fail_head(target, step):
        return journey_run.Effect("read", step, artifact=b"proof", failed=target.revision == SUBJECT.head)

    adapter = _RunAdapter(perform=fail_head)
    contradicted = run(adapter)
    assert contradicted.verdict == "contradicted" and contradicted.completed
    assert contradicted.attribution == "introduced"
    assert any(target.revision == SUBJECT.base for target, _, _ in adapter.opens)

    missing = run(_RunAdapter(perform=lambda target, step: journey_run.Effect("read", step)))
    assert missing.verdict == "inconclusive" and not missing.completed
    assert missing.complete and missing.incomplete_reasons and missing.artifacts_verified == 0

    def overrun(target, step):
        clock.advance(plan.challenge.minutes * 60 + 1)
        return journey_run.Effect("read", step, artifact=b"proof")

    timeout = run(_RunAdapter(perform=overrun))
    assert timeout.verdict == "inconclusive" and not timeout.complete and not timeout.completed
    assert "timeout" in timeout.incomplete_reasons


def test_execute_entry_keeps_unavailable_prerequisites_incomplete_and_rejections_visible(tmp_path, offline):
    store = FileStore(tmp_path / "out" / "artifacts")
    entry = _eligible_entry()

    def check(candidate_entry, registered, verdict, unavailable=()):
        outcome = execute_entry(candidate_entry, registered, store, projects=PROJECTS)
        assert outcome.verdict == verdict
        assert outcome.unavailable == unavailable
        assert not outcome.completed and not outcome.complete and outcome.incomplete_reasons
        assert outcome.scope == "control" and outcome.rehearsal is True
        return outcome

    unbound = check(entry, None, "unavailable(adapter)", ("adapter",))
    assert unbound.incomplete_reasons == ("no-adapter",)

    adapter = _RunAdapter()
    registered = _registered(adapter)
    missing = _eligible_entry(dependencies=("mail", "local", "cache"))
    outcome = check(missing, registered, "unavailable(cache,mail)", ("cache", "mail"))
    assert outcome.incomplete_reasons == ("missing-dependency",)
    assert adapter.opens == []

    def unavailable(target):
        raise journey_run.Unavailable("sqlite")

    offline_adapter = _RunAdapter(on_open=unavailable)
    check(entry, _registered(offline_adapter), "unavailable(sqlite)", ("sqlite",))
    assert offline_adapter.opens and not offline_adapter.calls

    foreign = replace(entry, candidate=replace(entry.candidate, head="c" * 40))
    for rejected, runner, reason in (
        (entry, _RunAdapter(isolated=False), "missing-isolation"),
        (_eligible_entry(builder=VERIFIER_ID), adapter, "same-author"),
        (entry, _RunAdapter(effects=frozenset({"local-write"})), "unsafe-effect"),
        (foreign, adapter, "foreign-subject"),
    ):
        outcome = check(rejected, _registered(runner), f"rejected({reason})")
        assert outcome.incomplete_reasons == (reason,)
        assert runner.opens == []

    for invalid in (
        replace(entry, status="held", reason="pending-implementation"),
        replace(entry, status="duplicate", reason="duplicate-event"),
        replace(entry, candidate=replace(entry.candidate, intent=None)),
    ):
        with pytest.raises(Refused, match="invalid-batch"):
            execute_entry(invalid, registered, store, projects=PROJECTS)
    with pytest.raises(Refused, match="foreign-adapter"):
        execute_entry(entry, RegisteredAdapter("other", adapter), store, projects=PROJECTS)
    assert adapter.opens == []


class _Interrupted(BaseException):
    pass


def _run_batch(raw, out, adapter, **options):
    catalog = AdapterCatalog.from_adapters([RegisteredAdapter("shop", adapter, frozenset({"local"}))])
    batch = load_batch(json.dumps(raw))
    defaults = {"adapters": {"shop": adapter.name}, "catalog": catalog, "clock": _RunClock()}
    return run_batch(batch, out_dir=out, rehearsal=True, **(defaults | options))


def _results(out):
    text = (out / "results.json").read_text(encoding="utf-8")
    check_output(text)
    assert not re.search(r"[0-9a-f]{40}", text)
    return json.loads(text)


def _ledger_lines(out):
    return (out / "ledger.jsonl").read_text(encoding="utf-8").splitlines()


def _by_journey(results):
    return {entry["journey"]: entry for entry in results["entries"]}


def _control_batch(tmp_path, capsys):
    batch = tmp_path / "private" / "batch.json"
    assert main(["control-batch", "--out", str(batch)]) == 0
    output = capsys.readouterr().out
    check_output(output)
    assert str(tmp_path) not in output
    assert stat.S_IMODE(batch.stat().st_mode) == 0o600
    assert stat.S_IMODE(batch.parent.stat().st_mode) == 0o700
    frozen = load_batch(batch.read_text(), project="journey-control")
    assert json.loads(output)["provenance"]["input_digest"] == frozen.input_digest
    assert [c.parent for c in frozen.candidates] == ["ctrl-1", "ctrl-2", "ctrl-3"]
    return batch


def _control_command(tmp_path, capsys, chrome):
    batch = _control_batch(tmp_path, capsys)
    return [
        "run", "--batch", str(batch), "--out", str(tmp_path / "run"), "--rehearsal",
        "--adapter", "journey-control=browser-control", "--chrome", str(chrome),
    ]


def _assert_control_artifacts(out, entries):
    assert all(row["completed"] and row["artifacts_verified"] > 0 for row in entries.values())
    images = list((out / "artifacts" / "journey-run").iterdir())
    assert len(images) == sum(row["artifacts_verified"] for row in entries.values())
    assert all(path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n") for path in images)


def test_control_batch_preserves_existing_directory_and_rejects_symlink(tmp_path, capsys, offline):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    batch = shared / "batch.json"
    assert main(["control-batch", "--out", str(batch)]) == 0
    original = batch.read_bytes()
    assert main(["control-batch", "--out", str(batch)]) == 0
    assert batch.read_bytes() == original and stat.S_IMODE(shared.stat().st_mode) == 0o755
    link = shared / "link.json"
    link.symlink_to(batch)
    assert main(["control-batch", "--out", str(link)]) == 2
    assert "unsafe-output-dir" in capsys.readouterr().err


def test_browser_control_never_guesses_an_unknown_revision(tmp_path, capsys, offline):
    args = _control_command(tmp_path, capsys, tmp_path / "missing-chrome")
    assert main(args, catalog=default_adapter_catalog(revisions={})) == 0
    assert _results(tmp_path / "run")["counts"]["verdicts"] == {"unavailable(revision)": 3}


@needs_chrome
def test_command_runs_real_browser_control_clean_clipped_restored(tmp_path, capsys):
    args = _control_command(tmp_path, capsys, CHROME)
    assert main(args) == 0
    out = tmp_path / "run"
    results = _results(out)
    assert json.loads(capsys.readouterr().out) == results
    assert results["provenance"]["scope"] == "control" and results["provenance"]["rehearsal"] is True
    entries = _by_journey(results)
    assert {key: row["verdict"] for key, row in entries.items()} == {
        "recovery.clean": "supported", "recovery.clipped": "contradicted", "recovery.restored": "supported",
    }
    assert entries["recovery.clipped"]["attribution"] == "introduced"
    _assert_control_artifacts(out, entries)

    ledger = _ledger_lines(out)
    assert main(args) == 0
    counts = _results(out)["counts"]
    assert counts["already_finished"] == 3 and counts["executed"] == 0
    assert _ledger_lines(out) == ledger


@needs_chrome
def test_verdict_follows_measurement_not_fixture_label(tmp_path, capsys):
    batch = _control_batch(tmp_path, capsys)
    heads = {row["journey"]: row["head"] for row in json.loads(batch.read_text())["candidates"]}
    catalog = default_adapter_catalog(chrome_path=CHROME, revisions={
        CONTROL_BASE: "clean",
        heads["recovery.clean"]: "clipped",
        heads["recovery.clipped"]: "clean",
        heads["recovery.restored"]: "repaired",
    })
    out = tmp_path / "run"
    args = [
        "run", "--batch", str(batch), "--out", str(out), "--rehearsal",
        "--adapter", "journey-control=browser-control",
    ]
    assert main(args, catalog=catalog) == 0

    results = _results(out)
    assert results["provenance"]["scope"] == "control"
    entries = _by_journey(results)
    assert {name: row["head"].replace(":", "") for name, row in entries.items()} == heads
    assert {name: row["verdict"] for name, row in entries.items()} == {
        "recovery.clean": "contradicted", "recovery.clipped": "supported", "recovery.restored": "supported",
    }
    assert entries["recovery.clean"]["attribution"] == "introduced"
    _assert_control_artifacts(out, entries)


def test_control_batch_and_run_enforce_opt_in_private_output_and_project_binding(tmp_path, capsys, offline):
    batch = _control_batch(tmp_path, capsys)
    raw = json.loads(batch.read_text())
    raw["candidates"][0]["adapter"] = "browser-control"
    injected = tmp_path / "injected.json"
    injected.write_text(json.dumps(raw))
    out = tmp_path / "run"
    for source, destination, options, reason in (
        (batch, out, [], "rehearsal-required"),
        (batch, ROOT / "journey-out", ["--rehearsal"], "unsafe-output-dir"),
        (batch, out, ["--rehearsal", "--adapter", "shop=browser-control"], "foreign-adapter"),
        (batch, out, ["--rehearsal", "--adapter", "journey-control=nope"], "unknown-adapter"),
        (batch, out, ["--rehearsal", "--project", "shop"], "project-mismatch"),
        (injected, out, ["--rehearsal"], "candidate-selected-adapter"),
    ):
        args = ["run", "--batch", str(source), "--out", str(destination), *options]
        assert main(args, catalog=DEFAULT_ADAPTER_CATALOG) == 2
        captured = capsys.readouterr()
        assert captured.err == f"refused: {reason}\n" and captured.out == ""
        assert not destination.exists()

    args = ["run", "--batch", str(batch), "--out", str(out), "--rehearsal"]
    assert main(args, catalog=DEFAULT_ADAPTER_CATALOG) == 0
    output = capsys.readouterr().out
    check_output(output)
    assert str(tmp_path) not in output
    results = _results(out)
    assert json.loads(output) == results
    assert results["provenance"]["adapter"] is None
    assert [(row["execution"], row["verdict"]) for row in results["entries"]] == [
        ("missing-adapter", "unavailable(adapter)")
    ] * 3
    assert not (out / "ledger.jsonl").exists()
    assert stat.S_IMODE((out / "results.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(out.stat().st_mode) == 0o700


def test_missing_browser_is_unavailable_not_contradicted(tmp_path, capsys, offline):
    assert main(["control-batch", "--out", str(ROOT / "batch.json")]) == 2
    assert "unsafe-output-dir" in capsys.readouterr().err
    args = _control_command(tmp_path, capsys, tmp_path / "missing-chrome")
    assert main(args) == 0
    results = _results(tmp_path / "run")
    assert results["counts"]["verdicts"] == {"unavailable(chromium)": 3}
    for row in results["entries"]:
        assert row["unavailable"] == ["chromium"]
        assert row["completed"] is False and row["complete"] is False
        assert row["artifacts_verified"] == 0


def _reconciles(counts):
    eligible = counts["eligible"]
    return (
        eligible == counts["executed"] + counts["already_finished"] + counts["missing_adapter"]
        and eligible == counts["completed"] + counts["incomplete"]
    )


def test_rerun_of_unchanged_batch_counts_each_check_once(tmp_path, offline):
    raw = _batch(
        _verified_candidate(journey="cart.1", required_qa="never-ran"),
        _verified_candidate(parent="7002", journey="checkout.1", required_qa="pass"),
        _held_candidate(journey="cart.pending", implementation="pending", required_qa="pending"),
        _verified_candidate(journey="cart.1", required_qa="queued"),
    )
    out = tmp_path / "out"
    adapter = _RunAdapter("shop-local")
    batch = load_batch(json.dumps(raw))
    catalog = AdapterCatalog.from_adapters([RegisteredAdapter("shop", adapter)])
    foreign = AdapterCatalog.from_adapters([RegisteredAdapter("other", adapter)])
    for options, reason in (
        ({"rehearsal": False, "out_dir": out}, "rehearsal-required"),
        ({"rehearsal": True, "out_dir": ROOT / "journey-out"}, "unsafe-output-dir"),
        ({"rehearsal": True, "out_dir": out, "adapters": ["shop=missing"]}, "unknown-adapter"),
        ({"rehearsal": True, "out_dir": out, "adapters": ["shop"]}, "invalid-adapter-binding"),
        ({"rehearsal": True, "out_dir": out, "adapters": {"shop": adapter.name}, "catalog": foreign},
         "foreign-adapter"),
    ):
        with pytest.raises(Refused, match=f"^{reason}$"):
            run_batch(batch, **({"catalog": catalog} | options))
    assert adapter.opens == [] and not out.exists() and not (ROOT / "journey-out").exists()

    first = _run_batch(raw, out, adapter)
    assert _results(out) == first
    assert stat.S_IMODE((out / "results.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert first["provenance"]["mode"] == "offline-rehearsal"
    assert first["provenance"]["scope"] == "control" and first["provenance"]["rehearsal"] is True
    assert first["provenance"]["verifier"] == VERIFIER_ID and first["provenance"]["adapter"] == "shop-local"
    entries = first["entries"]
    assert [(e["journey"], e["status"], e["execution"], e["attempt"], e["required_qa"]) for e in entries] == [
        ("cart.1", "eligible", "executed", 1, "never-ran"),
        ("checkout.1", "eligible", "executed", 1, "pass"),
        ("cart.pending", "held", "held", None, "pending"),
        ("cart.1", "duplicate", "duplicate", None, "queued"),
    ]
    assert entries[2]["reason"] == "pending-implementation" and entries[3]["reason"] == "duplicate-event"
    for entry in entries[2:]:
        assert entry["verdict"] is None and entry["completed"] is None and entry["prior_incomplete_attempts"] == []
    for entry in entries[:2]:
        assert entry["verdict"] == "supported" and entry["completed"] is True
        assert entry["prior_incomplete_attempts"] == []
        assert all(eval_parent_cohort.UNIT_ID.fullmatch(entry[key]) for key in ("project", "parent", "journey"))
        assert re.fullmatch(r"[0-9a-f]{8}(?::[0-9a-f]{8}){4}", entry["base"])
        assert re.fullmatch(r"[0-9a-f]{8}(?::[0-9a-f]{8}){4}", entry["head"])
        assert re.fullmatch(r"[0-9a-f]{16}(?::[0-9a-f]{16}){3}", entry["event_id"])
    assert first["counts"] == {
        "total": 4, "eligible": 2, "held": 1, "duplicate": 1, "executed": 2, "already_finished": 0,
        "missing_adapter": 0, "completed": 2, "incomplete": 0, "verdicts": {"supported": 2},
    }
    assert first["unresolved_incomplete"] == []
    opens, lines = len(adapter.opens), _ledger_lines(out)
    assert len(lines) == 4

    second = _run_batch(raw, out, adapter)
    assert len(adapter.opens) == opens and _ledger_lines(out) == lines
    assert _results(out) == second
    assert [e["execution"] for e in second["entries"]] == ["already-finished", "already-finished", "held", "duplicate"]
    assert [(e["attempt"], e["verdict"]) for e in second["entries"][:2]] == [(1, "supported")] * 2
    assert second["counts"] == first["counts"] | {"executed": 0, "already_finished": 2}
    eligible_ids = [e["event_id"] for e in second["entries"] if e["status"] == "eligible"]
    assert len(eligible_ids) == len(set(eligible_ids)) == 2
    assert _reconciles(second["counts"])

    unbound = _run_batch(raw, tmp_path / "unbound", adapter, adapters=None)
    assert [e["execution"] for e in unbound["entries"][:2]] == ["missing-adapter"] * 2
    assert all(e["attempt"] is None and e["verdict"] == "unavailable(adapter)" for e in unbound["entries"][:2])
    assert unbound["provenance"]["adapter"] is None and _reconciles(unbound["counts"])
    assert not (tmp_path / "unbound" / "ledger.jsonl").exists() and len(adapter.opens) == opens


def test_resume_after_interruption_keeps_incomplete_visible_and_never_repeats_finished(tmp_path, offline):
    second_head = journey_case.Subject(SUBJECT.repo, SUBJECT.base, "c" * 40)
    raw = _batch(
        _verified_candidate(journey="cart.1"),
        _verified_candidate(parent="7002", journey="checkout.1", subject=second_head),
        _verified_candidate(parent="7003", journey="cart.2"),
    )
    out = tmp_path / "out"
    _write_json_atomic(out / "results.json", {"sentinel": True})
    sentinel = (out / "results.json").read_bytes()

    def interrupt(target, step):
        if target.revision == second_head.head:
            raise _Interrupted
        return journey_run.Effect("read", f"ok:{step}", artifact=b"proof")

    with pytest.raises(_Interrupted):
        _run_batch(raw, out, _RunAdapter(perform=interrupt))
    assert (out / "results.json").read_bytes() == sentinel
    assert sorted(path.name for path in out.iterdir()) == ["artifacts", "ledger.jsonl", "results.json"]
    state = load_ledger(out / "ledger.jsonl", project="shop")
    selected = select(load_batch(json.dumps(raw))).entries
    first_id, second_id, third_id = (e.event_id for e in selected)
    assert set(state.completed) == {first_id}
    assert state.incomplete_attempts == {second_id: (1,)}
    assert third_id not in state.next_attempts

    adapter = _RunAdapter()
    resumed = _run_batch(raw, out, adapter)
    assert {brief.case_ref for _, _, brief in adapter.opens} == {e.candidate.case.case_id for e in selected[1:]}
    entries = _by_journey(resumed)
    assert (entries["cart.1"]["execution"], entries["cart.1"]["attempt"]) == ("already-finished", 1)
    assert entries["checkout.1"]["execution"] == "executed" and entries["checkout.1"]["attempt"] == 2
    assert entries["checkout.1"]["prior_incomplete_attempts"] == [1] and entries["checkout.1"]["completed"] is True
    assert (entries["cart.2"]["execution"], entries["cart.2"]["attempt"]) == ("executed", 1)
    assert resumed["unresolved_incomplete"] == []
    assert resumed["counts"]["executed"] == 2 and resumed["counts"]["already_finished"] == 1
    assert _reconciles(resumed["counts"])
    opens = len(adapter.opens)
    assert _run_batch(raw, out, adapter)["counts"]["already_finished"] == 3 and len(adapter.opens) == opens

    out = tmp_path / "inconclusive"
    raw = _batch(_verified_candidate(journey="cart.1"))
    (eid,) = (e.event_id for e in select(load_batch(json.dumps(raw))).entries)
    vague = _run_batch(raw, out, _RunAdapter(perform=lambda target, step: journey_run.Effect("read", step)))
    (entry,) = vague["entries"]
    assert entry["verdict"] == "inconclusive" and entry["completed"] is False and entry["attempt"] == 1
    assert vague["unresolved_incomplete"] == [eid]
    assert vague["counts"]["incomplete"] == 1 and _reconciles(vague["counts"])
    dropped = _run_batch(_batch(_verified_candidate(parent="7004", journey="cart.9")), out, _RunAdapter())
    assert dropped["unresolved_incomplete"] == [eid]
    retried = _run_batch(raw, out, _RunAdapter())
    (entry,) = retried["entries"]
    assert (entry["execution"], entry["attempt"], entry["prior_incomplete_attempts"]) == ("executed", 2, [1])
    assert entry["completed"] is True and retried["unresolved_incomplete"] == []


def test_new_head_gets_fresh_verification(tmp_path, offline):
    out = tmp_path / "out"
    old = _batch(_verified_candidate())
    new_head = journey_case.Subject(SUBJECT.repo, SUBJECT.base, "c" * 40)
    new = _batch(_verified_candidate(subject=new_head))

    adapter = _RunAdapter()
    (first,) = _run_batch(old, out, adapter)["entries"]
    assert first["execution"] == "executed" and first["completed"] is True

    (fresh,) = _run_batch(new, out, adapter)["entries"]
    assert fresh["event_id"] != first["event_id"]
    assert (fresh["execution"], fresh["attempt"], fresh["prior_incomplete_attempts"]) == ("executed", 1, [])
    assert adapter.opens[-1][0].revision == new_head.head
    state = load_ledger(out / "ledger.jsonl", project="shop")
    assert set(state.completed) == {first["event_id"], fresh["event_id"]}

    opens = len(adapter.opens)
    (again,) = _run_batch(old, out, adapter)["entries"]
    assert (again["execution"], again["event_id"]) == ("already-finished", first["event_id"])
    assert len(adapter.opens) == opens


def test_concurrent_run_on_same_out_dir_is_refused_and_never_repeats_a_check(tmp_path, offline):
    raw = _batch(_verified_candidate(), _verified_candidate(parent="7002"))
    out = tmp_path / "out"
    paused, release = threading.Event(), threading.Event()

    def hold_first_open(target):
        if not paused.is_set():
            paused.set()
            release.wait(10)

    first_adapter = _RunAdapter(on_open=hold_first_open)
    outcome = {}

    def run_first():
        try:
            outcome["result"] = _run_batch(raw, out, first_adapter)
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run_first)
    worker.start()
    try:
        assert paused.wait(10)
        second_adapter = _RunAdapter()
        with pytest.raises(Refused, match="^output-busy$"):
            _run_batch(raw, out, second_adapter)
        assert second_adapter.opens == []
    finally:
        release.set()
        worker.join(10)
    assert "error" not in outcome
    assert outcome["result"]["counts"]["completed"] == 2
    baseline = _RunAdapter()
    _run_batch(raw, tmp_path / "baseline", baseline)
    assert sorted(brief.case_ref for _, _, brief in first_adapter.opens) == sorted(
        brief.case_ref for _, _, brief in baseline.opens
    )
    events = [(json.loads(line)["event"], json.loads(line)["attempt"]) for line in _ledger_lines(out)]
    assert events == [("started", 1), ("finished", 1)] * 2

    again_adapter = _RunAdapter()
    again = _run_batch(raw, out, again_adapter)
    assert again["counts"]["already_finished"] == 2 and again_adapter.opens == []


def test_changed_base_never_reuses_a_finished_comparison(tmp_path, offline):
    def perform(target, step):
        return journey_run.Effect("read", step, artifact=b"proof", failed=target.revision != SUBJECT.base)

    out = tmp_path / "out"
    old = _batch(_verified_candidate())
    new = _batch(_verified_candidate(subject=replace(SUBJECT, base="d" * 40)))
    (first,) = _run_batch(old, out, _RunAdapter(perform=perform))["entries"]
    assert first["execution"] == "executed"
    assert json.loads(_ledger_lines(out)[0])["base"] == first["base"]
    lines, results = _ledger_lines(out), (out / "results.json").read_bytes()

    adapter = _RunAdapter(perform=perform)
    with pytest.raises(Refused, match="^base-mismatch$"):
        _run_batch(new, out, adapter)
    assert adapter.opens == [] and _ledger_lines(out) == lines
    assert (out / "results.json").read_bytes() == results

    (same,) = _run_batch(old, out, adapter)["entries"]
    assert (same["execution"], same["attribution"]) == ("already-finished", first["attribution"])
    assert adapter.opens == []
    (fresh,) = _run_batch(new, tmp_path / "fresh", adapter)["entries"]
    assert fresh["execution"] == "executed" and fresh["base"] != first["base"]

    eid = first["event_id"]
    mixed = tmp_path / "mixed.jsonl"
    append_ledger(mixed, _ledger_started(eid, 1))
    append_ledger(mixed, _ledger_started(eid, 2, base=":".join(["d" * 8] * 5)))
    with pytest.raises(Refused, match="^invalid-ledger$"):
        load_ledger(mixed, project="shop")


def test_missing_adapter_unavailable_prerequisite_and_incomplete_stay_visible(tmp_path, offline, capsys):
    vague_head = replace(SUBJECT, head="c" * 40)
    raw = _batch(
        _verified_candidate(parent="7001", journey="cart.ok", dependencies=("local",)),
        _verified_candidate(parent="7002", journey="cart.mail", dependencies=("mail",)),
        _verified_candidate(parent="7003", journey="cart.vague", subject=vague_head),
        _held_candidate(journey="cart.held", implementation="pending", required_qa="pending"),
        _verified_candidate(parent="7001", journey="cart.ok", dependencies=("local",), required_qa="queued"),
    )
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")

    def perform(target, step):
        if target.revision == vague_head.head:
            return journey_run.Effect("read", step)
        return journey_run.Effect("read", f"ok:{step}", artifact=b"proof")

    adapter = _RunAdapter("shop-local", perform=perform)
    catalog = AdapterCatalog.from_adapters([RegisteredAdapter("shop", adapter, frozenset({"local"}))])
    out = tmp_path / "out"

    assert main(
        ["run", "--batch", str(batch_file), "--out", str(out), "--rehearsal", "--adapter", "shop=shop-local"],
        catalog=catalog,
    ) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    first = json.loads(captured.out)
    assert first == _results(out)

    ok_row, mail_row, vague_row, held_row, dup_row = first["entries"]
    assert (ok_row["journey"], ok_row["execution"], ok_row["verdict"], ok_row["completed"]) == (
        "cart.ok", "executed", "supported", True,
    )
    assert ok_row["attempt"] == 1 and ok_row["incomplete_reasons"] == []
    assert (mail_row["journey"], mail_row["execution"], mail_row["verdict"], mail_row["completed"]) == (
        "cart.mail", "executed", "unavailable(mail)", False,
    )
    assert mail_row["unavailable"] == ["mail"] and mail_row["incomplete_reasons"] == ["missing-dependency"]
    assert (vague_row["journey"], vague_row["execution"], vague_row["verdict"], vague_row["completed"]) == (
        "cart.vague", "executed", "inconclusive", False,
    )
    assert vague_row["complete"] is True and vague_row["incomplete_reasons"] and vague_row["artifacts_verified"] == 0
    assert (held_row["status"], held_row["execution"], held_row["reason"], held_row["verdict"]) == (
        "held", "held", "pending-implementation", None,
    )
    assert (dup_row["status"], dup_row["execution"], dup_row["reason"], dup_row["verdict"]) == (
        "duplicate", "duplicate", "duplicate-event", None,
    )
    expected_unresolved = sorted([mail_row["event_id"], vague_row["event_id"]])
    assert first["unresolved_incomplete"] == expected_unresolved
    assert first["counts"] == {
        "total": 5, "eligible": 3, "held": 1, "duplicate": 1, "executed": 3, "already_finished": 0,
        "missing_adapter": 0, "completed": 1, "incomplete": 2,
        "verdicts": {"inconclusive": 1, "supported": 1, "unavailable(mail)": 1},
    }
    assert _reconciles(first["counts"])

    opens_after_first = len(adapter.opens)
    unbound_out = tmp_path / "unbound"
    assert main(["run", "--batch", str(batch_file), "--out", str(unbound_out), "--rehearsal"], catalog=catalog) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    unbound = json.loads(captured.out)
    assert unbound == _results(unbound_out)
    for row in unbound["entries"][:3]:
        assert row["execution"] == "missing-adapter" and row["verdict"] == "unavailable(adapter)"
        assert row["unavailable"] == ["adapter"] and row["incomplete_reasons"] == ["no-adapter"]
        assert row["attempt"] is None and row["completed"] is False
    assert unbound["counts"]["missing_adapter"] == 3 and unbound["counts"]["incomplete"] == 3
    assert _reconciles(unbound["counts"]) and unbound["provenance"]["adapter"] is None
    assert not (unbound_out / "ledger.jsonl").exists() and len(adapter.opens) == opens_after_first

    ok_lines_before = [line for line in _ledger_lines(out) if json.loads(line)["event_id"] == ok_row["event_id"]]
    assert main(
        ["run", "--batch", str(batch_file), "--out", str(out), "--rehearsal", "--adapter", "shop=shop-local"],
        catalog=catalog,
    ) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    rerun = json.loads(captured.out)
    assert rerun == _results(out)
    ok_again, mail_again, vague_again, _, _ = rerun["entries"]
    assert (ok_again["execution"], ok_again["attempt"], ok_again["verdict"], ok_again["prior_incomplete_attempts"]) == (
        "already-finished", 1, "supported", [],
    )
    ok_lines_after = [line for line in _ledger_lines(out) if json.loads(line)["event_id"] == ok_row["event_id"]]
    assert ok_lines_after == ok_lines_before
    assert adapter.opens[opens_after_first:]
    assert all(target.revision == vague_head.head for target, _, _ in adapter.opens[opens_after_first:])
    for row in (mail_again, vague_again):
        assert row["execution"] == "executed" and row["attempt"] == 2 and row["prior_incomplete_attempts"] == [1]
    assert rerun["unresolved_incomplete"] == expected_unresolved
    assert rerun["counts"]["already_finished"] == 1 and rerun["counts"]["executed"] == 2
    assert _reconciles(rerun["counts"])


def test_never_runs_another_projects_adapter_as_fallback(tmp_path, offline, capsys):
    raw = _batch(_verified_candidate(journey="cart.1"))
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")

    shop_adapter = _RunAdapter("shop-local")
    other_adapter = _RunAdapter("other-local")
    catalog = AdapterCatalog.from_adapters([
        RegisteredAdapter("shop", shop_adapter, frozenset({"local"})),
        RegisteredAdapter("other", other_adapter, frozenset({"local"})),
    ])

    other_out = tmp_path / "other-binding"
    assert main(
        ["run", "--batch", str(batch_file), "--out", str(other_out), "--rehearsal", "--adapter", "other=other-local"],
        catalog=catalog,
    ) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == _results(other_out)
    assert all(e["execution"] == "missing-adapter" for e in payload["entries"] if e["status"] == "eligible")
    assert payload["counts"]["missing_adapter"] == payload["counts"]["eligible"] == 1
    assert _reconciles(payload["counts"]) and not (other_out / "ledger.jsonl").exists()
    assert other_adapter.opens == [] and shop_adapter.opens == []

    foreign_out = tmp_path / "foreign-binding"
    assert main(
        ["run", "--batch", str(batch_file), "--out", str(foreign_out), "--rehearsal", "--adapter", "shop=other-local"],
        catalog=catalog,
    ) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.strip() == "refused: foreign-adapter"
    assert not foreign_out.exists() and other_adapter.opens == [] and shop_adapter.opens == []

    mismatch_out = tmp_path / "project-mismatch"
    assert main(
        [
            "run", "--batch", str(batch_file), "--out", str(mismatch_out), "--rehearsal",
            "--project", "other", "--adapter", "other=other-local",
        ],
        catalog=catalog,
    ) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.strip() == "refused: project-mismatch"
    assert not mismatch_out.exists() and other_adapter.opens == [] and shop_adapter.opens == []

    sub_out = tmp_path / "subprocess-default-catalog"
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts" / "journey_verify.py"), "run",
            "--batch", str(batch_file), "--out", str(sub_out), "--rehearsal", "--adapter", "shop=shop-local",
        ],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == "" and proc.stderr.strip() == "refused: unknown-adapter"
    assert not sub_out.exists()


def test_run_cli_prints_checked_summary_and_refuses_invalid_invocations(tmp_path, offline, capsys):
    raw = _batch(
        _verified_candidate(created_at=CUTOFF, merged_at=EXPORTED, implementation="integrated", required_qa="queued"),
        _verified_candidate(created_at=EXPORTED, journey="cart.2"),
    )
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")
    digest = input_digest(raw)

    adapter = _RunAdapter("shop-local")
    catalog = AdapterCatalog.from_adapters([RegisteredAdapter("shop", adapter, frozenset({"local"}))])
    out = tmp_path / "out"
    base_args = [
        "run", "--batch", str(batch_file), "--out", str(out), "--rehearsal",
        "--adapter", "shop=shop-local", "--project", "shop",
        "--as-of", CUTOFF, "--digest", digest, "--protocol-version", "journey-verify/1",
    ]
    assert main(base_args, catalog=catalog) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    first = json.loads(captured.out)
    assert first == _results(out)
    assert first["provenance"]["as_of"] == CUTOFF
    assert first["provenance"]["as_of_excluded"] == 2
    assert first["provenance"]["input_digest"] == digest
    assert first["provenance"]["mode"] == "offline-rehearsal"
    assert first["provenance"]["scope"] == "control"
    assert first["provenance"]["rehearsal"] is True
    assert first["provenance"]["adapter"] == "shop-local"
    assert first["provenance"]["protocol_version"] == "journey-verify/1"
    assert first["entries"][0]["merged_at"] is None
    assert first["counts"]["eligible"] == 1 and first["counts"]["executed"] == 1 and _reconciles(first["counts"])

    ledger_bytes = (out / "ledger.jsonl").read_bytes()
    opens_before = len(adapter.opens)
    assert main(base_args, catalog=catalog) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    second = json.loads(captured.out)
    assert second == _results(out)
    assert second["counts"]["already_finished"] == second["counts"]["eligible"] == 1
    assert second["counts"]["executed"] == 0
    assert (out / "ledger.jsonl").read_bytes() == ledger_bytes and len(adapter.opens) == opens_before

    new_head_raw = _batch(_verified_candidate(subject=replace(SUBJECT, head="c" * 40)))
    new_head_file = tmp_path / "new-head.json"
    new_head_file.write_text(json.dumps(new_head_raw, sort_keys=True), encoding="utf-8")
    assert main(
        ["run", "--batch", str(new_head_file), "--out", str(out), "--rehearsal", "--adapter", "shop=shop-local"],
        catalog=catalog,
    ) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    fresh = json.loads(captured.out)
    assert fresh == _results(out)
    (fresh_entry,) = fresh["entries"]
    assert (fresh_entry["execution"], fresh_entry["attempt"], fresh_entry["completed"]) == ("executed", 1, True)
    assert fresh_entry["event_id"] != first["entries"][0]["event_id"]

    script_path = ROOT / "scripts" / "journey_verify.py"
    sub_out = tmp_path / "out-sub"
    proc = subprocess.run(
        [sys.executable, str(script_path), "run", "--batch", str(batch_file), "--out", str(sub_out), "--rehearsal"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    check_output(proc.stdout)
    sub_payload = json.loads(proc.stdout)
    assert sub_payload == _results(sub_out)
    assert [e["execution"] for e in sub_payload["entries"]] == ["missing-adapter", "missing-adapter"]

    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe")
    refused_out = tmp_path / "never-created"
    invalid_cases = [
        (["run", "--batch", str(batch_file), "--out", str(refused_out)], "rehearsal-required"),
        (["run", "--batch", str(batch_file), "--out", str(ROOT / "journey-out"), "--rehearsal"], "unsafe-output-dir"),
        (["run", "--batch", str(batch_file), "--out", "", "--rehearsal"], "unsafe-output-dir"),
        (
            [
                "run", "--batch", str(batch_file), "--out", str(refused_out), "--rehearsal",
                "--protocol-version", "journey verify/1",
            ],
            "invalid-protocol",
        ),
        (
            ["run", "--batch", str(batch_file), "--out", str(refused_out), "--rehearsal", "--digest", "0" * 16],
            "digest-mismatch",
        ),
        (["run", "--batch", str(tmp_path / "missing.json"), "--out", str(refused_out), "--rehearsal"], "unreadable"),
        (["run", "--batch", str(bad_utf8), "--out", str(refused_out), "--rehearsal"], "unreadable"),
        (
            ["run", "--batch", str(batch_file), "--out", str(refused_out), "--rehearsal", "--adapter", "shop"],
            "invalid-adapter-binding",
        ),
        (
            [
                "run", "--batch", str(batch_file), "--out", str(refused_out), "--rehearsal",
                "--adapter", "shop=shop-local", "--adapter", "shop=shop-local",
            ],
            "duplicate-adapter-binding",
        ),
    ]
    for argv, reason in invalid_cases:
        assert main(argv, catalog=catalog) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.strip() == f"refused: {reason}"
    assert not refused_out.exists() and not (ROOT / "journey-out").exists()

    sub_refused = subprocess.run(
        [sys.executable, str(script_path), "run", "--batch", str(batch_file), "--out", str(refused_out)],
        capture_output=True, text=True, check=False,
    )
    assert sub_refused.returncode == 2
    assert sub_refused.stdout == "" and sub_refused.stderr.strip() == "refused: rehearsal-required"
    assert not refused_out.exists()

    with pytest.raises(SystemExit) as exc_info:
        main(["run", "--batch", str(batch_file), "--rehearsal"], catalog=catalog)
    assert exc_info.value.code == 2
    assert capsys.readouterr().out == ""
