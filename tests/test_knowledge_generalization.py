from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import knowledge_store
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimId,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    WithheldReason,
)
from lib.knowledge_generalization import (
    EligibilityError,
    GeneralizationApproval,
    GeneralizationCandidate,
    OriginAuditRecord,
    OriginPrivacyContext,
    PreferenceNotGeneralizableError,
    ProposalStatus,
    RevocationConflictError,
    RevocationRequest,
    RevokedLessonError,
    SanitizationError,
    lookup_origin_link,
    propose_generalization,
    publish_general_lesson,
    revoke_general_lesson,
    verify_sanitized,
)
from lib.knowledge_retrieval import RetrievalRequest, rebuild_index, retrieve
from lib.knowledge_store import KnowledgeStore, claim_fingerprint
from lib.orch_yml import OrchConfig
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, project_id
from lib.project_manifest import (
    MANIFEST_VERSION,
    ManifestRepo,
    ProductSource,
    ProjectManifest,
    Tracker,
    TrustedSettings,
    Verification,
)
from lib.role_context import select_knowledge

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
RECORDED = NOW - timedelta(days=2)
ORIGIN = project_id("acme-billing")
OTHER = project_id("beta-orders")
ORIGIN_REPO = "acme/billing-api"
FORMER_REPO = "acmecorp/billing-core"
OTHER_REPO = "beta/orders-api"
LINEAR_ID = "lin-proj-77aa"
REVIEWER = "rev-owner"
PRIVATE_COPY = "Project Bluefin launch"
EMAIL = "dana.lee@acme.example"
ACTOR = "danalee"
HANDLE = "@dlee-acme"
LESSON_WORDS = "exponential backoff jitter retries"


def _git_repo(root: Path, name: str) -> str:
    repo = root / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "retry.py").write_text("def backoff(attempt):\n    return 2 ** attempt\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.test", "commit", "-qm", "init"], check=True
    )
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


@dataclass
class World:
    trusted: TrustedSettings
    manifest: ProjectManifest
    store: KnowledgeStore
    index: Path
    source: KnowledgeClaim
    other: KnowledgeClaim
    sha: str
    privacy: OriginPrivacyContext


def _registry() -> ProjectIdentityRegistry:
    registry = ProjectIdentityRegistry.empty().register_project(ORIGIN)
    registry = registry.bind_repo(ORIGIN, FORMER_REPO, trusted_ref="main", linear_project_ids=(LINEAR_ID,))
    registry = registry.rename_repo(FORMER_REPO, ORIGIN_REPO)
    registry = registry.register_project(OTHER)
    return registry.bind_repo(OTHER, OTHER_REPO, trusted_ref="main")


def _claim(cid: str, scope: ClaimScope, key: str, statement: str, sha: str, **overrides) -> KnowledgeClaim:
    fields = dict(
        claim_id=cid,
        scope=scope,
        claim_key=key,
        statement=statement,
        source=ClaimSource(
            kind="test_proof",
            actor=ACTOR,
            ref=f"{ORIGIN_REPO}#4512",
            recorded_at=RECORDED,
            url=f"https://github.com/{ORIGIN_REPO}/pull/4512",
        ),
        authority=ClaimAuthority.VERIFIED_FACT,
        revision=ClaimRevision(version=1, git_sha=sha, ref="main"),
        evidence=(
            ClaimEvidence(
                kind="test_run",
                locator=f"https://ci.acme.example/{ORIGIN_REPO}/runs/9931",
                summary="retry suite passed",
                observed_at=RECORDED,
            ),
        ),
    )
    fields.update(overrides)
    return KnowledgeClaim(**fields)


@pytest.fixture
def world(tmp_path: Path) -> World:
    sha = _git_repo(tmp_path / "repos", ORIGIN_REPO)
    other_sha = _git_repo(tmp_path / "repos", OTHER_REPO)
    registry = _registry()
    origin_key = registry.resolve_binding(ORIGIN_REPO).repo_key
    statement = (
        f"In {ORIGIN_REPO} (formerly {FORMER_REPO}, Linear {LINEAR_ID}, ticket ACME-4512 / #4512), "
        f"use {LESSON_WORDS} capped at 30s for flaky upstream calls; fixed in {sha[:10]} by {HANDLE} "
        f"({EMAIL}, {ACTOR}) under {PRIVATE_COPY}. Notes in /home/{ACTOR}/notes/retry.md, see "
        f"[the run](https://ci.acme.example/runs/9931) and github.com/{ORIGIN_REPO}/pull/4512 "
        f"for {ORIGIN}. SHA-256 digests stay UTF-8 safe."
    )
    source = _claim(
        "acme-claim-7", ClaimScope.for_project(ORIGIN, repo_key=origin_key),
        "acme-billing.billing-api.retry.backoff", statement, sha,
    )
    other = _claim(
        "beta-claim-1", ClaimScope.for_project(OTHER), "orders.retry.queue",
        f"Orders queue drains with {LESSON_WORDS} disabled.", other_sha,
        source=ClaimSource(kind="test_proof", actor="bob", ref="beta run", recorded_at=RECORDED),
    )
    db = tmp_path / "orch.db"
    with closing(sqlite3.connect(db)) as conn:
        knowledge_store.upgrade(conn)
    store = KnowledgeStore(db)
    store.record(source)
    store.record(other)
    manifest = ProjectManifest(
        version=MANIFEST_VERSION,
        project_id=ORIGIN,
        name="Acme Billing",
        trusted_ref="main",
        repos=(ManifestRepo(repo=ORIGIN_REPO, base="main"),),
        product_source=ProductSource(kind="linear", location=LINEAR_ID),
        tracker=Tracker(kind="linear", linear_project_ids=(LINEAR_ID,)),
        intake=None,
        review_owners=(REVIEWER,),
        verification=Verification(profile="none"),
        capabilities=(),
    )
    return World(
        trusted=TrustedSettings(reviewers=frozenset({REVIEWER}), registry=registry),
        manifest=manifest,
        store=store,
        index=tmp_path / "orch.knowledge.sqlite",
        source=source,
        other=other,
        sha=sha,
        privacy=OriginPrivacyContext(manifest=manifest, private_copy=(PRIVATE_COPY,), user_identifiers=(EMAIL,)),
    )


def _candidate(world: World, **overrides) -> GeneralizationCandidate:
    fields = dict(origin_project_id=ORIGIN, source_claim=world.source, privacy=world.privacy)
    fields.update(overrides)
    return GeneralizationCandidate(**fields)


def _propose(world: World, **overrides):
    return propose_generalization(_candidate(world, **overrides), trusted=world.trusted, store=world.store, now=NOW)


def test_sanitized_proposal_strips_origin_private_urls_and_user_data(world: World):
    draft = _propose(world)
    proposal = draft.proposal
    public = json.dumps(proposal.to_public_dict())

    leaked = [
        ORIGIN, ORIGIN_REPO, FORMER_REPO, "acme", "acmecorp", "billing-api", "billing-core", LINEAR_ID,
        "ACME-4512", "4512", world.sha[:7], PRIVATE_COPY, "Bluefin", EMAIL, ACTOR, HANDLE, "dlee",
        "/home/", "https://", "github.com", "ci.acme.example", "9931", "acme-claim-7",
    ]
    assert [value for value in leaked if value.lower() in public.lower()] == []
    assert proposal.lesson_key == "general.retry.backoff"
    assert LESSON_WORDS in proposal.statement
    assert "SHA-256" in proposal.statement and "UTF-8" in proposal.statement
    assert proposal.status is ProposalStatus.PENDING_REVIEW and proposal.human_review_required
    assert "global-scope" in proposal.protected_reasons
    assert set(proposal.redactions_applied) >= {
        "url", "email", "handle", "home-path", "private-copy", "user-data", "origin-identifier",
        "commit-sha", "ticket-ref",
    }

    link = draft.origin_link
    assert (link.origin_project_id, link.source_claim_id, link.proposal_id) == (
        ORIGIN, "acme-claim-7", proposal.proposal_id,
    )
    assert link.source_revision.git_sha == world.sha and link.source_url == world.source.source.url

    assert _propose(world) == draft
    verify_sanitized(proposal, forbidden_terms=[ORIGIN, ORIGIN_REPO, ACTOR], forbidden_shas=[world.sha])
    with pytest.raises(SanitizationError):
        verify_sanitized(replace(proposal, statement=f"{proposal.statement} {ORIGIN_REPO}"))
    with pytest.raises(SanitizationError):
        verify_sanitized(proposal, forbidden_terms=["backoff"])


def test_protected_key_survives_the_general_prefix(world: World):
    draft = _propose(world, proposed_key="policy.retry.backoff")
    assert draft.proposal.lesson_key == "general.policy.retry.backoff"
    assert {"global-scope", "protected-key:policy."} <= set(draft.proposal.protected_reasons)


@pytest.mark.parametrize(
    "statement",
    [
        "Use backoff; upstream https%3A%2F%2Fgithub.com%2Facme%2Fbilling-api leaks",
        "Use backoff; upstream https:\\u002f\\u002fevil.example leaks",
        "Use backoff with %25252525252525252541 nesting",
        "Use backoff; token ghp_" + "a" * 36 + " was rotated",
        "Use backoff; set password=hunter22 on retry",
        "Use backoff; Authorization: Bearer abcdef123456",
        f"{ORIGIN_REPO} {EMAIL} https://ci.acme.example/x",
    ],
)
def test_rejects_secrets_encoded_smuggling_and_empty_text(world: World, statement: str):
    with pytest.raises(SanitizationError):
        _propose(world, proposed_statement=statement)


def _manifest_with_untrusted_owner(world: World) -> OriginPrivacyContext:
    return OriginPrivacyContext(manifest=replace(world.manifest, review_owners=("mallory",)))


_INELIGIBLE = [
    (lambda w: dict(origin_project_id=project_id("unregistered")), EligibilityError),
    (lambda w: dict(privacy=_manifest_with_untrusted_owner(w)), EligibilityError),
    (lambda w: dict(privacy=OriginPrivacyContext(manifest=replace(w.manifest, project_id=OTHER))),
     EligibilityError),
    (lambda w: dict(kind="product_preference"), PreferenceNotGeneralizableError),
    (lambda w: dict(source_claim=replace(
        w.source, authority=ClaimAuthority.INFERRED_PREFERENCE,
        source=replace(w.source.source, kind="agent_inference"))), PreferenceNotGeneralizableError),
    (lambda w: dict(source_claim=replace(
        w.source, authority=ClaimAuthority.APPROVED_INTENT,
        source=replace(w.source.source, kind="approved_doc"))), PreferenceNotGeneralizableError),
    (lambda w: dict(source_claim=replace(
        w.source, scope=ClaimScope.for_ticket(ORIGIN, "4512"), authority=ClaimAuthority.TICKET_DECISION,
        source=replace(w.source.source, kind="ticket_decision"))), EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, authority=ClaimAuthority.CODE_OBSERVATION)),
     EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, scope=ClaimScope.for_personal("dana"))),
     PreferenceNotGeneralizableError),
    (lambda w: dict(source_claim=replace(w.source, scope=ClaimScope.for_global())), EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, scope=ClaimScope.for_project(OTHER))), EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, claim_key="product.checkout.copy")),
     PreferenceNotGeneralizableError),
    (lambda w: dict(proposed_key="general.preference.tone"), PreferenceNotGeneralizableError),
    (lambda w: dict(proposed_key="onboarding.steps"), PreferenceNotGeneralizableError),
    (lambda w: dict(source_claim=replace(w.source, state=ClaimState.REVOKED)), EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, expires_at=NOW - timedelta(hours=1))), EligibilityError),
    (lambda w: dict(source_claim=replace(w.source, statement="Edited after it was recorded.")),
     EligibilityError),
]


@pytest.mark.parametrize(("change", "error"), _INELIGIBLE)
def test_rejects_ineligible_candidates(world: World, change, error):
    with pytest.raises(error):
        _propose(world, **change(world))


def _snapshot(store: KnowledgeStore) -> list[tuple[str, str]]:
    return [(claim.claim_id, claim_fingerprint(claim)) for claim in store.all_claims()]


def test_unapproved_proposal_absent_from_other_projects(world: World):
    before = _snapshot(world.store)
    draft = _propose(world)
    assert _snapshot(world.store) == before

    rebuild_index(world.index, store=world.store, built_at=NOW)
    origin_query = ClaimResolutionQuery(requester_repo=ORIGIN_REPO)
    other_query = ClaimResolutionQuery(requester_repo=OTHER_REPO)
    hidden = {draft.proposal.proposal_id, world.source.claim_id}
    hidden_text = (draft.proposal.statement, draft.proposal.lesson_key, world.source.statement)

    def read_ids(query):
        result = world.store.read(query, registry=world.trusted.registry, now=NOW)
        return {claim.claim_id for claim in result.active}, [claim.statement for claim in result.active]

    def retrieved(query):
        request = RetrievalRequest(query, "builder", LESSON_WORDS, 4000)
        packet = retrieve(request, index_path=world.index, store=world.store, registry=world.trusted.registry, now=NOW)
        return {fact.ref_id for fact in packet.facts}, [fact.snippet for fact in packet.facts]

    def selected(query):
        knowledge = select_knowledge(
            "build", query=query, text=LESSON_WORDS, index_path=world.index, store=world.store,
            registry=world.trusted.registry, trusted_revisions={}, now=NOW,
        )
        return {fact.ref_id for fact in knowledge.facts}, [fact.snippet for fact in knowledge.facts]

    for lookup in (read_ids, retrieved, selected):
        ids, texts = lookup(other_query)
        assert "beta-claim-1" in ids
        assert not ids & hidden
        assert not [text for text in texts for secret in hidden_text if secret in text or text in secret]
        origin_ids, _ = lookup(origin_query)
        assert "acme-claim-7" in origin_ids and draft.proposal.proposal_id not in origin_ids


def _recorded(world: World, **overrides) -> KnowledgeClaim:
    claim = replace(world.source, claim_id="acme-claim-8", **overrides)
    world.store.record(claim)
    return claim


@pytest.mark.parametrize(
    ("change", "statement", "leaked"),
    [
        (lambda w: dict(privacy=replace(w.privacy, private_copy=("Project Bluefin launch on #4512",))),
         "Use jitter. Project Bluefin launch on #4512", ["Bluefin", "launch on"]),
        (lambda w: dict(privacy=replace(w.privacy, user_identifiers=("@drew_sloan",))),
         "Use jitter. Ask @drew_sloan first.", ["drew", "sloan"]),
        (lambda w: dict(source_claim=_recorded(w, evidence=(replace(
            w.source.evidence[0], locator="https://[2001:db8::1]/runs/83721"),))),
         "Use jitter. Run at https://[2001:db8::1]/runs/83721 passed.", ["2001", "db8", "83721", "runs"]),
        (lambda w: {}, "Use jitter. See https://[2001:db8::2]/x/77 too.", ["2001", "db8", "77"]),
        (lambda w: {}, "Use jitter. Ping @erin_ko on it.", ["erin", "_ko"]),
        (lambda w: {}, "Use jitter. Client 192.0.2.17 called from +1 (415) 555-0123.",
         ["192.0.2.17", "415", "555", "0123"]),
        (lambda w: {}, "Use jitter. Hosts 2001:db8::17 and ::ffff:10.0.0.9 and fe80::1%eth0 retried.",
         ["2001", "db8", "ffff", "10.0.0.9", "fe80"]),
        (lambda w: {}, "Use jitter. Call 415-555-0123 or +44 20 7946 0958.", ["415", "0123", "7946", "0958"]),
        (lambda w: {}, r"Use jitter. Notes in C:\Users\Drew Sloan\Documents\notes now.",
         ["Drew", "Sloan", "Documents", "notes now"]),
        (lambda w: dict(source_claim=_recorded(w, scope=ClaimScope.for_subsystem(
            ORIGIN, "orion-payments", repo_key=w.source.scope.repo_key), claim_key="orion-payments.retry")),
         f"For orion-payments, {REVIEWER} verified randomized retry delays.", ["orion", REVIEWER]),
        (lambda w: {}, "Use jitter. See build_{sha10}.zip and v{sha10}x.", ["{sha7}"]),
        (lambda w: dict(privacy=replace(w.privacy, private_copy=("Project Bluefin", "Bluefin launches on Thursday"))),
         "Use jitter. Project Bluefin launches on Thursday", ["bluefin", "launches", "thursday"]),
        (lambda w: dict(privacy=replace(w.privacy, private_copy=(
            "Project [Bluefin](https://example.test) launches Thursday",))),
         "Use jitter. Project [Bluefin](https://example.test) launches Thursday",
         ["bluefin", "launches", "thursday", "example.test"]),
        (lambda w: dict(privacy=replace(w.privacy, private_copy=("Project Bluefin  launches Thursday",))),
         "Use jitter. Project [Bluefin](https://example.test) launches\nThursday", ["bluefin", "launches", "thursday"]),
        (lambda w: {}, "Use jitter. Call +1 (415) 555-0123. 2026-12-15 report.", ["415", "555-0123"]),
        (lambda w: {}, "Use jitter. Call 415 555 0123 or (415) 555 0199 or 020 7946 0958 for help.",
         ["415", "555 0123", "0199", "7946"]),
        (lambda w: {}, r'Use jitter. Home "C:\Users\Drew Sloan" holds it.', ["drew", "sloan"]),
        (lambda w: {}, "Use jitter. Home '/home/Drew Sloan' and `/Users/Drew Sloan/x` hold it.", ["drew", "sloan"]),
        (lambda w: dict(privacy=replace(w.privacy, private_copy=("Release\n" + " " * 8 + "date", "Release date May 9"))),
         "Use jitter. Release date May 9", ["release", "may 9"]),
        (lambda w: dict(privacy=replace(w.privacy, private_copy=("Release date May 9", "Release\n" + " " * 8 + "date"))),
         "Use jitter. Release   date May 9", ["release", "may 9"]),
        (lambda w: {}, "Use jitter. Call (415) 5550123 or 415-5550123 or (415)555-0199 or 020 79460958 for help.",
         ["415", "5550123", "0199", "7946", "0958"]),
        (lambda w: {}, r"Use jitter. Logs in C:\Users\Drew Sloan/log.txt and /home/Drew Sloan/log.txt and "
         "C:/Users/Drew Sloan/x.", ["drew", "sloan", "log.txt"]),
    ],
)
def test_strips_whole_private_spans_and_user_data(world: World, change, statement: str, leaked: list[str]):
    overrides = change(world)
    sha10 = world.sha[:10]
    statement = statement.replace("{sha10}", sha10)
    proposal = _propose(world, proposed_statement=statement, **overrides).proposal
    public = json.dumps(proposal.to_public_dict()).lower()
    leaked = [value.replace("{sha7}", world.sha[:7]).lower() for value in leaked]
    assert [value for value in leaked if value in public] == [], proposal.statement
    assert "use jitter" in proposal.statement.lower() or "retry delays" in proposal.statement


@pytest.mark.parametrize(
    "statement",
    [
        r"Use jitter. Caf\u00e9 Azul",
        r"Use jitter. Caf\u00E9 Azul",
        r"Use jitter. Caf\u{e9} Azul",
        r"Use jitter. Caf\xe9 Azul",
        r"Use jitter. Caf\U000000e9 Azul",
        "Use jitter. Caf&#233; Azul",
        "Use jitter. Caf&#xe9; Azul",
    ],
)
def test_rejects_escaped_private_copy(world: World, statement: str):
    privacy = replace(world.privacy, private_copy=("Café Azul",))
    with pytest.raises(SanitizationError):
        _propose(world, privacy=privacy, proposed_statement=statement)


@pytest.mark.parametrize(
    ("statement", "kept"),
    [
        (r"Use jitter. Logs in C:\Users\Drew\log.txt. Never retry POST /orders.", "Never retry POST /orders."),
        (r"Use jitter. Logs in C:\Users\Drew Sloan\log.txt, never retry POST /orders.", "never retry POST /orders."),
        ("Use jitter. Call +1 (415) 555-0123. 2026-12-15 report.", "2026-12-15 report."),
        (r"Use jitter. Logs in C:\Users\drew\log.txt and never retry POST /orders.", "and never retry POST /orders."),
        ("Use jitter. Logs in /home/drew and never retry POST /orders.", "and never retry POST /orders."),
    ],
)
def test_redaction_keeps_the_rest_of_the_lesson(world: World, statement: str, kept: str):
    proposal = _propose(world, proposed_statement=statement).proposal
    assert kept in proposal.statement and "drew" not in proposal.statement.lower(), proposal.statement


@pytest.mark.parametrize(
    "statement",
    [
        r"Use jitter. Project \ud83d\ude80 launches Thursday",
        r"Use jitter. Project \ud83d launches Thursday",
        "Use jitter. Project &#xd83d;&#xde80; launches Thursday",
        "Use jitter. Project \ud83d launches Thursday",
    ],
)
def test_rejects_escaped_or_unpaired_surrogates(world: World, statement: str):
    privacy = replace(world.privacy, private_copy=("Project \U0001F680 launches Thursday",))
    with pytest.raises(SanitizationError):
        _propose(world, privacy=privacy, proposed_statement=statement)
    proposal = _propose(world).proposal
    with pytest.raises(SanitizationError):
        verify_sanitized(replace(proposal, statement=f"{proposal.statement} \ud83d"))


LEAKED = [
    ORIGIN, ORIGIN_REPO, FORMER_REPO, "acme", "acmecorp", "billing-api", "billing-core", LINEAR_ID,
    "ACME-4512", "4512", PRIVATE_COPY, "Bluefin", EMAIL, ACTOR, HANDLE, "dlee", REVIEWER,
    "/home/", "https://", "github.com", "ci.acme.example", "9931", "acme-claim-7",
]


def _approval(world: World, draft, **overrides) -> GeneralizationApproval:
    fields = dict(
        proposal_id=draft.proposal.proposal_id,
        proposal_digest=draft.proposal.proposal_digest,
        reviewer=REVIEWER,
        approved_at=NOW - timedelta(hours=1),
        acknowledged_protections=draft.proposal.protected_reasons,
    )
    fields.update(overrides)
    return GeneralizationApproval(**fields)


def _publish(world: World, approval: GeneralizationApproval, **candidate_overrides):
    return publish_general_lesson(
        _candidate(world, **candidate_overrides), approval, trusted=world.trusted, store=world.store, now=NOW
    )


def _visible(world: World, repo: str) -> dict[str, dict[str, str]]:
    query = ClaimResolutionQuery(requester_repo=repo)
    active = world.store.read(query, registry=world.trusted.registry, now=NOW).active
    packet = retrieve(
        RetrievalRequest(query, "builder", LESSON_WORDS, 4000),
        index_path=world.index, store=world.store, registry=world.trusted.registry, now=NOW,
    )
    knowledge = select_knowledge(
        "build", query=query, text=LESSON_WORDS, index_path=world.index, store=world.store,
        registry=world.trusted.registry, trusted_revisions={}, now=NOW,
    )
    return {
        "read": {c.claim_id: repr(c) for c in active},
        "retrieve": {f.ref_id: f"{f.snippet} {' '.join(f.links)}" for f in packet.facts},
        "select": {f.ref_id: f"{f.snippet} {' '.join(f.links)}" for f in knowledge.facts},
    }


def test_published_lesson_keeps_origin_only_audit_link(world: World):
    draft = _propose(world)
    published = _publish(world, _approval(world, draft))
    lesson, audit = published.lesson, published.audit_claim
    rebuild_index(world.index, store=world.store, built_at=NOW)

    origin, other = _visible(world, ORIGIN_REPO), _visible(world, OTHER_REPO)
    for lookup in ("read", "retrieve", "select"):
        assert {lesson.claim_id, audit.claim_id} <= origin[lookup].keys(), lookup
        assert lesson.claim_id in other[lookup] and audit.claim_id not in other[lookup], lookup
        seen = " ".join(f"{cid} {text}" for cid, text in other[lookup].items() if cid != world.other.claim_id).lower()
        assert [value for value in [*LEAKED, world.sha[:7]] if value.lower() in seen] == [], lookup

    record = json.loads(audit.statement)
    assert audit.scope == ClaimScope.for_project(ORIGIN)
    assert (record["source_claim_id"], record["reviewer"], record["lesson_claim_id"]) == (
        "acme-claim-7", REVIEWER, lesson.claim_id,
    )
    assert record["source_revision"]["git_sha"] == world.sha and audit.revision.git_sha == world.sha
    assert record["source_url"] == world.source.source.url
    assert world.source.evidence[0] in audit.evidence

    lesson_row = repr(lesson).lower()
    assert [value for value in LEAKED if value.lower() in lesson_row] == []
    assert world.sha[:7] not in lesson_row
    assert lesson.scope.kind == "global" and lesson.statement == draft.proposal.statement
    assert "global-scope" in published.human_review_flags

    before = _snapshot(world.store)
    assert _publish(world, _approval(world, draft)) == published
    assert _snapshot(world.store) == before


@pytest.mark.parametrize(
    ("approval", "candidate"),
    [
        (lambda w, d: _approval(w, d, reviewer="mallory"), {}),
        (lambda w, d: _approval(w, d, approved_at=NOW.replace(tzinfo=None)), {}),
        (lambda w, d: _approval(w, d, approved_at=NOW + timedelta(minutes=1)), {}),
        (lambda w, d: _approval(w, d, approved_at=RECORDED - timedelta(minutes=1)), {}),
        (lambda w, d: _approval(w, d, proposal_digest="0" * 64, proposal_id="general-prop-" + "0" * 32), {}),
        (lambda w, d: _approval(w, d, proposal_id="general-prop-" + "0" * 32), {}),
        (lambda w, d: _approval(w, d), dict(proposed_statement=f"Use {LESSON_WORDS} for every upstream call.")),
        (lambda w, d: _approval(w, d, acknowledged_protections=()), {}),
        (lambda w, d: _approval(w, d, acknowledged_protections=("global-scope", "protected-key:policy.")), {}),
        (lambda w, d: _approval(w, d, acknowledged_protections=("global-scope",)),
         dict(proposed_key="policy.retry.backoff")),
    ],
)
def test_rejects_unauthorized_or_stale_approval(world: World, approval, candidate):
    draft = _propose(world, **{k: v for k, v in candidate.items() if k == "proposed_key"})
    before = _snapshot(world.store)
    with pytest.raises(EligibilityError):
        _publish(world, approval(world, draft), **candidate)
    assert _snapshot(world.store) == before


def test_protected_key_publishes_only_with_its_acknowledgement(world: World):
    draft = _propose(world, proposed_key="policy.retry.backoff")
    published = _publish(world, _approval(world, draft), proposed_key="policy.retry.backoff")
    assert {"global-scope", "protected-key:policy."} <= set(published.human_review_flags)


@pytest.mark.parametrize(("change", "error"), _INELIGIBLE)
def test_preferences_never_publish(world: World, change, error):
    approval = _approval(world, _propose(world))
    before = _snapshot(world.store)
    with pytest.raises(error):
        _publish(world, approval, **change(world))
    assert _snapshot(world.store) == before


def _revoked_copy(world: World, published) -> None:
    world.store.record(replace(published.lesson, state=ClaimState.REVOKED))


def _rival_lesson(world: World, published) -> None:
    world.store.record(replace(published.lesson, claim_id="general-rival", statement="Never retry upstream calls."))


def _other_approval_audit(world: World, published) -> None:
    world.store.record(replace(published.audit_claim, source=replace(published.audit_claim.source, actor="other-rev")))


@pytest.mark.parametrize("conflict", [_revoked_copy, _rival_lesson, _other_approval_audit])
def test_publication_refuses_conflicting_rows(world: World, conflict):
    draft = _propose(world)
    approval = _approval(world, draft)
    scratch = KnowledgeStore(world.index.with_name("scratch.db"))
    with closing(sqlite3.connect(world.index.with_name("scratch.db"))) as conn:
        knowledge_store.upgrade(conn)
    scratch.record(world.source)
    planned = publish_general_lesson(_candidate(world), approval, trusted=world.trusted, store=scratch, now=NOW)

    conflict(world, planned)
    before = _snapshot(world.store)
    with pytest.raises(EligibilityError):
        _publish(world, approval)
    assert _snapshot(world.store) == before

    if conflict is _revoked_copy:
        rebuild_index(world.index, store=world.store, built_at=NOW)
        for repo in (ORIGIN_REPO, OTHER_REPO):
            for lookup, seen in _visible(world, repo).items():
                assert planned.lesson.claim_id not in seen, (repo, lookup)


def _orch_trusted(world: World) -> TrustedSettings:
    config = OrchConfig(
        poll_seconds=60,
        projects=(),
        trusted_logins={"MaxHarris1": frozenset({"grok-bot"}), "claude-bot[bot]": frozenset({"claude-bot"})},
    )
    return TrustedSettings.from_orch_config(config, registry=world.trusted.registry)


def test_approver_boundary_folds_case_and_refuses_bot_logins(world: World):
    world.trusted = _orch_trusted(world)
    draft = _propose(world, privacy=OriginPrivacyContext())
    before = _snapshot(world.store)
    with pytest.raises(EligibilityError):
        _publish(world, _approval(world, draft, reviewer="claude-bot[bot]"), privacy=OriginPrivacyContext())
    assert _snapshot(world.store) == before
    published = _publish(world, _approval(world, draft, reviewer="maxharris1"), privacy=OriginPrivacyContext())
    assert published.audit_claim.source.actor == "maxharris1"


@pytest.mark.parametrize(
    "change",
    [
        lambda w: dict(
            source_claim=_recorded(w, claim_key="acme-billing.billing-api.product.checkout.copy"),
            proposed_key="general.checkout.pattern",
        ),
        lambda w: dict(proposed_key="general.general.product.checkout"),
        lambda w: dict(proposed_key="retry:product:checkout"),
        lambda w: dict(proposed_key="general.retry.Preferences.tone"),
    ],
)
def test_preference_keys_never_publish_under_any_prefix(world: World, change):
    overrides = change(world)
    with pytest.raises(PreferenceNotGeneralizableError):
        _propose(world, **overrides)
    before = _snapshot(world.store)
    with pytest.raises(PreferenceNotGeneralizableError):
        _publish(world, _approval(world, _propose(world)), **overrides)
    assert _snapshot(world.store) == before


@pytest.mark.parametrize("key", ["general.general.policy.gate", "general.retry.policy.gate", "retry/policy.gate"])
def test_protected_key_needs_acknowledgement_under_any_prefix(world: World, key: str):
    draft = _propose(world, proposed_key=key)
    assert "protected-key:policy." in draft.proposal.protected_reasons
    assert not draft.proposal.lesson_key.startswith("general.general.")
    with pytest.raises(EligibilityError):
        _publish(world, _approval(world, draft, acknowledged_protections=("global-scope",)), proposed_key=key)


def test_trusted_reviewer_logins_never_reach_the_global_lesson(world: World):
    world.trusted = replace(world.trusted, reviewers=frozenset({REVIEWER, "sec-reviewer"}))
    overrides = dict(
        privacy=OriginPrivacyContext(),
        proposed_statement=f"sec-reviewer verified {LESSON_WORDS} for flaky calls.",
    )
    draft = _propose(world, **overrides)
    published = _publish(world, _approval(world, draft, reviewer="sec-reviewer"), **overrides)
    assert "sec-reviewer" not in repr(published.lesson).lower()
    assert LESSON_WORDS in published.lesson.statement
    rebuild_index(world.index, store=world.store, built_at=NOW)
    seen = " ".join(_visible(world, OTHER_REPO)["retrieve"].values()).lower()
    assert "sec-reviewer" not in seen and REVIEWER not in seen


def _general_row(world: World, **overrides) -> KnowledgeClaim:
    fields = dict(
        claim_id="general-prior",
        scope=ClaimScope.for_global(),
        claim_key="general.retry.backoff",
        statement="Retry upstream calls with fixed delays.",
    )
    fields.update(overrides)
    claim = replace(world.source, **fields)
    world.store.record(claim)
    return claim


def test_expired_global_claim_does_not_block_a_replacement(world: World):
    _general_row(world, expires_at=NOW - timedelta(hours=1))
    published = _publish(world, _approval(world, _propose(world)))
    active = world.store.read(ClaimResolutionQuery(requester_repo=OTHER_REPO), registry=world.trusted.registry, now=NOW)
    assert published.lesson.claim_id in {claim.claim_id for claim in active.active}


@pytest.mark.parametrize(
    "seed",
    [
        lambda w: _general_row(
            w, state=ClaimState.CONFLICTING, authority=ClaimAuthority.APPROVED_INTENT,
            source=replace(w.source.source, kind="approved_doc"),
        ),
        lambda w: _general_row(w, state=ClaimState.CONFLICTING),
        lambda w: _general_row(w, state=ClaimState.SUPERSEDED, superseded_by="general-gone"),
        lambda w: _recorded(w, claim_key="general.retry.backoff"),
    ],
)
def test_publication_refuses_any_live_claim_on_the_lesson_key(world: World, seed):
    seeded = seed(world)
    candidate = dict(source_claim=seeded) if seeded.scope.kind != "global" else {}
    draft = _propose(world, **candidate)
    assert draft.proposal.lesson_key == "general.retry.backoff"
    before = _snapshot(world.store)
    with pytest.raises(EligibilityError):
        _publish(world, _approval(world, draft), **candidate)
    assert _snapshot(world.store) == before


def _planned_publication(world: World):
    draft = _propose(world)
    approval = _approval(world, draft)
    scratch_db = world.index.with_name("scratch-lookup.db")
    with closing(sqlite3.connect(scratch_db)) as conn:
        knowledge_store.upgrade(conn)
    scratch = KnowledgeStore(scratch_db)
    scratch.record(world.source)
    return publish_general_lesson(_candidate(world), approval, trusted=world.trusted, store=scratch, now=NOW)


def test_origin_link_lookup_is_origin_only(world: World):
    draft = _propose(world)
    approval = _approval(world, draft)
    published = _publish(world, approval)
    before = _snapshot(world.store)

    origin_query = ClaimResolutionQuery(requester_repo=ORIGIN_REPO)
    other_query = ClaimResolutionQuery(requester_repo=OTHER_REPO)

    record = lookup_origin_link(
        published.lesson.claim_id, query=origin_query, trusted=world.trusted, store=world.store, now=NOW
    )
    assert isinstance(record, OriginAuditRecord)
    assert record.link == draft.origin_link
    assert (record.lesson_claim_id, record.audit_claim_id) == (
        published.lesson.claim_id,
        published.audit_claim.claim_id,
    )
    assert (record.reviewer, record.approved_at) == (REVIEWER, approval.approved_at)

    other_active = world.store.read(other_query, registry=world.trusted.registry, now=NOW).active
    assert published.lesson.claim_id in {claim.claim_id for claim in other_active}
    assert (
        lookup_origin_link(
            published.lesson.claim_id, query=other_query, trusted=world.trusted, store=world.store, now=NOW
        )
        is None
    )

    for bad_id in ("general-" + "0" * 32, published.audit_claim.claim_id, "general-" + "z" * 32, "not-a-lesson"):
        assert (
            lookup_origin_link(bad_id, query=origin_query, trusted=world.trusted, store=world.store, now=NOW) is None
        )

    unregistered = ClaimResolutionQuery(requester_repo="unknown/repo")
    for candidate_id in (published.lesson.claim_id, "not-a-lesson"):
        with pytest.raises(ProjectIdentityError):
            lookup_origin_link(candidate_id, query=unregistered, trusted=world.trusted, store=world.store, now=NOW)

    assert _snapshot(world.store) == before

    revoked_db = world.index.with_name("revoked-lesson.db")
    with closing(sqlite3.connect(revoked_db)) as conn:
        knowledge_store.upgrade(conn)
    revoked_store = KnowledgeStore(revoked_db)
    revoked_store.record(published.audit_claim)
    revoked_store.record(replace(published.lesson, state=ClaimState.REVOKED))
    before_revoked = _snapshot(revoked_store)
    assert (
        lookup_origin_link(
            published.lesson.claim_id, query=origin_query, trusted=world.trusted, store=revoked_store, now=NOW
        )
        == record
    )
    assert _snapshot(revoked_store) == before_revoked


def _tamper_statement(claim: KnowledgeClaim, **updates) -> KnowledgeClaim:
    payload = json.loads(claim.statement)
    payload.update(updates)
    return replace(claim, statement=json.dumps(payload, sort_keys=True))


def _drop_statement_key(claim: KnowledgeClaim, key: str) -> KnowledgeClaim:
    payload = json.loads(claim.statement)
    payload.pop(key)
    return replace(claim, statement=json.dumps(payload, sort_keys=True))


@pytest.mark.parametrize(
    ("mutate", "requester_repo"),
    [
        (lambda c: replace(c, state=ClaimState.REVOKED), ORIGIN_REPO),
        (lambda c: replace(c, expires_at=NOW - timedelta(minutes=1)), ORIGIN_REPO),
        (lambda c: replace(c, scope=ClaimScope.for_project(OTHER)), OTHER_REPO),
        (lambda c: _tamper_statement(c, lesson_claim_id="general-" + "0" * 32), ORIGIN_REPO),
        (lambda c: _tamper_statement(c, proposal_digest="0" * 64), ORIGIN_REPO),
        (lambda c: _drop_statement_key(c, "source_claim_id"), ORIGIN_REPO),
        (lambda c: replace(c, statement="not json"), ORIGIN_REPO),
        (lambda c: replace(c, source=replace(c.source, kind="test_proof")), ORIGIN_REPO),
    ],
)
def test_origin_link_lookup_refuses_foreign_or_withheld_audit_rows(world: World, mutate, requester_repo: str):
    planned = _planned_publication(world)
    world.store.record(mutate(planned.audit_claim))
    before = _snapshot(world.store)
    assert (
        lookup_origin_link(
            planned.lesson.claim_id,
            query=ClaimResolutionQuery(requester_repo=requester_repo),
            trusted=world.trusted,
            store=world.store,
            now=NOW,
        )
        is None
    )
    assert _snapshot(world.store) == before


REVOKED_AT = NOW - timedelta(minutes=30)
SIBLING = f"Use {LESSON_WORDS} with a capped delay for flaky upstream calls."


def _revocation(published, **overrides) -> RevocationRequest:
    digest = published.lesson.revision.content_hash.removeprefix("sha256:")
    fields = dict(lesson_claim_id=published.lesson.claim_id, proposal_digest=digest, reviewer=REVIEWER,
                  requested_at=REVOKED_AT)
    fields.update(overrides)
    return RevocationRequest(**fields)


def _revoke(world: World, request: RevocationRequest):
    return revoke_general_lesson(request, trusted=world.trusted, store=world.store, now=NOW)


def test_revocation_removes_future_retrieval(world: World):
    published = _publish(world, _approval(world, _propose(world)))
    lesson_id = published.lesson.claim_id
    rebuild_index(world.index, store=world.store, built_at=NOW)
    assert lesson_id in _visible(world, OTHER_REPO)["retrieve"]

    result = _revoke(world, _revocation(published))
    assert result.previous_fingerprint == claim_fingerprint(published.lesson)
    for rebuilt in (False, True):
        if rebuilt:
            rebuild_index(world.index, store=world.store, built_at=NOW)
        for repo in (ORIGIN_REPO, OTHER_REPO):
            for lookup, seen in _visible(world, repo).items():
                assert lesson_id not in seen, (rebuilt, repo, lookup)

    read = world.store.read(ClaimResolutionQuery(requester_repo=OTHER_REPO), registry=world.trusted.registry, now=NOW)
    assert [(w.claim.claim_id, w.reason) for w in read.withheld if w.claim.claim_id == lesson_id] == [
        (lesson_id, WithheldReason.REVOKED)
    ]
    stored = next(c for c in world.store.all_claims() if c.claim_id == lesson_id)
    assert claim_fingerprint(stored) == result.revoked_fingerprint
    assert (stored.state, stored.expires_at, result.revoked_at) == (ClaimState.REVOKED, REVOKED_AT, REVOKED_AT)

    lookup = dict(trusted=world.trusted, store=world.store, now=NOW)
    origin = lookup_origin_link(lesson_id, query=ClaimResolutionQuery(requester_repo=ORIGIN_REPO), **lookup)
    assert origin is not None and origin.audit_claim_id == published.audit_claim.claim_id
    assert lookup_origin_link(lesson_id, query=ClaimResolutionQuery(requester_repo=OTHER_REPO), **lookup) is None

    before = _snapshot(world.store)
    with pytest.raises(RevocationConflictError):
        _revoke(world, _revocation(published))
    assert _snapshot(world.store) == before


def _republish_original(world: World, published) -> None:
    _publish(world, _approval(world, _propose(world)))


def _sibling_approved_before(world: World, published) -> None:
    draft = _propose(world, proposed_statement=SIBLING)
    _publish(world, _approval(world, draft, approved_at=REVOKED_AT - timedelta(minutes=1)), proposed_statement=SIBLING)


def _sibling_after_undated_revocation(world: World, published) -> None:
    draft = _propose(world, proposed_statement=SIBLING)
    _publish(world, _approval(world, draft, approved_at=NOW - timedelta(minutes=1)), proposed_statement=SIBLING)


@pytest.mark.parametrize("resurrect", [_republish_original, _sibling_approved_before, _sibling_after_undated_revocation])
def test_stale_approval_cannot_resurrect_a_revoked_lesson(world: World, resurrect):
    if resurrect is _sibling_after_undated_revocation:
        published = _planned_publication(world)
        world.store.record(replace(published.lesson, state=ClaimState.REVOKED))
    else:
        published = _publish(world, _approval(world, _propose(world)))
        _revoke(world, _revocation(published))
    before = _snapshot(world.store)
    with pytest.raises(RevokedLessonError):
        resurrect(world, published)
    assert _snapshot(world.store) == before
    rebuild_index(world.index, store=world.store, built_at=NOW)
    assert not any(cid.startswith("general-") for cid in _visible(world, OTHER_REPO)["read"])


def test_approval_after_revocation_publishes_new_wording(world: World):
    published = _publish(world, _approval(world, _propose(world)))
    _revoke(world, _revocation(published))
    draft = _propose(world, proposed_statement=SIBLING)
    fresh = _publish(world, _approval(world, draft, approved_at=REVOKED_AT + timedelta(minutes=1)),
                     proposed_statement=SIBLING)
    assert fresh.lesson.claim_key == published.lesson.claim_key
    active = world.store.read(ClaimResolutionQuery(requester_repo=OTHER_REPO), registry=world.trusted.registry, now=NOW)
    assert {claim.claim_id for claim in active.active} == {world.other.claim_id, fresh.lesson.claim_id}


def _hand_written(world: World, published) -> RevocationRequest:
    row = _general_row(world, claim_id="general-" + "a" * 32, claim_key="general.retry.manual")
    return _revocation(published, lesson_claim_id=row.claim_id, proposal_digest="a" * 64)


@pytest.mark.parametrize(
    "request_for",
    [
        lambda w, p: _revocation(p, reviewer="mallory"),
        lambda w, p: _revocation(p, reviewer="rev-owner[bot]"),
        lambda w, p: _revocation(p, requested_at=NOW + timedelta(minutes=1)),
        lambda w, p: _revocation(p, requested_at=p.lesson.source.recorded_at),
        lambda w, p: _revocation(p, requested_at=p.lesson.source.recorded_at - timedelta(minutes=1)),
        lambda w, p: _revocation(p, lesson_claim_id=ClaimId("general-" + "b" * 32), proposal_digest="b" * 64),
        _hand_written,
    ],
)
def test_revocation_refuses_untrusted_stale_or_foreign_requests(world: World, request_for):
    published = _publish(world, _approval(world, _propose(world)))
    request = request_for(world, published)
    before = _snapshot(world.store)
    with pytest.raises((EligibilityError, RevocationConflictError)):
        _revoke(world, request)
    assert _snapshot(world.store) == before


@pytest.mark.parametrize(
    "overrides",
    [
        dict(requested_at=REVOKED_AT.replace(tzinfo=None)),
        dict(reviewer=" "),
        dict(proposal_digest="not-a-digest"),
        dict(lesson_claim_id="general-" + "c" * 32),
    ],
)
def test_revocation_request_rejects_malformed_fields(world: World, overrides):
    published = _planned_publication(world)
    with pytest.raises(EligibilityError):
        _revocation(published, **overrides)


def test_revocation_racing_a_publication_cannot_leave_its_stale_approval_live(world: World, monkeypatch):
    """Publish and revoke A on the key while B sits between its eligibility check and its write; B's approval
    predates that revocation, so B must either finish before A can start or never become live."""
    from lib import knowledge_generalization as gen

    racer = KnowledgeStore(world.store.path, connect=lambda: sqlite3.connect(world.store.path, timeout=0))
    raced: list[object] = []
    check = gen._check_unpublished

    def check_then_race(*args, **kwargs):
        check(*args, **kwargs)
        if raced:
            return
        raced.append("racing")
        try:
            draft = _propose(world, proposed_statement=SIBLING)
            approval = _approval(world, draft, approved_at=NOW - timedelta(hours=2))
            rival = publish_general_lesson(
                _candidate(world, proposed_statement=SIBLING), approval, trusted=world.trusted, store=racer, now=NOW
            )
            raced.append(revoke_general_lesson(_revocation(rival), trusted=world.trusted, store=racer, now=NOW))
        except (sqlite3.OperationalError, EligibilityError) as exc:
            raced.append(exc)

    monkeypatch.setattr(gen, "_check_unpublished", check_then_race)
    stale = _approval(world, _propose(world), approved_at=REVOKED_AT - timedelta(minutes=10))
    try:
        published = _publish(world, stale)
    except RevokedLessonError:
        published = None

    revoked_first = any(not isinstance(item, (str, Exception)) for item in raced)
    rebuild_index(world.index, store=world.store, built_at=NOW)
    live = _visible(world, OTHER_REPO)
    if revoked_first:
        assert published is None
        assert not any(cid.startswith("general-") for seen in live.values() for cid in seen), live
    else:
        assert published is not None and published.lesson.claim_id in live["retrieve"]
