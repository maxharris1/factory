import hashlib
import json
from dataclasses import replace

import pytest

from lib import intent_snapshot, journey_case, journey_challenge
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.project_identity import ProjectIdentityRegistry, RepoBinding
from lib.qa_charter import Budget, Intent
from scripts.journey_verify import verify_case_record, verify_challenge_record, verify_intent_record
from scripts.parent_verification_report import Refused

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
