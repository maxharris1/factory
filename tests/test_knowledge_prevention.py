from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib.knowledge_claims import ClaimState, UnauthorizedScopeError
from lib.knowledge_prevention import (
    CaseOutcome,
    CheckCase,
    CorrectionSighting,
    DemonstrationRecord,
    ExclusionReason,
    FailureExample,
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
