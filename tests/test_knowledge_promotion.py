from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib.knowledge_claims import (
    AuthorityViolationError,
    ClaimAuthority,
    ClaimResolutionQuery,
    ClaimSource,
    ClaimState,
    resolve_claims,
)
from lib.knowledge_promotion import (
    LocalReason,
    PromotionError,
    ProposalStatus,
    Sighting,
    accept,
    correct,
    invalidate,
    propose,
)
from lib.project_identity import ProjectIdentityRegistry
from lib.ticket_memory import AcceptedHandoff, Note, claims_from_handoff

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
CONTRACTS = {"lib/parser.py:parse": "sha256:" + "1" * 64}
DEPENDS = tuple(CONTRACTS.items())
KEY = "parser.empty-rows"
BEHAVIOR = "The parser drops empty rows"


@pytest.fixture
def registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha").register_project("proj-beta")
    reg = reg.bind_repo("proj-alpha", "acme/web", repo_id="gh-100")
    return reg.bind_repo("proj-beta", "other/web", repo_id="gh-200")


def sighting(
    registry: ProjectIdentityRegistry,
    ticket: str,
    *,
    repo: str = "acme/web",
    kind: str = "observation",
    proven: bool = True,
    text: str = BEHAVIOR,
    contracts: tuple[tuple[str, str], ...] = DEPENDS,
    lesson_key: str = KEY,
) -> Sighting:
    url = f"https://github.com/{repo}/pull/{ticket}#issuecomment-{ticket}00"
    handoff = AcceptedHandoff(f"{ticket}00", "builder", url, T0 + timedelta(days=int(ticket)), "a" * 40)
    notes = [Note(kind, text)] + ([Note("proof", "pytest tests/test_parser.py passed")] if proven else [])
    claims = claims_from_handoff(registry, repo, ticket, handoff, notes)
    return Sighting(lesson_key, claims[0], claims[1] if proven else None, contracts)


def human(ref: str = "decision-1") -> ClaimSource:
    return ClaimSource("human_decision", "max", ref, T0 + timedelta(days=30), f"https://example.test/{ref}")


def test_repeated_proven_observation_yields_one_candidate(registry: ProjectIdentityRegistry) -> None:
    sightings = [sighting(registry, t) for t in ("1", "2", "3")]
    result = propose(sightings, contracts=CONTRACTS)
    assert result.local == ()
    [proposal] = result.proposals
    assert proposal.status is ProposalStatus.PROPOSED
    assert (proposal.lesson_key, proposal.statement, proposal.ticket_ids) == (KEY, BEHAVIOR, ("1", "2", "3"))
    assert proposal.contracts == DEPENDS
    assert [e.locator for e in proposal.evidence] == [s.observation.source.url for s in sightings]
    assert all(s.proof is not None and s.proof.claim_id in e.summary for s, e in zip(sightings, proposal.evidence))
    again = propose([*reversed(sightings), sighting(registry, "4")], contracts=CONTRACTS)
    assert [p.proposal_id for p in again.proposals] == [proposal.proposal_id]


@pytest.mark.parametrize(
    ("sightings", "reason"),
    [
        (lambda r: [sighting(r, "1")], LocalReason.ISOLATED),
        (lambda r: [sighting(r, "1"), sighting(r, "1")], LocalReason.ISOLATED),
        (lambda r: [sighting(r, "1"), sighting(r, "2", repo="other/web")], LocalReason.ISOLATED),
        (lambda r: [sighting(r, "1", proven=False), sighting(r, "2", proven=False)], LocalReason.UNPROVEN),
        (lambda r: [sighting(r, "1", kind="decision"), sighting(r, "2", kind="decision")], LocalReason.INFERRED),
        (
            lambda r: [sighting(r, "1", contracts=(("lib/parser.py:parse", "sha256:" + "0" * 64),))] * 2,
            LocalReason.STALE_CONTRACT,
        ),
    ],
    ids=["single-ticket", "same-ticket-twice", "across-projects", "no-proof", "inferred", "stale-contract"],
)
def test_guesses_stay_local(registry: ProjectIdentityRegistry, sightings, reason: LocalReason) -> None:
    given = sightings(registry)
    result = propose(given, contracts=CONTRACTS)
    assert result.proposals == ()
    assert [r for _, r in result.local] == [reason] * len(given)


def test_proof_from_another_ticket_does_not_count(registry: ProjectIdentityRegistry) -> None:
    one, two = sighting(registry, "1"), sighting(registry, "2")
    borrowed = replace(two, proof=one.proof)
    result = propose([one, borrowed], contracts=CONTRACTS)
    assert result.proposals == ()
    assert dict((s.observation.claim_id, r) for s, r in result.local)[borrowed.observation.claim_id] is (
        LocalReason.UNPROVEN
    )


def test_changed_contract_invalidates_dependent_proposals(registry: ProjectIdentityRegistry) -> None:
    cli = (("lib/cli.py:main", "sha256:" + "2" * 64),)
    current = {**CONTRACTS, **dict(cli)}
    sightings = [sighting(registry, t) for t in ("1", "2")] + [
        sighting(registry, t, contracts=cli, lesson_key="cli.exit-code") for t in ("5", "6")
    ]
    proposals = propose(sightings, contracts=current).proposals
    assert len(proposals) == 2
    changed = {**current, "lib/parser.py:parse": "sha256:" + "3" * 64}
    after = {p.lesson_key: p.status for p in invalidate(proposals, contracts=changed)}
    assert after == {KEY: ProposalStatus.INVALIDATED, "cli.exit-code": ProposalStatus.PROPOSED}
    with pytest.raises(PromotionError):
        accept(next(p for p in invalidate(proposals, contracts=changed) if p.lesson_key == KEY), human())


def test_acceptance_needs_a_human_decision(registry: ProjectIdentityRegistry) -> None:
    [proposal] = propose([sighting(registry, "1"), sighting(registry, "2")], contracts=CONTRACTS).proposals
    for kind in ("agent_inference", "test_proof"):
        with pytest.raises(AuthorityViolationError):
            accept(proposal, ClaimSource(kind, "builder", "handoff-9", T0 + timedelta(days=30)))
    claim = accept(proposal, human())
    assert (claim.scope.kind, claim.scope.project_id, claim.claim_key) == ("project", proposal.project_id, KEY)
    assert claim.authority is ClaimAuthority.VERIFIED_FACT
    assert claim.evidence == proposal.evidence


def test_inferred_preference_cannot_become_binding(registry: ProjectIdentityRegistry) -> None:
    preference = sighting(registry, "1", kind="decision", text="Prefer dataclasses over dicts").observation
    assert preference.authority is ClaimAuthority.INFERRED_PREFERENCE
    for kind in ("agent_inference", "qa_evidence"):
        agent = ClaimSource(kind, "builder", "handoff-9", T0 + timedelta(days=30))
        with pytest.raises(AuthorityViolationError):
            correct(preference, "Always use dataclasses", agent, claim_id_value="pref-2")


def test_authorized_correction_supersedes_with_lineage(registry: ProjectIdentityRegistry) -> None:
    [proposal] = propose([sighting(registry, "1"), sighting(registry, "2")], contracts=CONTRACTS).proposals
    lesson = accept(proposal, human())
    agent = ClaimSource("test_proof", "builder", "handoff-9", T0 + timedelta(days=31))
    with pytest.raises(AuthorityViolationError):
        correct(lesson, "The parser keeps empty rows", agent, claim_id_value="lesson-fix")

    old, new = correct(lesson, "The parser keeps empty rows", human("decision-2"), claim_id_value="lesson-fix")
    assert (old.state, old.superseded_by) == (ClaimState.SUPERSEDED, new.claim_id)
    assert new.supersedes == (lesson.claim_id,)
    assert (new.claim_key, new.scope, new.revision.version) == (lesson.claim_key, lesson.scope, 2)
    assert new.evidence[0].locator == "https://example.test/decision-2"

    query = ClaimResolutionQuery(requester_repo="acme/web")
    result = resolve_claims([old, new], registry=registry, query=query, now=T0 + timedelta(days=40))
    assert result.effective_for(KEY) == new
    assert [w.claim.claim_id for w in result.superseded] == [lesson.claim_id]


def test_authorized_correction_preserves_expiry(registry: ProjectIdentityRegistry) -> None:
    [proposal] = propose([sighting(registry, "1"), sighting(registry, "2")], contracts=CONTRACTS).proposals
    expires_at = T0 + timedelta(days=60)
    lesson = replace(accept(proposal, human()), expires_at=expires_at)

    old, new = correct(lesson, "The parser keeps empty rows", human("decision-2"), claim_id_value="lesson-exp-fix")
    assert new.expires_at == expires_at

    query = ClaimResolutionQuery(requester_repo="acme/web")
    assert resolve_claims([old, new], registry=registry, query=query, now=T0 + timedelta(days=59)).effective_for(KEY) == new
    assert resolve_claims([old, new], registry=registry, query=query, now=expires_at).effective_for(KEY) is None


def test_only_tickets_agreeing_on_the_behavior_count(registry: ProjectIdentityRegistry) -> None:
    one = sighting(registry, "1")
    keeps = "The parser keeps empty rows"
    given = [one, sighting(registry, "2", text=keeps), sighting(registry, "3", text=keeps)]
    result = propose(given, contracts=CONTRACTS)
    [proposal] = result.proposals
    assert (proposal.statement, proposal.ticket_ids) == (keeps, ("2", "3"))
    assert one.observation.source.url not in [e.locator for e in proposal.evidence]
    assert [(s.observation.claim_id, r) for s, r in result.local] == [(one.observation.claim_id, LocalReason.ISOLATED)]

    pair = propose([one, sighting(registry, "2", text=keeps)], contracts=CONTRACTS)
    assert pair.proposals == ()
    assert [r for _, r in pair.local] == [LocalReason.ISOLATED] * 2


def test_behaviors_differing_only_in_case_or_spacing_do_not_agree(registry: ProjectIdentityRegistry) -> None:
    a = 'The parser emits "OK", never "ok".'
    b = 'The parser emits "ok", never "OK".'
    given = [sighting(registry, str(i), text=t) for i, t in enumerate([a, b, b], 1)]
    [proposal] = propose(given, contracts=CONTRACTS).proposals
    assert (proposal.statement, proposal.ticket_ids) == (b, ("2", "3"))
    assert propose(given[:2], contracts=CONTRACTS).proposals == ()

    spaced = [sighting(registry, "1", text='Logs "a  b"'), sighting(registry, "2", text='Logs "a b"')]
    assert propose(spaced, contracts=CONTRACTS).proposals == ()


def test_conflicting_recurring_behaviors_stay_local(registry: ProjectIdentityRegistry) -> None:
    keeps = "The parser keeps empty rows"
    given = [sighting(registry, "1"), sighting(registry, "2")]
    given += [sighting(registry, t, text=keeps) for t in ("3", "4")]
    result = propose(given, contracts=CONTRACTS)
    assert result.proposals == ()
    assert [r for _, r in result.local] == [LocalReason.CONFLICTING] * 4


def test_proof_from_another_revision_does_not_count(registry: ProjectIdentityRegistry) -> None:
    one, two = sighting(registry, "1"), sighting(registry, "2")
    earlier = AcceptedHandoff("190", "builder", "https://github.com/acme/web/pull/2#issuecomment-190", T0, "b" * 40)
    [old_proof] = claims_from_handoff(registry, "acme/web", "2", earlier, [Note("proof", "pytest passed")])
    result = propose([one, replace(two, proof=old_proof)], contracts=CONTRACTS)
    assert result.proposals == ()
    assert dict((s.observation.claim_id, r) for s, r in result.local)[two.observation.claim_id] is LocalReason.UNPROVEN


@pytest.mark.parametrize(
    "spoil",
    [
        lambda s: replace(s, proof=replace(s.proof, state=ClaimState.REVOKED)),
        lambda s: replace(s, proof=replace(s.proof, state=ClaimState.EXPIRED)),
        lambda s: replace(s, observation=replace(s.observation, state=ClaimState.REVOKED)),
        lambda s: replace(s, observation=replace(s.observation, expires_at=T0 + timedelta(days=3))),
        lambda s: replace(s, proof=replace(s.proof, expires_at=T0 + timedelta(days=3))),
    ],
    ids=["revoked-proof", "expired-state-proof", "revoked-observation", "expired-observation", "expired-proof"],
)
def test_inactive_or_expired_support_does_not_count(registry: ProjectIdentityRegistry, spoil) -> None:
    one, two = sighting(registry, "1"), spoil(sighting(registry, "2"))
    result = propose([one, two], contracts=CONTRACTS, now=T0 + timedelta(days=10))
    assert result.proposals == ()
    assert dict((s.observation.claim_id, r) for s, r in result.local)[two.observation.claim_id] is LocalReason.INACTIVE
    before_expiry = propose([one, two], contracts=CONTRACTS, now=T0 + timedelta(days=2, hours=12))
    assert len(before_expiry.proposals) == (1 if two.observation.state is two.proof.state is ClaimState.ACTIVE else 0)
