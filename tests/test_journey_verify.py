import hashlib
import json
import socket
import sqlite3
from dataclasses import replace

import pytest

from lib import eval_parent_cohort, intent_snapshot, journey_case, journey_challenge
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.project_identity import ProjectIdentityRegistry, RepoBinding
from lib.qa_charter import Budget, Intent
from scripts.journey_verify import (
    apply_batch_as_of, load_batch, verify_case_record, verify_challenge_record, verify_intent_record,
)
from scripts.parent_verification_report import Refused, input_digest

SUBJECT = journey_case.Subject("Acme/Shop", "a" * 40, "b" * 40)
PROJECTS = ProjectIdentityRegistry.from_bindings((RepoBinding("shop", SUBJECT.repo), RepoBinding("other", "Other/App")))
OUTCOME = "A shopper opens the cart, selects an item and sees its details."


def _make_intent(parent="7001", decisions=()):
    criteria = (Criterion("ac-1", OUTCOME), Criterion("ac-2", "A receipt is stored."))
    evidence = CriteriaEvidence(parent, None, "issue", None, "", criteria, None, ("ac-1",))
    return intent_snapshot.freeze(evidence, exclusions=("Payment",), decisions=decisions, authorities={"owner"})


def _make_case(intent, subject=SUBJECT, project="shop", effect="sees its details"):
    journey = journey_case.Journey(
        intent.requirements[0].id, "a shopper", "opens the cart", "selects an item", effect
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


def test_load_batch_runs_offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(sqlite3, "connect", blocked)
    raw = _batch(_candidate())
    raw["provenance"]["source_kind"] = "redacted-tracker-export"
    batch = load_batch(json.dumps(raw))
    assert apply_batch_as_of(batch, CUTOFF).candidates == batch.candidates
