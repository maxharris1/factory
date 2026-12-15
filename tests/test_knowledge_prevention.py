from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib.knowledge_claims import ClaimState, UnauthorizedScopeError, claim_id
from lib.knowledge_prevention import (
    CaseOutcome,
    CheckCase,
    CorrectionSighting,
    DemonstrationRecord,
    ExclusionReason,
    FailureExample,
    FalsifiableCheck,
    PreventionError,
    PreventionMechanism,
    PreventionStatus,
    ProductJudgment,
    for_project,
    invalidate,
    mark_demonstrated,
    propose,
    render_candidate,
    reopen_on_recurrence,
    run_demonstration,
    run_qa_ownership_fixture,
    to_review_record,
)
from lib.knowledge_promotion import Sighting, propose as propose_lessons
from lib.project_identity import ProjectIdentityRegistry, project_id
from lib.ticket_memory import AcceptedHandoff, Note, claims_from_handoff

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
GATE_CONTRACT = "lib/review_gate.py:evaluate_review_gate"
CONTRACTS = {
    GATE_CONTRACT: "sha256:" + "a" * 64,
    "lib/qa_policy.py:ownership": "sha256:" + "b" * 64,
}
GATE_DEPENDS = ((GATE_CONTRACT, CONTRACTS[GATE_CONTRACT]),)
LESSON_KEY = "review.qa-ownership"
STATEMENT = "Review verdict approved a QA-required PR without an independent QA report"


@pytest.fixture
def registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha").register_project("proj-beta")
    reg = reg.bind_repo("proj-alpha", "acme/factory", repo_id="gh-101")
    return reg.bind_repo("proj-beta", "other/service", repo_id="gh-202")


def make_failure(
    *,
    summary: str = "missing independent QA report passed review gate",
    affected_contract: str = GATE_CONTRACT,
    old_fixture: tuple[tuple[str, str], ...] = (("qa_required", "true"), ("qa_report", "missing")),
    expected: str = "block verdict until independent QA report passes",
    mechanisms: tuple[PreventionMechanism, ...] = (PreventionMechanism.RUNTIME_TEST,),
    product_judgment: ProductJudgment | None = None,
) -> FailureExample:
    return FailureExample(
        summary=summary,
        affected_contract=affected_contract,
        old_case=CheckCase(
            case_id="old-missing-qa-report",
            summary="qa_required=true with missing QA report",
            fixture=old_fixture,
            expected=expected,
        ),
        revised_case=CheckCase(
            case_id="revised-missing-qa-report",
            summary="qa_required=true blocked until QA report passes",
            fixture=old_fixture,
            expected=expected,
        ),
        control_case=CheckCase(
            case_id="control-review-only-pr",
            summary="qa_required=false still approved by review",
            fixture=(("qa_required", "false"), ("review_approved", "true")),
            expected="allow review-only approval",
        ),
        proposed_mechanisms=mechanisms,
        product_judgment=product_judgment,
    )


def make_sighting(
    registry: ProjectIdentityRegistry,
    ticket: str,
    *,
    repo: str = "acme/factory",
    kind: str = "observation",
    proven: bool = True,
    statement: str = STATEMENT,
    contracts: tuple[tuple[str, str], ...] = GATE_DEPENDS,
    lesson_key: str = LESSON_KEY,
    failure: FailureExample | None = None,
    contrary: bool = False,
    replay_of: str | None = None,
    private_prose: str | None = None,
    day_offset: int | None = None,
    comment_id: str | None = None,
    url: str | None = None,
    head: str = "a" * 40,
) -> CorrectionSighting:
    offset = int(ticket) if day_offset is None else day_offset
    cid = comment_id or f"{ticket}00"
    comment_url = url or f"https://github.com/{repo}/pull/{ticket}#issuecomment-{cid}"
    handoff = AcceptedHandoff(cid, "reviewer", comment_url, T0 + timedelta(days=offset), head)
    notes = [Note(kind, statement)] + ([Note("proof", "pytest tests/test_review_gate.py passed")] if proven else [])
    claims = claims_from_handoff(registry, repo, ticket, handoff, notes)
    base = Sighting(lesson_key, claims[0], claims[1] if proven else None, contracts)
    return CorrectionSighting(
        sighting=base,
        failure=failure or make_failure(),
        contrary=contrary,
        replay_of=replay_of,
        private_prose=private_prose,
    )


def test_two_corroborated_tickets_produce_one_candidate_with_existing_proposal_id(
    registry: ProjectIdentityRegistry,
) -> None:
    verbose = make_failure(
        summary="missing independent QA report passed review gate on multi-lane PR",
        old_fixture=(
            ("qa_required", "true"),
            ("qa_report", "missing"),
            ("lane", "local-docker"),
            ("retries", "2"),
        ),
        mechanisms=(PreventionMechanism.RUNTIME_TEST, PreventionMechanism.INVARIANT),
    )
    minimal = make_failure(
        summary="missing QA report passed gate",
        old_fixture=(("qa_required", "true"), ("qa_report", "missing")),
        mechanisms=(PreventionMechanism.RUNTIME_TEST, PreventionMechanism.SHARED_INTERFACE),
    )
    one = make_sighting(registry, "10", failure=verbose, private_prose="PRIVATE: internal incident #10")
    two = make_sighting(registry, "12", failure=minimal, private_prose="PRIVATE: internal incident #12")

    lesson_result = propose_lessons([one.sighting, two.sighting], contracts=CONTRACTS, now=T0 + timedelta(days=20))
    [lesson_proposal] = lesson_result.proposals

    result = propose([one, two], contracts=CONTRACTS, now=T0 + timedelta(days=20))
    assert result.excluded == ()
    assert result.contrary_evidence == ()
    [candidate] = result.candidates
    assert candidate.proposal_id == lesson_proposal.proposal_id
    assert candidate.project_id == project_id("proj-alpha")
    assert candidate.status is PreventionStatus.PROPOSED
    assert candidate.ticket_ids == ("10", "12")
    assert candidate.affected_contract == GATE_CONTRACT
    assert candidate.contracts == GATE_DEPENDS
    assert candidate.mechanism is PreventionMechanism.SHARED_INTERFACE
    assert candidate.smallest_failure == minimal
    assert candidate.check.mechanism is PreventionMechanism.SHARED_INTERFACE
    assert candidate.check.old_case == minimal.old_case
    assert candidate.check.revised_case == minimal.revised_case
    assert candidate.check.control_case == minimal.control_case
    assert [ref.ticket_id for ref in candidate.source_references] == ["10", "12"]
    assert [ref.locator for ref in candidate.source_references] == [
        one.sighting.observation.source.url,
        two.sighting.observation.source.url,
    ]
    assert candidate.evidence == lesson_proposal.evidence

    rendered = render_candidate(candidate, requester_project_id=project_id("proj-alpha"))
    assert "PRIVATE: internal incident" not in rendered
    assert candidate.proposal_id in rendered
    assert GATE_CONTRACT in rendered

    reordered = propose([two, one], contracts=CONTRACTS, now=T0 + timedelta(days=20))
    assert reordered.candidates[0].proposal_id == candidate.proposal_id


@pytest.mark.parametrize(
    ("mechanisms", "expected"),
    [
        (
            (PreventionMechanism.RUNTIME_TEST, PreventionMechanism.INVARIANT, PreventionMechanism.SHARED_INTERFACE),
            PreventionMechanism.SHARED_INTERFACE,
        ),
        (
            (PreventionMechanism.RUNTIME_TEST, PreventionMechanism.INVARIANT),
            PreventionMechanism.INVARIANT,
        ),
        ((PreventionMechanism.RUNTIME_TEST,), PreventionMechanism.RUNTIME_TEST),
    ],
    ids=["prefer-shared-interface", "prefer-invariant", "fallback-runtime-test"],
)
def test_mechanism_preference_hierarchy(
    registry: ProjectIdentityRegistry,
    mechanisms: tuple[PreventionMechanism, ...],
    expected: PreventionMechanism,
) -> None:
    failure = make_failure(mechanisms=mechanisms)
    result = propose(
        [make_sighting(registry, "1", failure=failure), make_sighting(registry, "2", failure=failure)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    [candidate] = result.candidates
    assert candidate.mechanism is expected
    assert candidate.check.mechanism is expected


def test_genuine_product_judgment_stays_explicit_and_cannot_be_marked_demonstrated(
    registry: ProjectIdentityRegistry,
) -> None:
    judgment = ProductJudgment(
        question="Should low-risk docs PRs still require an independent QA lane report?",
        options=(
            "Require QA report on every PR touching user-facing docs",
            "Allow reviewer sign-off for docs-only PRs",
        ),
        owner="maintainer",
        blocks_demonstration=True,
    )
    failure = make_failure(
        mechanisms=(PreventionMechanism.RUNTIME_TEST, PreventionMechanism.PRODUCT_JUDGMENT),
        product_judgment=judgment,
    )
    result = propose(
        [make_sighting(registry, "1", failure=failure), make_sighting(registry, "2", failure=failure)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    [candidate] = result.candidates
    assert candidate.mechanism is PreventionMechanism.PRODUCT_JUDGMENT
    assert candidate.product_judgment == judgment

    demo = DemonstrationRecord(
        old_case=CaseOutcome(candidate.check.old_case.case_id, False, "old failed"),
        revised_case=CaseOutcome(candidate.check.revised_case.case_id, True, "revised passed"),
        control_case=CaseOutcome(candidate.check.control_case.case_id, True, "control passed"),
        contracts=candidate.contracts,
        demonstrated_at=T0 + timedelta(days=11),
    )
    with pytest.raises(PreventionError, match="product judgment"):
        mark_demonstrated(candidate, demo, contracts=CONTRACTS)


def test_replays_cannot_establish_recurrence(registry: ProjectIdentityRegistry) -> None:
    one = make_sighting(registry, "1")
    explicit_replay = make_sighting(registry, "2", replay_of="1")
    r1 = propose([one, explicit_replay], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert r1.candidates == ()
    assert dict((s.sighting.observation.scope.ticket_id, r) for s, r in r1.excluded) == {
        "1": ExclusionReason.ISOLATED,
        "2": ExclusionReason.REPLAY,
    }

    same_source_replay = make_sighting(
        registry,
        "2",
        comment_id="100",
        url=one.sighting.observation.source.url,
    )
    r2 = propose([one, same_source_replay], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert r2.candidates == ()
    assert any(r is ExclusionReason.REPLAY for _, r in r2.excluded)

    same_ticket_twice = propose(
        [one, make_sighting(registry, "1", comment_id="101")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert same_ticket_twice.candidates == ()


def test_mixed_projects_stale_contracts_and_unproven_findings_cannot_establish_recurrence(
    registry: ProjectIdentityRegistry,
) -> None:
    mixed = propose(
        [make_sighting(registry, "1", repo="acme/factory"), make_sighting(registry, "2", repo="other/service")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert mixed.candidates == ()
    assert [r for _, r in mixed.excluded] == [ExclusionReason.ISOLATED, ExclusionReason.ISOLATED]

    stale_contracts = ((GATE_CONTRACT, "sha256:" + "0" * 64),)
    stale = propose(
        [
            make_sighting(registry, "1", contracts=stale_contracts),
            make_sighting(registry, "2", contracts=stale_contracts),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert stale.candidates == ()
    assert [r for _, r in stale.excluded] == [ExclusionReason.STALE_CONTRACT, ExclusionReason.STALE_CONTRACT]

    missing_contract = propose(
        [make_sighting(registry, "1", contracts=()), make_sighting(registry, "2", contracts=())],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert missing_contract.candidates == ()
    assert [r for _, r in missing_contract.excluded] == [
        ExclusionReason.MISSING_CONTRACT,
        ExclusionReason.MISSING_CONTRACT,
    ]

    unproven = propose(
        [make_sighting(registry, "1", proven=False), make_sighting(registry, "2", proven=False)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert unproven.candidates == ()
    assert [r for _, r in unproven.excluded] == [ExclusionReason.UNPROVEN, ExclusionReason.UNPROVEN]

    inferred = propose(
        [make_sighting(registry, "1", kind="decision"), make_sighting(registry, "2", kind="decision")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert inferred.candidates == ()
    assert [r for _, r in inferred.excluded] == [ExclusionReason.INFERRED, ExclusionReason.INFERRED]

    revoked_two = make_sighting(registry, "2")
    revoked_two = replace(
        revoked_two,
        sighting=replace(revoked_two.sighting, proof=replace(revoked_two.sighting.proof, state=ClaimState.REVOKED)),
    )
    inactive = propose([make_sighting(registry, "1"), revoked_two], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert inactive.candidates == ()
    assert ExclusionReason.INACTIVE in [r for _, r in inactive.excluded]


def test_conflicting_examples_blocked_and_contrary_evidence_preserved(registry: ProjectIdentityRegistry) -> None:
    one = make_sighting(registry, "1", failure=make_failure(expected="block verdict"))
    two = make_sighting(registry, "2", failure=make_failure(expected="allow verdict with warning"))
    conflicting_expected = propose([one, two], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert conflicting_expected.candidates == ()
    assert [r for _, r in conflicting_expected.excluded] == [
        ExclusionReason.CONFLICTING,
        ExclusionReason.CONFLICTING,
    ]
    assert {c.reference.ticket_id for c in conflicting_expected.contrary_evidence} == {"1", "2"}

    alt_statement = "Review verdict owns QA sign-off when no QA lane is configured"
    two_vs_two = propose(
        [
            make_sighting(registry, "1"),
            make_sighting(registry, "2"),
            make_sighting(registry, "3", statement=alt_statement),
            make_sighting(registry, "4", statement=alt_statement),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert two_vs_two.candidates == ()
    assert len(two_vs_two.contrary_evidence) == 4

    counter = make_sighting(
        registry,
        "3",
        statement="Docs-only PR did not need QA report",
        contrary=True,
    )
    with_counter = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2"), counter],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    [candidate] = with_counter.candidates
    assert candidate.ticket_ids == ("1", "2")
    assert [c.reference.ticket_id for c in candidate.contrary_evidence] == ["3"]
    assert [c.reference.ticket_id for c in with_counter.contrary_evidence] == ["3"]


def test_private_ticket_prose_never_exposed_to_another_project(registry: ProjectIdentityRegistry) -> None:
    secret_prose = "CONFIDENTIAL ACME CUSTOMER #999111: private escalation text"
    alpha_one = make_sighting(
        registry,
        "1",
        repo="acme/factory",
        statement="Alpha defect: " + secret_prose,
        private_prose=secret_prose,
    )
    alpha_two = make_sighting(
        registry,
        "2",
        repo="acme/factory",
        statement="Alpha defect: " + secret_prose,
        private_prose=secret_prose,
    )
    alpha_counter = make_sighting(
        registry,
        "3",
        repo="acme/factory",
        statement="Alpha contrary: " + secret_prose,
        contrary=True,
        private_prose=secret_prose,
    )
    beta_one = make_sighting(registry, "4", repo="other/service", statement="Beta defect")
    beta_two = make_sighting(registry, "5", repo="other/service", statement="Beta defect")

    all_result = propose(
        [alpha_one, alpha_two, alpha_counter, beta_one, beta_two],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    beta_view = for_project(all_result, project_id("proj-beta"))
    assert [c.project_id for c in beta_view.candidates] == [project_id("proj-beta")]
    assert beta_view.contrary_evidence == ()
    assert beta_view.excluded == ()
    [beta_candidate] = beta_view.candidates
    beta_rendered = render_candidate(beta_candidate, requester_project_id=project_id("proj-beta"))
    assert secret_prose not in beta_rendered
    assert "Alpha" not in beta_rendered

    [alpha_candidate] = for_project(all_result, project_id("proj-alpha")).candidates
    with pytest.raises(UnauthorizedScopeError):
        render_candidate(alpha_candidate, requester_project_id=project_id("proj-beta"))
    with pytest.raises(UnauthorizedScopeError):
        to_review_record(alpha_candidate, requester_project_id=project_id("proj-beta"))


def test_demonstration_requires_old_fail_revised_pass_control_pass_under_recorded_contract(
    registry: ProjectIdentityRegistry,
) -> None:
    [candidate] = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates

    with pytest.raises(PreventionError, match="old case must fail"):
        run_demonstration(
            candidate,
            run_old=lambda _: (True, "unexpectedly passed"),
            run_revised=lambda _: (True, "passed"),
            run_control=lambda _: (True, "passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=12),
        )

    with pytest.raises(PreventionError, match="revised case must pass"):
        run_demonstration(
            candidate,
            run_old=lambda _: (False, "old failed as expected"),
            run_revised=lambda _: (False, "still failed"),
            run_control=lambda _: (True, "passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=12),
        )

    with pytest.raises(PreventionError, match="control must pass"):
        run_demonstration(
            candidate,
            run_old=lambda _: (False, "old failed as expected"),
            run_revised=lambda _: (True, "passed"),
            run_control=lambda _: (False, "control regressed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=12),
        )

    drifted = {**CONTRACTS, GATE_CONTRACT: "sha256:" + "f" * 64}
    with pytest.raises(PreventionError, match="contract"):
        run_demonstration(
            candidate,
            run_old=lambda _: (False, "old failed as expected"),
            run_revised=lambda _: (True, "passed"),
            run_control=lambda _: (True, "passed"),
            contracts=drifted,
            observed_at=T0 + timedelta(days=12),
        )

    demonstrated = run_demonstration(
        candidate,
        run_old=lambda _: (False, "old gate approved despite missing QA report"),
        run_revised=lambda _: (True, "revised gate blocked missing QA report"),
        run_control=lambda _: (True, "review-only PR still approved"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    assert demonstrated.status is PreventionStatus.DEMONSTRATED
    assert demonstrated.demonstration is not None
    assert demonstrated.demonstration.old_case.passed is False
    assert demonstrated.demonstration.revised_case.passed is True
    assert demonstrated.demonstration.control_case.passed is True

    [invalidated] = invalidate([demonstrated], contracts=drifted)
    assert invalidated.status is PreventionStatus.INVALIDATED


def test_later_corroborated_recurrence_reopens_demonstrated_candidate(registry: ProjectIdentityRegistry) -> None:
    [candidate] = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    demonstrated = run_demonstration(
        candidate,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )

    non_reopening = [
        make_sighting(registry, "3", day_offset=5),
        make_sighting(registry, "4", day_offset=20, replay_of="1"),
        make_sighting(registry, "5", day_offset=20, proven=False),
        make_sighting(registry, "6", day_offset=20, repo="other/service"),
        make_sighting(registry, "7", day_offset=20, contracts=((GATE_CONTRACT, "sha256:" + "0" * 64),)),
        make_sighting(registry, "1", day_offset=20, comment_id="199"),
    ]
    still_demo = reopen_on_recurrence(demonstrated, non_reopening, contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert still_demo.status is PreventionStatus.DEMONSTRATED
    assert still_demo.reopened_by == ()

    later = make_sighting(registry, "20", day_offset=20)
    reopened = reopen_on_recurrence(demonstrated, [later], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert reopened.status is PreventionStatus.REOPENED
    assert reopened.ticket_ids == ("1", "2", "20")
    assert [ref.ticket_id for ref in reopened.reopened_by] == ["20"]


def test_minimized_qa_ownership_fixture_output() -> None:
    output = run_qa_ownership_fixture()
    assert "status: proposed" in output
    assert "status: demonstrated" in output
    assert "status: reopened" in output
    assert "mechanism: shared_interface" in output
    assert "old_case: FAIL" in output
    assert "revised_case: PASS" in output
    assert "control_case: PASS" in output
    assert "CONFIDENTIAL" not in output


def test_cross_project_non_interference_with_shared_comment_ref(registry: ProjectIdentityRegistry) -> None:
    alpha = make_sighting(registry, "1", repo="acme/factory", comment_id="100")
    beta_one = make_sighting(registry, "1", repo="other/service", comment_id="100")
    beta_two = make_sighting(registry, "2", repo="other/service", comment_id="200")
    alpha = replace(
        alpha,
        sighting=replace(
            alpha.sighting,
            observation=replace(
                alpha.sighting.observation,
                source=replace(alpha.sighting.observation.source, url=None),
            ),
        ),
    )
    beta_one = replace(
        beta_one,
        sighting=replace(
            beta_one.sighting,
            observation=replace(
                beta_one.sighting.observation,
                source=replace(beta_one.sighting.observation.source, url=None),
            ),
        ),
    )

    solo = propose([beta_one, beta_two], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    mixed = for_project(
        propose([alpha, beta_one, beta_two], contracts=CONTRACTS, now=T0 + timedelta(days=10)),
        project_id("proj-beta"),
    )
    assert mixed.candidates == solo.candidates
    assert mixed.excluded == ()


def test_non_blocking_product_judgment_preserved_and_review_record_roundtrip(
    registry: ProjectIdentityRegistry,
) -> None:
    judgment = ProductJudgment(
        question="Should future docs-only PRs get an explicit QA exemption?",
        options=("Keep QA required on all PRs", "Exempt docs-only PRs via explicit manifest flag"),
        owner="maintainer",
        blocks_demonstration=False,
    )
    failure = make_failure(
        mechanisms=(PreventionMechanism.INVARIANT, PreventionMechanism.RUNTIME_TEST),
        product_judgment=judgment,
    )
    [candidate] = propose(
        [make_sighting(registry, "1", failure=failure), make_sighting(registry, "2", failure=failure)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    assert candidate.mechanism is PreventionMechanism.INVARIANT
    assert candidate.product_judgment == judgment

    demonstrated = run_demonstration(
        candidate,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    record = to_review_record(demonstrated, requester_project_id=project_id("proj-alpha"))
    assert record["status"] == "demonstrated"
    assert record["mechanism"] == "invariant"
    assert record["product_judgment"]["question"] == judgment.question
    assert record["demonstration"]["old_case"]["passed"] is False


def test_reopened_candidate_can_be_redemonstrated_and_reopened_again(registry: ProjectIdentityRegistry) -> None:
    [candidate] = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    demo1 = run_demonstration(
        candidate,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    reopened1 = reopen_on_recurrence(
        demo1,
        [make_sighting(registry, "20", day_offset=20)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert reopened1.status is PreventionStatus.REOPENED

    demo2 = run_demonstration(
        reopened1,
        run_old=lambda _: (False, "old failed again"),
        run_revised=lambda _: (True, "stronger fix passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=26),
    )
    assert demo2.status is PreventionStatus.DEMONSTRATED

    reopened2 = reopen_on_recurrence(
        demo2,
        [make_sighting(registry, "20", day_offset=20), make_sighting(registry, "30", day_offset=30)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=35),
    )
    assert reopened2.status is PreventionStatus.REOPENED
    assert [ref.ticket_id for ref in reopened2.reopened_by] == ["20", "30"]


def test_boundary_validation_rejects_invalid_checks_and_demonstrations(registry: ProjectIdentityRegistry) -> None:
    same_case = CheckCase("same", "identical", (("k", "v"),), "block")
    with pytest.raises(PreventionError, match="distinct case_id"):
        FailureExample("bad", GATE_CONTRACT, same_case, CheckCase("rev", "rev", (("k", "v"),), "block"), same_case)

    with pytest.raises(PreventionError, match="distinct from old_case"):
        FailureExample(
            "bad",
            GATE_CONTRACT,
            CheckCase("old", "same summary", (("k", "v"),), "block"),
            CheckCase("rev", "rev", (("k", "v"),), "block"),
            CheckCase("ctrl", "same summary", (("k", "v"),), "block"),
        )

    with pytest.raises(PreventionError, match="two distinct options"):
        ProductJudgment("question?", ("only-one",))

    with pytest.raises(PreventionError, match="explicit ProductJudgment"):
        make_failure(mechanisms=(PreventionMechanism.PRODUCT_JUDGMENT,), product_judgment=None)

    [candidate] = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    wrong_case_demo = DemonstrationRecord(
        old_case=CaseOutcome("wrong-old-id", False, "failed"),
        revised_case=CaseOutcome(candidate.check.revised_case.case_id, True, "passed"),
        control_case=CaseOutcome(candidate.check.control_case.case_id, True, "passed"),
        contracts=candidate.contracts,
        demonstrated_at=T0 + timedelta(days=12),
    )
    with pytest.raises(PreventionError, match="case ids"):
        mark_demonstrated(candidate, wrong_case_demo, contracts=CONTRACTS)

    [invalidated] = invalidate([candidate], contracts={GATE_CONTRACT: "sha256:" + "9" * 64})
    valid_demo = DemonstrationRecord(
        old_case=CaseOutcome(candidate.check.old_case.case_id, False, "failed"),
        revised_case=CaseOutcome(candidate.check.revised_case.case_id, True, "passed"),
        control_case=CaseOutcome(candidate.check.control_case.case_id, True, "passed"),
        contracts=candidate.contracts,
        demonstrated_at=T0 + timedelta(days=12),
    )
    with pytest.raises(PreventionError, match="invalidated"):
        mark_demonstrated(invalidated, valid_demo, contracts=CONTRACTS)


def test_for_project_strips_foreign_proof_from_excluded_items(registry: ProjectIdentityRegistry) -> None:
    alpha_item = make_sighting(registry, "1", repo="acme/factory")
    beta_handoff = AcceptedHandoff(
        "200",
        "reviewer",
        "https://github.com/other/service/pull/2#issuecomment-200",
        T0 + timedelta(days=2),
        "a" * 40,
    )
    beta_proof = claims_from_handoff(registry, "other/service", "2", beta_handoff, [Note("proof", "beta-only proof")])[
        0
    ]
    cross_project_item = replace(alpha_item, sighting=replace(alpha_item.sighting, proof=beta_proof))

    raw = propose([cross_project_item], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    alpha_view = for_project(raw, project_id("proj-alpha"))
    beta_view = for_project(raw, project_id("proj-beta"))

    assert alpha_view.candidates == ()
    assert len(alpha_view.excluded) == 1
    sanitized_item, reason = alpha_view.excluded[0]
    assert reason is ExclusionReason.UNPROVEN
    assert sanitized_item.sighting.proof is None
    assert "beta-only proof" not in repr(alpha_view)
    assert beta_view.excluded == ()

    same_project_other_ticket = make_sighting(registry, "2", repo="acme/factory")
    same_project_mismatch = replace(
        alpha_item,
        sighting=replace(alpha_item.sighting, proof=same_project_other_ticket.sighting.proof),
    )
    same_view = for_project(
        propose([same_project_mismatch], contracts=CONTRACTS, now=T0 + timedelta(days=10)),
        project_id("proj-alpha"),
    )
    assert same_view.excluded[0][1] is ExclusionReason.UNPROVEN
    assert same_view.excluded[0][0].sighting.proof is not None


def test_shared_handoff_comment_retains_distinct_lessons_while_deduplicating_replays(
    registry: ProjectIdentityRegistry,
) -> None:
    missing_qa_items: list[CorrectionSighting] = []
    failed_qa_items: list[CorrectionSighting] = []
    for ticket, day in (("1", 1), ("2", 2)):
        handoff = AcceptedHandoff(
            f"{ticket}00",
            "reviewer",
            f"https://github.com/acme/factory/pull/{ticket}#issuecomment-{ticket}00",
            T0 + timedelta(days=day),
            "a" * 40,
        )
        claims = claims_from_handoff(
            registry,
            "acme/factory",
            ticket,
            handoff,
            [
                Note("observation", "Missing QA report bypassed review gate"),
                Note("proof", "pytest tests/test_review_gate.py -k missing_qa passed"),
                Note("observation", "Failed QA report bypassed review gate"),
                Note("proof", "pytest tests/test_review_gate.py -k failed_qa passed"),
            ],
        )
        missing_qa_items.append(
            CorrectionSighting(Sighting("review.missing-qa", claims[0], claims[1], GATE_DEPENDS), make_failure())
        )
        failed_qa_items.append(
            CorrectionSighting(Sighting("review.failed-qa", claims[2], claims[3], GATE_DEPENDS), make_failure())
        )

    combined = propose(missing_qa_items + failed_qa_items, contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert combined.excluded == ()
    assert {c.lesson_key for c in combined.candidates} == {"review.missing-qa", "review.failed-qa"}

    replayed = propose(
        missing_qa_items
        + [
            make_sighting(
                registry,
                "3",
                lesson_key="review.missing-qa",
                statement="Missing QA report bypassed review gate",
                comment_id="100",
                url=missing_qa_items[0].sighting.observation.source.url,
            )
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert len(replayed.candidates) == 1
    assert [(s.sighting.observation.scope.ticket_id, r) for s, r in replayed.excluded] == [("3", ExclusionReason.REPLAY)]


def test_distinct_product_judgments_preserved_across_candidate_review_and_render(
    registry: ProjectIdentityRegistry,
) -> None:
    q1 = ProductJudgment("Allow docs exemptions?", ("Require QA always", "Allow docs exemptions"))
    q2 = ProductJudgment("Who signs off?", ("Maintainer", "QA owner"))
    one = make_sighting(registry, "1", failure=make_failure(product_judgment=q1))
    two = make_sighting(registry, "2", failure=make_failure(product_judgment=q2))

    result = propose([one, two], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    [candidate] = result.candidates
    assert candidate.mechanism is PreventionMechanism.PRODUCT_JUDGMENT
    assert candidate.product_judgments == (q1, q2)
    assert candidate.product_judgment == q1

    reordered = propose([two, one], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert reordered.candidates[0].product_judgments == (q1, q2)

    record = to_review_record(candidate, requester_project_id=project_id("proj-alpha"))
    assert [j["question"] for j in record["product_judgments"]] == ["Allow docs exemptions?", "Who signs off?"]
    rendered = render_candidate(candidate, requester_project_id=project_id("proj-alpha"))
    assert "Allow docs exemptions?" in rendered
    assert "Who signs off?" in rendered

    nb1 = ProductJudgment("Should warning text link runbook?", ("Yes", "No"), blocks_demonstration=False)
    nb2 = ProductJudgment("Should metrics tag lane name?", ("Yes", "No"), blocks_demonstration=False)
    [non_blocking] = propose(
        [
            make_sighting(registry, "3", failure=make_failure(product_judgment=nb1)),
            make_sighting(registry, "4", failure=make_failure(product_judgment=nb2)),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    assert non_blocking.mechanism is PreventionMechanism.RUNTIME_TEST
    assert {j.question for j in non_blocking.product_judgments} == {nb1.question, nb2.question}

    demo_nb = run_demonstration(
        non_blocking,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    reopened_with_blocker = reopen_on_recurrence(
        demo_nb,
        [make_sighting(registry, "20", day_offset=20, failure=make_failure(product_judgment=q2))],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert reopened_with_blocker.mechanism is PreventionMechanism.PRODUCT_JUDGMENT
    assert {j.question for j in reopened_with_blocker.product_judgments} == {nb1.question, nb2.question, q2.question}
    with pytest.raises(PreventionError, match="product judgment"):
        run_demonstration(
            reopened_with_blocker,
            run_old=lambda _: (False, "old failed"),
            run_revised=lambda _: (True, "revised passed"),
            run_control=lambda _: (True, "control passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=26),
        )


def test_conflicting_control_and_old_expectations_blocked_in_grouping_and_reopening(
    registry: ProjectIdentityRegistry,
) -> None:
    base_failure = make_failure()
    conflicting_control = replace(
        base_failure,
        control_case=replace(base_failure.control_case, expected="block review-only approval"),
    )

    pair_conflict = propose(
        [make_sighting(registry, "1", failure=base_failure), make_sighting(registry, "2", failure=conflicting_control)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert pair_conflict.candidates == ()
    assert [r for _, r in pair_conflict.excluded] == [ExclusionReason.CONFLICTING, ExclusionReason.CONFLICTING]
    assert {c.reference.ticket_id for c in pair_conflict.contrary_evidence} == {"1", "2"}

    two_vs_one = propose(
        [
            make_sighting(registry, "1", failure=base_failure),
            make_sighting(registry, "2", failure=base_failure),
            make_sighting(registry, "3", failure=conflicting_control),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    [winner] = two_vs_one.candidates
    assert winner.ticket_ids == ("1", "2")
    assert [c.reference.ticket_id for c in winner.contrary_evidence] == ["3"]
    assert [(s.sighting.observation.scope.ticket_id, r) for s, r in two_vs_one.excluded] == [
        ("3", ExclusionReason.CONFLICTING)
    ]

    demonstrated = run_demonstration(
        winner,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    not_reopened = reopen_on_recurrence(
        demonstrated,
        [make_sighting(registry, "20", day_offset=20, failure=conflicting_control)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert not_reopened.status is PreventionStatus.DEMONSTRATED
    assert not_reopened.reopened_by == ()
    assert [c.reference.ticket_id for c in not_reopened.contrary_evidence] == ["3", "20"]

    conflicting_old = replace(
        base_failure,
        old_case=replace(base_failure.old_case, expected="allow missing QA report"),
    )
    old_conflict = propose(
        [make_sighting(registry, "1", failure=base_failure), make_sighting(registry, "2", failure=conflicting_old)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert old_conflict.candidates == ()
    assert {c.reference.ticket_id for c in old_conflict.contrary_evidence} == {"1", "2"}

    other_control = replace(
        base_failure,
        control_case=CheckCase(
            case_id="control-docs-only",
            summary="docs-only PR without QA stays allowed",
            fixture=(("qa_required", "false"), ("docs_only", "true")),
            expected="allow docs-only approval",
        ),
    )
    distinct_controls = propose(
        [make_sighting(registry, "1", failure=base_failure), make_sighting(registry, "2", failure=other_control)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    )
    assert len(distinct_controls.candidates) == 1
    assert distinct_controls.contrary_evidence == ()


def test_relabeled_affected_fixture_rejected_as_control() -> None:
    base = make_failure()
    with pytest.raises(PreventionError, match="distinct from old_case"):
        replace(base, control_case=replace(base.revised_case, case_id="control", summary="control"))

    with pytest.raises(PreventionError, match="distinct from old_case"):
        replace(base, control_case=replace(base.old_case, case_id="control", summary="control", expected="allow"))

    with pytest.raises(PreventionError, match="distinct from old_case"):
        FalsifiableCheck(
            mechanism=PreventionMechanism.RUNTIME_TEST,
            affected_contract=GATE_CONTRACT,
            old_case=base.old_case,
            revised_case=base.revised_case,
            control_case=replace(base.revised_case, case_id="control", summary="control"),
        )


def test_reopened_candidate_requires_fresh_demonstration_after_latest_recurrence(
    registry: ProjectIdentityRegistry,
) -> None:
    [candidate] = propose(
        [make_sighting(registry, "1"), make_sighting(registry, "2")],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    original = run_demonstration(
        candidate,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    assert original.demonstration is not None

    ticket_20 = make_sighting(registry, "20", day_offset=20)
    reopened = reopen_on_recurrence(original, [ticket_20], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert reopened.status is PreventionStatus.REOPENED

    with pytest.raises(PreventionError, match="latest recurrence"):
        mark_demonstrated(reopened, original.demonstration, contracts=CONTRACTS)

    with pytest.raises(PreventionError, match="latest recurrence"):
        run_demonstration(
            reopened,
            run_old=lambda _: (False, "old failed"),
            run_revised=lambda _: (True, "revised passed"),
            run_control=lambda _: (True, "control passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=20),
        )

    ticket_25 = make_sighting(registry, "25", day_offset=25)
    reopened_again = reopen_on_recurrence(reopened, [ticket_25], contracts=CONTRACTS, now=T0 + timedelta(days=26))
    assert [ref.ticket_id for ref in reopened_again.reopened_by] == ["20", "25"]

    with pytest.raises(PreventionError, match="latest recurrence"):
        run_demonstration(
            reopened_again,
            run_old=lambda _: (False, "old failed"),
            run_revised=lambda _: (True, "revised passed"),
            run_control=lambda _: (True, "control passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=22),
        )

    fresh = run_demonstration(
        reopened_again,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "fresh fix passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=26),
    )
    assert fresh.status is PreventionStatus.DEMONSTRATED
    assert fresh.demonstration is not None
    assert fresh.demonstration.demonstrated_at == T0 + timedelta(days=26)


def test_reopening_checks_all_supporting_fixtures_and_records_contrary_evidence(
    registry: ProjectIdentityRegistry,
) -> None:
    base_failure = make_failure()
    other_control = replace(
        base_failure,
        control_case=CheckCase(
            case_id="control-docs-only",
            summary="docs-only PR without QA stays allowed",
            fixture=(("qa_required", "false"), ("docs_only", "true")),
            expected="allow docs-only approval",
        ),
    )
    conflicting_other_control = replace(
        other_control,
        control_case=replace(other_control.control_case, expected="block docs-only approval"),
    )

    for first, second in ((base_failure, other_control), (other_control, base_failure)):
        [cand] = propose(
            [make_sighting(registry, "1", failure=first), make_sighting(registry, "2", failure=second)],
            contracts=CONTRACTS,
            now=T0 + timedelta(days=10),
        ).candidates
        demo = run_demonstration(
            cand,
            run_old=lambda _: (False, "old failed"),
            run_revised=lambda _: (True, "revised passed"),
            run_control=lambda _: (True, "control passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=12),
        )
        t20 = make_sighting(registry, "20", day_offset=20, failure=conflicting_other_control)
        after = reopen_on_recurrence(demo, [t20], contracts=CONTRACTS, now=T0 + timedelta(days=25))
        assert after.status is PreventionStatus.DEMONSTRATED
        assert after.reopened_by == ()
        assert [(c.reference.ticket_id, c.reason) for c in after.contrary_evidence] == [
            ("20", "conflicting-expected-behavior")
        ]
        record = to_review_record(after, requester_project_id=project_id("proj-alpha"))
        assert [c["ticket_id"] for c in record["contrary_evidence"]] == ["20"]
        assert "ticket #20 [conflicting-expected-behavior]" in render_candidate(
            after, requester_project_id=project_id("proj-alpha")
        )

        repeated = reopen_on_recurrence(after, [t20], contracts=CONTRACTS, now=T0 + timedelta(days=25))
        assert [c.reference.ticket_id for c in repeated.contrary_evidence] == ["20"]

    [cand] = propose(
        [make_sighting(registry, "1", failure=base_failure), make_sighting(registry, "2", failure=other_control)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=10),
    ).candidates
    demo = run_demonstration(
        cand,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )

    third_control = replace(
        base_failure,
        control_case=CheckCase(
            case_id="control-hotfix",
            summary="hotfix lane without QA requirement stays allowed",
            fixture=(("qa_required", "false"), ("lane", "hotfix")),
            expected="allow hotfix approval",
        ),
    )
    conflicting_third = replace(
        third_control,
        control_case=replace(third_control.control_case, expected="block hotfix approval"),
    )
    batch_conflict = reopen_on_recurrence(
        demo,
        [
            make_sighting(registry, "30", day_offset=20, failure=third_control),
            make_sighting(registry, "31", day_offset=21, failure=conflicting_third),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert batch_conflict.status is PreventionStatus.DEMONSTRATED
    assert batch_conflict.reopened_by == ()
    assert [c.reference.ticket_id for c in batch_conflict.contrary_evidence] == ["30", "31"]

    reopened_with_third = reopen_on_recurrence(
        demo,
        [make_sighting(registry, "21", day_offset=20, failure=third_control)],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert reopened_with_third.status is PreventionStatus.REOPENED
    assert [ref.ticket_id for ref in reopened_with_third.reopened_by] == ["21"]

    later_conflict = reopen_on_recurrence(
        reopened_with_third,
        [
            make_sighting(registry, "22", day_offset=22, failure=conflicting_third),
            make_sighting(registry, "23", day_offset=23, statement="Different behavior for same lesson"),
            make_sighting(registry, "24", day_offset=24, contrary=True),
        ],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=26),
    )
    assert [ref.ticket_id for ref in later_conflict.reopened_by] == ["21"]
    assert [(c.reference.ticket_id, c.reason) for c in later_conflict.contrary_evidence] == [
        ("22", "conflicting-expected-behavior"),
        ("23", "disagreeing-observation"),
        ("24", "contrary-example"),
    ]


def test_replayed_proof_cannot_establish_recurrence_across_tickets(
    registry: ProjectIdentityRegistry,
) -> None:
    a = make_sighting(registry, "1")
    b = make_sighting(registry, "2")
    assert a.sighting.proof is not None
    replayed_proof = replace(a.sighting.proof, scope=b.sighting.observation.scope)
    b_replayed = replace(b, sighting=replace(b.sighting, proof=replayed_proof))

    for items in ([a, b_replayed], [b_replayed, a]):
        res = propose(items, contracts=CONTRACTS, now=T0 + timedelta(days=10))
        assert res.candidates == ()
        assert dict((s.sighting.observation.scope.ticket_id, r) for s, r in res.excluded) == {
            "1": ExclusionReason.ISOLATED,
            "2": ExclusionReason.REPLAY,
        }

    reminted_proof = replace(replayed_proof, claim_id=claim_id("tm-fresh-proof-claim-id-2026"))
    b_reminted_source = replace(b, sighting=replace(b.sighting, proof=reminted_proof))
    res_source = propose([a, b_reminted_source], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert res_source.candidates == ()
    assert dict((s.sighting.observation.scope.ticket_id, r) for s, r in res_source.excluded) == {
        "1": ExclusionReason.ISOLATED,
        "2": ExclusionReason.REPLAY,
    }

    [cand] = propose([a, b], contracts=CONTRACTS, now=T0 + timedelta(days=10)).candidates
    demo = run_demonstration(
        cand,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    t20 = make_sighting(registry, "20", day_offset=20)
    t20_reminted_proof = replace(
        a.sighting.proof,
        claim_id=claim_id("tm-fresh-proof-claim-id-2027"),
        scope=t20.sighting.observation.scope,
    )
    t20_replayed = replace(t20, sighting=replace(t20.sighting, proof=t20_reminted_proof))
    still_demo = reopen_on_recurrence(demo, [t20_replayed], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert still_demo.status is PreventionStatus.DEMONSTRATED
    assert still_demo.reopened_by == ()

    shared_missing: list[CorrectionSighting] = []
    shared_failed: list[CorrectionSighting] = []
    for ticket, day in (("10", 1), ("11", 2)):
        handoff = AcceptedHandoff(
            f"{ticket}00",
            "reviewer",
            f"https://github.com/acme/factory/pull/{ticket}#issuecomment-{ticket}00",
            T0 + timedelta(days=day),
            "a" * 40,
        )
        obs_missing, obs_failed, shared_proof = claims_from_handoff(
            registry,
            "acme/factory",
            ticket,
            handoff,
            [
                Note("observation", "Missing QA report bypassed review gate"),
                Note("observation", "Failed QA report bypassed review gate"),
                Note("proof", "pytest tests/test_review_gate.py passed"),
            ],
        )
        shared_missing.append(
            CorrectionSighting(Sighting("review.missing-qa", obs_missing, shared_proof, GATE_DEPENDS), make_failure())
        )
        shared_failed.append(
            CorrectionSighting(Sighting("review.failed-qa", obs_failed, shared_proof, GATE_DEPENDS), make_failure())
        )
    shared_result = propose(shared_missing + shared_failed, contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert shared_result.excluded == ()
    assert {c.lesson_key for c in shared_result.candidates} == {"review.missing-qa", "review.failed-qa"}


def test_fresh_contrary_and_conflicting_evidence_on_known_tickets_preserved(
    registry: ProjectIdentityRegistry,
) -> None:
    base_failure = make_failure()
    other_control = replace(
        base_failure,
        control_case=CheckCase(
            case_id="control-docs-only",
            summary="docs-only PR without QA stays allowed",
            fixture=(("qa_required", "false"), ("docs_only", "true")),
            expected="allow docs-only approval",
        ),
    )
    conflicting_other_control = replace(
        other_control,
        control_case=replace(other_control.control_case, expected="block docs-only approval"),
    )

    for first, second in ((base_failure, other_control), (other_control, base_failure)):
        t1 = make_sighting(registry, "1", failure=first)
        t2 = make_sighting(registry, "2", failure=second)
        t2_contrary = make_sighting(
            registry,
            "2",
            day_offset=21,
            comment_id="99999",
            head="b" * 40,
            contrary=True,
            statement="Docs-only approvals must be blocked",
            failure=conflicting_other_control,
        )
        t2_contrary_second = make_sighting(
            registry,
            "2",
            day_offset=22,
            comment_id="99996",
            head="c" * 40,
            contrary=True,
            statement="Docs-only approvals must be blocked",
            failure=conflicting_other_control,
        )

        proposed = propose([t1, t2, t2_contrary, t2_contrary_second], contracts=CONTRACTS, now=T0 + timedelta(days=25))
        [prop_cand] = proposed.candidates
        assert [(c.reference.ticket_id, c.reference.locator, c.reason) for c in prop_cand.contrary_evidence] == [
            ("2", t2_contrary.sighting.observation.source.url, "contrary-example"),
            ("2", t2_contrary_second.sighting.observation.source.url, "contrary-example"),
        ]

        [cand] = propose([t1, t2], contracts=CONTRACTS, now=T0 + timedelta(days=10)).candidates
        demo = run_demonstration(
            cand,
            run_old=lambda _: (False, "old failed"),
            run_revised=lambda _: (True, "revised passed"),
            run_control=lambda _: (True, "control passed"),
            contracts=CONTRACTS,
            observed_at=T0 + timedelta(days=12),
        )
        after_contrary = reopen_on_recurrence(demo, [t2_contrary], contracts=CONTRACTS, now=T0 + timedelta(days=25))
        assert after_contrary.status is PreventionStatus.DEMONSTRATED
        assert after_contrary.reopened_by == ()
        assert [(c.reference.ticket_id, c.reference.locator, c.reason) for c in after_contrary.contrary_evidence] == [
            ("2", t2_contrary.sighting.observation.source.url, "contrary-example")
        ]

        deduped = reopen_on_recurrence(
            after_contrary,
            [t2_contrary, t2_contrary_second],
            contracts=CONTRACTS,
            now=T0 + timedelta(days=25),
        )
        assert [c.reference.locator for c in deduped.contrary_evidence] == [
            t2_contrary.sighting.observation.source.url,
            t2_contrary_second.sighting.observation.source.url,
        ]

        t2_disagree = make_sighting(
            registry,
            "2",
            day_offset=23,
            comment_id="99998",
            head="d" * 40,
            statement="Docs-only approvals must be blocked",
            failure=base_failure,
        )
        t2_conflict = make_sighting(
            registry,
            "2",
            day_offset=24,
            comment_id="99997",
            head="e" * 40,
            failure=conflicting_other_control,
        )
        t2_positive_followup = make_sighting(
            registry,
            "2",
            day_offset=24,
            comment_id="99995",
            head="f" * 40,
            failure=second,
        )
        after_more = reopen_on_recurrence(
            deduped,
            [t2_disagree, t2_conflict, t2_positive_followup],
            contracts=CONTRACTS,
            now=T0 + timedelta(days=25),
        )
        assert after_more.status is PreventionStatus.DEMONSTRATED
        assert after_more.reopened_by == ()
        assert [(c.reference.ticket_id, c.reason) for c in after_more.contrary_evidence] == [
            ("2", "contrary-example"),
            ("2", "contrary-example"),
            ("2", "disagreeing-observation"),
            ("2", "conflicting-expected-behavior"),
        ]

    t1 = make_sighting(registry, "1", failure=base_failure)
    t2 = make_sighting(registry, "2", failure=other_control)
    t2_conflict = make_sighting(
        registry,
        "2",
        day_offset=21,
        comment_id="99997",
        head="b" * 40,
        failure=conflicting_other_control,
    )
    propose_same_ticket_conflict = propose([t1, t2, t2_conflict], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert propose_same_ticket_conflict.candidates == ()
    assert [c.reference.locator for c in propose_same_ticket_conflict.contrary_evidence] == [
        t1.sighting.observation.source.url,
        t2.sighting.observation.source.url,
        t2_conflict.sighting.observation.source.url,
    ]

    t3 = make_sighting(registry, "3", failure=base_failure)
    propose_with_winner = propose([t1, t3, t2, t2_conflict], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    [winner] = propose_with_winner.candidates
    assert winner.ticket_ids == ("1", "3")
    assert [c.reference.locator for c in winner.contrary_evidence] == [
        t2.sighting.observation.source.url,
        t2_conflict.sighting.observation.source.url,
    ]

    t1_reminted = replace(
        t1,
        sighting=replace(
            t1.sighting,
            observation=replace(t1.sighting.observation, claim_id=claim_id("tm-reminted-same-ticket-obs-1")),
            proof=replace(t1.sighting.proof, claim_id=claim_id("tm-reminted-same-ticket-proof-1")),
        ),
    )
    reminted_same_ticket = propose([t1, t1_reminted, t2], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert len(reminted_same_ticket.candidates) == 1
    assert len(reminted_same_ticket.candidates[0].source_references) == 2
    assert [(s.sighting.observation.scope.ticket_id, r) for s, r in reminted_same_ticket.excluded] == [
        ("1", ExclusionReason.REPLAY)
    ]

    [cand] = propose([t1, t2], contracts=CONTRACTS, now=T0 + timedelta(days=10)).candidates
    demo = run_demonstration(
        cand,
        run_old=lambda _: (False, "old failed"),
        run_revised=lambda _: (True, "revised passed"),
        run_control=lambda _: (True, "control passed"),
        contracts=CONTRACTS,
        observed_at=T0 + timedelta(days=12),
    )
    third_control = replace(
        base_failure,
        control_case=CheckCase(
            case_id="control-hotfix",
            summary="hotfix lane without QA requirement stays allowed",
            fixture=(("qa_required", "false"), ("lane", "hotfix")),
            expected="allow hotfix approval",
        ),
    )
    conflicting_third = replace(
        third_control,
        control_case=replace(third_control.control_case, expected="block hotfix approval"),
    )
    t30_a = make_sighting(registry, "30", day_offset=20, comment_id="3000", failure=third_control)
    t30_b = make_sighting(registry, "30", day_offset=21, comment_id="3001", head="b" * 40, failure=conflicting_third)
    same_new_ticket_conflict = reopen_on_recurrence(demo, [t30_a, t30_b], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert same_new_ticket_conflict.status is PreventionStatus.DEMONSTRATED
    assert same_new_ticket_conflict.reopened_by == ()
    assert [c.reference.locator for c in same_new_ticket_conflict.contrary_evidence] == [
        t30_a.sighting.observation.source.url,
        t30_b.sighting.observation.source.url,
    ]

    t20_contrary = make_sighting(
        registry,
        "20",
        day_offset=15,
        comment_id="2000",
        contrary=True,
        statement="Docs-only approvals must be blocked",
    )
    after_t20_contrary = reopen_on_recurrence(demo, [t20_contrary], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    t20_positive = make_sighting(registry, "20", day_offset=20, comment_id="2001", head="b" * 40, failure=base_failure)
    reopened_t20 = reopen_on_recurrence(
        after_t20_contrary,
        [t20_positive],
        contracts=CONTRACTS,
        now=T0 + timedelta(days=25),
    )
    assert reopened_t20.status is PreventionStatus.REOPENED
    assert [ref.ticket_id for ref in reopened_t20.reopened_by] == ["20"]
    assert [c.reference.locator for c in reopened_t20.contrary_evidence] == [
        t20_contrary.sighting.observation.source.url
    ]

    t31_a = make_sighting(registry, "31", day_offset=20, comment_id="3100", failure=base_failure)
    t31_b = make_sighting(registry, "31", day_offset=21, comment_id="3101", head="b" * 40, failure=base_failure)
    reopened_once = reopen_on_recurrence(demo, [t31_a, t31_b], contracts=CONTRACTS, now=T0 + timedelta(days=25))
    assert reopened_once.status is PreventionStatus.REOPENED
    assert [ref.locator for ref in reopened_once.reopened_by] == [t31_a.sighting.observation.source.url]
