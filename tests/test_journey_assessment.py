from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.intent_snapshot import Requirement
from lib.journey_assessment import Conditions, Observation, Obligation, Step, Subject, assess

HEAD = "b" * 40
BASE = "a" * 40
FIX = "c" * 40
INTENT = "1" * 16
ISSUE = "shop/cart#1"
SUBJECT = Subject(
    project="shop",
    issue_key=ISSUE,
    intent_revision=INTENT,
    revision=HEAD,
    base_revision=BASE,
    author="builder",
    verifier="qa",
)
CONDITIONS = Conditions(inputs="cart-3-items", reset="fresh-db", environment="local", challenge="checkout")
REQUIREMENTS = {
    name: Requirement(f"req-{str(digit) * 12}", f"ac-{digit}", "outcome", "review")
    for digit, name in enumerate(("cart", "to-payment", "payment", "button-color", "back-to-orders"), start=1)
}
JOURNEY = (
    Obligation("cart", "screen", REQUIREMENTS["cart"].id),
    Obligation("to-payment", "transition", REQUIREMENTS["to-payment"].id),
    Obligation("payment", "screen", REQUIREMENTS["payment"].id),
    Obligation("button-color", "style", REQUIREMENTS["button-color"].id),
)
DEAD_END_JOURNEY = (
    JOURNEY[0],
    Obligation("back-to-orders", "transition", REQUIREMENTS["back-to-orders"].id, critical=False),
)


def receipt(requirement_id, head=HEAD, revision=INTENT, *, issue_key=ISSUE, environment="local"):
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision=revision,
        requirement_id=requirement_id,
        tested_head=head,
        claim="Journey step observed.",
        observation="Observed the screen.",
        environment=environment,
        kind="screenshot",
        object_key="evidence/journey.png",
        sha256="0" * 64,
        expires_at=None,
    )


def step(obligation_id, result="passed", *, head=HEAD, status="verified", proves=None, receipt_fields=None, **kwargs):
    requirement = REQUIREMENTS[proves or obligation_id]
    proof = receipt(requirement.id, head, **(receipt_fields or {}))
    return Step(obligation_id, result, Verification(status, requirement=requirement, receipt=proof), **kwargs)


def run(id, results, *, role="subject", revision=None, **kwargs):
    revision = revision or (HEAD if role == "subject" else BASE)
    steps = tuple(step(o, r, head=revision) if isinstance(r, str) else r for o, r in results.items())
    fields = dict(project="shop", actor="qa", intent_revision=INTENT, conditions=CONDITIONS)
    fields.update(kwargs)
    return Observation(id=id, role=role, revision=revision, steps=steps, **fields)


CLEAN = {"cart": "passed", "to-payment": "passed", "payment": "passed", "button-color": "passed"}
BROKEN = {**CLEAN, "to-payment": "failed", "payment": "unobserved"}


def twice(prefix, results, **kwargs):
    return (run(f"{prefix}-1", results, **kwargs), run(f"{prefix}-2", results, **kwargs))


def by_id(assessment):
    return {f.obligation_id: f for f in assessment.findings}


def test_clean_repeated_journey_is_verified():
    result = assess(JOURNEY, twice("s", CLEAN), subject=SUBJECT)[-1]

    assert result.outcome == "verified"
    assert result.cited is None
    assert result.credited == ("cart", "to-payment", "payment", "button-color")


def test_failed_transition_keeps_screen_credit_and_contradicts_parent():
    result = assess(JOURNEY, twice("s", BROKEN) + twice("b", CLEAN, role="base"), subject=SUBJECT)[-1]

    assert result.outcome == "contradicted"
    assert by_id(result)["cart"].status == "passed"
    assert "cart" in result.credited
    assert by_id(result)["to-payment"].status == "failed"
    assert by_id(result)["to-payment"].material
    assert result.cited == "to-payment"


def test_style_failure_alone_stays_advisory():
    styled = {**CLEAN, "button-color": "failed"}

    result = assess(JOURNEY, twice("s", styled), subject=SUBJECT)[-1]

    assert result.outcome == "verified"
    assert [f.obligation_id for f in result.advisories] == ["button-color"]
    assert not by_id(result)["button-color"].material


def test_repeated_dead_end_for_user_with_persisted_access_is_material():
    dead_end = {"cart": "passed", "back-to-orders": step("back-to-orders", "failed", dead_end=True)}

    with_access = assess(DEAD_END_JOURNEY, twice("s", dead_end, persisted_access=True), subject=SUBJECT)[-1]
    anonymous = assess(DEAD_END_JOURNEY, twice("s", dead_end), subject=SUBJECT)[-1]

    assert with_access.outcome == "contradicted"
    assert with_access.cited == "back-to-orders"
    assert anonymous.outcome == "verified"
    assert [f.obligation_id for f in anonymous.advisories] == ["back-to-orders"]


@pytest.mark.parametrize(
    ("bad_step", "status"),
    [
        (None, "missing"),
        (step("payment", head=BASE), "stale"),
        (step("payment", status="wrong-revision"), "stale"),
        (step("payment", status="expired"), "expired"),
        (step("payment", "unobserved"), "unobserved"),
        (step("payment", simulated=True), "simulated"),
    ],
)
def test_weak_critical_evidence_cannot_verify(bad_step, status):
    results = {k: v for k, v in CLEAN.items() if k != "payment"}
    if bad_step is not None:
        results["payment"] = bad_step

    result = assess(JOURNEY, twice("s", results), subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert by_id(result)["payment"].status == status
    assert result.cited == "payment"


def test_single_unrepeated_failure_is_inconclusive():
    observations = (run("s-1", BROKEN), run("s-2", {**BROKEN, "to-payment": step("to-payment", status="expired")}))

    result = assess(JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert by_id(result)["to-payment"].status == "unrepeated"


def test_cites_first_failed_or_missing_obligation_in_journey_order():
    results = {**BROKEN, "cart": "unobserved"}

    result = assess(JOURNEY, twice("s", results), subject=SUBJECT)[-1]

    assert result.outcome == "contradicted"
    assert result.cited == "cart"


def test_repeated_subject_failure_with_clean_base_is_introduced():
    result = assess(JOURNEY, twice("s", BROKEN) + twice("b", CLEAN, role="base"), subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "introduced"


def test_failure_in_both_subject_and_base_is_inherited_and_still_contradicts():
    result = assess(JOURNEY, twice("s", BROKEN) + twice("b", BROKEN, role="base"), subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "inherited"
    assert result.outcome == "contradicted"


@pytest.mark.parametrize(
    "base",
    [
        (),
        twice("b", CLEAN, role="base", revision="d" * 40),
        twice("b", CLEAN, role="base", conditions=replace(CONDITIONS, reset="seeded-db")),
        twice("b", CLEAN, role="base", conditions=replace(CONDITIONS, environment="staging")),
        twice("b", CLEAN, role="base", conditions=replace(CONDITIONS, inputs="cart-1-item")),
        twice("b", CLEAN, role="base", conditions=replace(CONDITIONS, challenge="refund")),
    ],
)
def test_missing_or_mismatched_base_leaves_attribution_unknown_but_contradicts(base):
    result = assess(JOURNEY, twice("s", BROKEN) + base, subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "unknown"
    assert result.outcome == "contradicted"


def test_subject_repetitions_on_different_conditions_leave_attribution_unknown():
    observations = (
        run("s-1", BROKEN),
        run("s-2", BROKEN, conditions=replace(CONDITIONS, reset="seeded-db")),
        *twice("b", CLEAN, role="base"),
    )

    result = assess(JOURNEY, observations, subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "unknown"


def test_infrastructure_failure_alone_cannot_convict():
    infra = {**CLEAN, "to-payment": "infrastructure"}

    result = assess(JOURNEY, twice("s", infra) + twice("b", CLEAN, role="base"), subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert by_id(result)["to-payment"].status == "infrastructure"
    assert by_id(result)["to-payment"].attribution is None


def test_control_infrastructure_failure_cannot_attribute_to_change():
    base = twice("b", {**CLEAN, "to-payment": "infrastructure"}, role="base")

    result = assess(JOURNEY, twice("s", BROKEN) + base, subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "unknown"


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"actor": "builder"}, "self-attestation"),
        ({"actor": "other-qa"}, "replay"),
        ({"project": "bank"}, "replay"),
        ({"intent_revision": "2" * 16}, "replay"),
        ({"revision": FIX}, "replay"),
    ],
)
def test_refuses_self_attestation_and_replayed_proof(override, reason):
    result = assess(JOURNEY, twice("s", CLEAN, **override), subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert {(r.observation_id, r.reason) for r in result.refused} == {("s-1", reason), ("s-2", reason)}
    assert result.cited == "cart"


def test_receipt_from_another_intent_revision_is_stale():
    proof = receipt(REQUIREMENTS["payment"].id, revision="2" * 16)
    replayed = Step("payment", "passed", Verification("verified", requirement=REQUIREMENTS["payment"], receipt=proof))

    result = assess(JOURNEY, twice("s", {**CLEAN, "payment": replayed}), subject=SUBJECT)[-1]

    assert by_id(result)["payment"].status == "stale"


def test_fix_on_later_revision_preserves_findings_and_requires_fresh_proof():
    first = assess(JOURNEY, twice("s", BROKEN), subject=SUBJECT)
    fixed = replace(SUBJECT, revision=FIX)

    replayed = assess(JOURNEY, twice("s", CLEAN), subject=fixed, history=first)
    fresh = assess(JOURNEY, twice("f", CLEAN, revision=FIX), subject=fixed, history=first)

    assert replayed[-1].outcome == "inconclusive"
    assert fresh[-1].outcome == "verified"
    assert fresh[0] == first[0]
    carried = {(f.obligation_id, f.revision, f.status) for f in fresh[-1].prior_findings}
    assert ("to-payment", HEAD, "failed") in carried
    assert all(f.revision == HEAD for f in fresh[-1].prior_findings)


def test_history_from_another_project_is_rejected():
    other = assess(JOURNEY, (), subject=replace(SUBJECT, project="bank"))

    with pytest.raises(ValueError, match="another project"):
        assess(JOURNEY, (), subject=SUBJECT, history=other)


def test_conflicting_repetitions_are_inconclusive_and_list_discrepancy():
    observations = (run("s-1", CLEAN), run("s-2", {**CLEAN, "payment": "failed"}))

    result = assess(JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    payment = by_id(result)["payment"]
    assert payment.status == "conflict"
    assert payment.discrepancy == (("s-1", "passed"), ("s-2", "failed"))


def test_unknown_obligation_is_rejected():
    with pytest.raises(ValueError, match="unknown obligation"):
        assess(JOURNEY, (run("s-1", {"checkout": step("checkout", proves="cart")}),), subject=SUBJECT)



def dead_end_run(id, *, persisted_access, dead_end=True):
    failed = step("back-to-orders", "failed", dead_end=dead_end)
    return run(id, {"cart": "passed", "back-to-orders": failed}, persisted_access=persisted_access)


def test_repeated_dead_end_stays_material_beside_a_guest_failure():
    observations = (
        dead_end_run("s-1", persisted_access=True),
        dead_end_run("s-2", persisted_access=True),
        dead_end_run("s-3", persisted_access=False),
    )

    result = assess(DEAD_END_JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "contradicted"
    assert result.cited == "back-to-orders"


def test_single_dead_end_for_user_with_persisted_access_stays_advisory():
    observations = (
        dead_end_run("s-1", persisted_access=True),
        dead_end_run("s-2", persisted_access=False),
        dead_end_run("s-3", persisted_access=True, dead_end=False),
    )

    result = assess(DEAD_END_JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "verified"
    assert [f.obligation_id for f in result.advisories] == ["back-to-orders"]


def test_same_observation_supplied_twice_counts_once():
    failed = run("s-1", BROKEN)
    clean = run("s-1", CLEAN)

    broken = assess(JOURNEY, (failed, failed, *twice("b", CLEAN, role="base")), subject=SUBJECT)[-1]
    verified = assess(JOURNEY, (clean, clean), subject=SUBJECT)[-1]

    assert by_id(broken)["to-payment"].status == "unrepeated"
    assert broken.outcome == "inconclusive"
    assert by_id(verified)["cart"].status == "unrepeated"
    assert verified.outcome == "inconclusive"


def test_repeated_base_observation_counts_once():
    base = run("b-1", CLEAN, role="base")

    result = assess(JOURNEY, (*twice("s", BROKEN), base, base), subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "unknown"


def test_duplicate_steps_within_one_observation_count_once():
    doubled = run("s-1", CLEAN)
    doubled = replace(doubled, steps=doubled.steps + (step("cart"),))

    result = assess(JOURNEY, (doubled,), subject=SUBJECT)[-1]

    assert by_id(result)["cart"].status == "unrepeated"


def test_observation_id_reused_for_different_content_is_rejected():
    with pytest.raises(ValueError, match="s-1"):
        assess(JOURNEY, (run("s-1", CLEAN), run("s-1", BROKEN)), subject=SUBJECT)


@pytest.mark.parametrize(
    ("override", "status"),
    [
        ({"receipt_fields": {"issue_key": "fork/cart#1"}}, "wrong-criterion"),
        ({"proves": "cart"}, "wrong-criterion"),
        ({"status": "wrong-criterion"}, "wrong-criterion"),
        ({"receipt_fields": {"environment": "windows"}}, "wrong-environment"),
    ],
)
def test_proof_for_another_issue_requirement_or_environment_cannot_verify(override, status):
    results = {**CLEAN, "to-payment": step("to-payment", **override)}

    result = assess(JOURNEY, twice("s", results), subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert by_id(result)["to-payment"].status == status
    assert result.cited == "to-payment"


def test_base_receipt_from_another_environment_leaves_attribution_unknown():
    clean_elsewhere = step("to-payment", head=BASE, receipt_fields={"environment": "windows"})
    base = twice("b", {**CLEAN, "to-payment": clean_elsewhere}, role="base")

    result = assess(JOURNEY, twice("s", BROKEN) + base, subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "unknown"


def test_base_with_different_access_state_leaves_attribution_unknown():
    observations = twice("s", BROKEN, persisted_access=True) + twice("b", CLEAN, role="base")
    matched = twice("s", BROKEN, persisted_access=True) + twice("b", CLEAN, role="base", persisted_access=True)

    assert by_id(assess(JOURNEY, observations, subject=SUBJECT)[-1])["to-payment"].attribution == "unknown"
    assert by_id(assess(JOURNEY, matched, subject=SUBJECT)[-1])["to-payment"].attribution == "introduced"


def test_attribution_uses_only_the_failing_observations():
    other = run("s-3", {}, conditions=replace(CONDITIONS, inputs="cart-1-item"))

    result = assess(JOURNEY, (*twice("s", BROKEN), other, *twice("b", CLEAN, role="base")), subject=SUBJECT)[-1]

    assert by_id(result)["to-payment"].attribution == "introduced"


def test_guest_pass_does_not_erase_repeated_dead_end_for_user_with_persisted_access():
    observations = (
        dead_end_run("s-1", persisted_access=True),
        dead_end_run("s-2", persisted_access=True),
        run("s-3", {"cart": "passed", "back-to-orders": "passed"}, persisted_access=False),
    )

    result = assess(DEAD_END_JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "contradicted"
    assert result.cited == "back-to-orders"
    finding = by_id(result)["back-to-orders"]
    assert (finding.status, finding.material) == ("failed", True)
    assert finding.discrepancy == (("s-1", "failed"), ("s-2", "failed"), ("s-3", "passed"))


def test_pass_under_same_access_leaves_repeated_dead_end_inconclusive():
    observations = (
        dead_end_run("s-1", persisted_access=True),
        dead_end_run("s-2", persisted_access=True),
        run("s-3", {"cart": "passed", "back-to-orders": "passed"}, persisted_access=True),
    )

    result = assess(DEAD_END_JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "inconclusive"
    assert result.cited == "back-to-orders"
    finding = by_id(result)["back-to-orders"]
    assert (finding.status, finding.material) == ("conflict", False)
    assert finding.discrepancy == (("s-1", "failed"), ("s-2", "failed"), ("s-3", "passed"))


def test_single_dead_end_beside_passes_stays_advisory_conflict():
    passed = {"cart": "passed", "back-to-orders": "passed"}
    observations = (
        dead_end_run("s-1", persisted_access=True),
        run("s-2", passed, persisted_access=True),
        run("s-3", passed, persisted_access=False),
    )

    result = assess(DEAD_END_JOURNEY, observations, subject=SUBJECT)[-1]

    assert result.outcome == "verified"
    assert by_id(result)["back-to-orders"].status == "conflict"
