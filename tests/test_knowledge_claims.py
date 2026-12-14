from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from lib.dispatch.decisions import Decision
from lib.knowledge_claims import (
    AuthorityViolationError,
    ClaimAuthority,
    ClaimEvidence,
    ClaimId,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    DuplicateClaimError,
    InvalidClaimError,
    InvalidScopeError,
    InvalidSupersessionError,
    KnowledgeClaim,
    SourceKind,
    UnauthorizedScopeError,
    WithheldReason,
    claim_from_ticket_decision,
    claim_id,
    resolve_claims,
    resolve_scope,
    supersede_claim,
)
from lib.orch_yml import Project
from lib.project_identity import (
    ProjectIdentityRegistry,
    RepoKey,
    UnknownProjectError,
    UnknownRepoError,
    project_id,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)
T3 = T0 + timedelta(hours=3)


def _registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha")
    reg = reg.bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
    reg = reg.bind_repo("proj-alpha", "acme/api", trusted_ref="main", repo_id="gh-101")
    reg = reg.register_project("proj-beta")
    reg = reg.bind_repo("proj-beta", "other/web", trusted_ref="main", repo_id="gh-200")
    return reg


def _evidence(locator: str = "factory.md#risk", summary: str = "approved rule") -> tuple[ClaimEvidence, ...]:
    return (ClaimEvidence(kind="document_section", locator=locator, summary=summary),)


def _revision(version: int = 1, git_sha: str | None = "abcdef1234567") -> ClaimRevision:
    return ClaimRevision(version=version, git_sha=git_sha, ref="main")


def _claim(
    cid: str,
    *,
    scope: ClaimScope,
    claim_key: str = "auth.session_timeout",
    statement: str = "Session timeout must be 15 minutes.",
    authority: ClaimAuthority = ClaimAuthority.APPROVED_INTENT,
    source_kind: SourceKind | None = None,
    actor: str = "maxharris1",
    recorded_at: datetime = T0,
    expires_at: datetime | None = None,
    state: ClaimState = ClaimState.ACTIVE,
    supersedes: tuple[ClaimId, ...] = (),
    superseded_by: ClaimId | None = None,
    version: int = 1,
    evidence: tuple[ClaimEvidence, ...] | None = None,
) -> KnowledgeClaim:
    default_source: dict[ClaimAuthority, SourceKind] = {
        ClaimAuthority.APPROVED_INTENT: "approved_doc",
        ClaimAuthority.TICKET_DECISION: "ticket_decision",
        ClaimAuthority.VERIFIED_FACT: "test_proof",
        ClaimAuthority.CODE_OBSERVATION: "code_observation",
        ClaimAuthority.INFERRED_PREFERENCE: "agent_inference",
    }
    return KnowledgeClaim(
        claim_id=claim_id(cid),
        scope=scope,
        claim_key=claim_key,
        statement=statement,
        source=ClaimSource(
            kind=source_kind or default_source[authority],
            actor=actor,
            ref=f"ref:{cid}",
            recorded_at=recorded_at,
        ),
        authority=authority,
        revision=_revision(version=version),
        evidence=_evidence() if evidence is None else evidence,
        state=state,
        expires_at=expires_at,
        supersedes=supersedes,
        superseded_by=superseded_by,
    )


def test_all_six_scopes_resolve_against_stable_permitted_project():
    reg = _registry()
    alpha = project_id("proj-alpha")
    web_key = reg.resolve_binding("acme/web").repo_key

    scopes = [
        ClaimScope.for_global(),
        ClaimScope.for_personal("maxharris1", project_id=alpha),
        ClaimScope.for_project(alpha),
        ClaimScope.for_subsystem(alpha, "lib/dispatch"),
        ClaimScope.for_initiative(alpha, "P07"),
        ClaimScope.for_ticket(alpha, "4902", repo_key=web_key),
    ]
    query = ClaimResolutionQuery(
        requester_repo="acme/web",
        owner_id="maxharris1",
        subsystems=("lib/dispatch/verdict",),
        initiative_id="P07",
        ticket_id="4902",
    )

    for scope in scopes:
        verdict = resolve_scope(scope, registry=reg, query=query)
        assert verdict.permitted is True, f"expected {scope} to be permitted: {verdict}"
        assert verdict.resolved_project_id == alpha

    claims = [
        _claim(
            f"c-{scope.kind}",
            scope=scope,
            claim_key=f"topic.{scope.kind}",
            statement=f"fact for {scope.kind}",
            authority=ClaimAuthority.TICKET_DECISION if scope.kind == "ticket" else ClaimAuthority.APPROVED_INTENT,
        )
        for scope in scopes
    ]
    result = resolve_claims(claims, registry=reg, query=query, now=T1)
    assert result.project_id == alpha
    assert result.repo == "acme/web"
    assert result.repo_key == web_key
    assert {c.claim_id for c in result.active} == {c.claim_id for c in claims}
    assert result.withheld == ()


def test_repo_rename_and_multi_repo_boundaries_use_stable_identity():
    reg = _registry()
    alpha = project_id("proj-alpha")
    web_key = reg.resolve_binding("acme/web").repo_key
    api_key = reg.resolve_binding("acme/api").repo_key

    product_claim = _claim("c-prod", scope=ClaimScope.for_project(alpha), claim_key="product.auth")
    web_local = _claim("c-web", scope=ClaimScope.for_project(alpha, repo_key=web_key), claim_key="eng.web")
    api_local = _claim("c-api", scope=ClaimScope.for_project(alpha, repo_key=api_key), claim_key="eng.api")

    renamed = reg.rename_repo("acme/web", "acme/web-v2")

    web_res = resolve_claims(
        [product_claim, web_local, api_local],
        registry=renamed,
        query=ClaimResolutionQuery(requester_repo="acme/web-v2"),
        now=T1,
    )
    assert {c.claim_id for c in web_res.active} == {claim_id("c-prod"), claim_id("c-web")}
    assert [(w.claim.claim_id, w.reason, w.detail) for w in web_res.foreign] == [
        (claim_id("c-api"), WithheldReason.FOREIGN, "foreign-repo")
    ]

    api_res = resolve_claims(
        [product_claim, web_local, api_local],
        registry=renamed,
        query=ClaimResolutionQuery(requester_repo="acme/api"),
        now=T1,
    )
    assert {c.claim_id for c in api_res.active} == {claim_id("c-prod"), claim_id("c-api")}
    assert [w.claim.claim_id for w in api_res.foreign] == [claim_id("c-web")]

    with pytest.raises(UnknownRepoError):
        resolve_claims(
            [product_claim],
            registry=renamed,
            query=ClaimResolutionQuery(requester_repo="acme/web"),
            now=T1,
        )


def test_resolution_fails_closed_on_unauthorized_or_unknown_project():
    reg = _registry()
    alpha = project_id("proj-alpha")
    c = _claim("c-1", scope=ClaimScope.for_project(alpha))

    with pytest.raises(UnauthorizedScopeError):
        resolve_claims([c], registry=reg, query=ClaimResolutionQuery(), now=T1)

    with pytest.raises(UnknownRepoError):
        resolve_claims([c], registry=reg, query=ClaimResolutionQuery(requester_repo="ghost/repo"), now=T1)

    with pytest.raises(UnknownProjectError):
        resolve_claims([c], registry=reg, query=ClaimResolutionQuery(project_id=project_id("proj-missing")), now=T1)

    with pytest.raises(UnauthorizedScopeError):
        resolve_claims(
            [c],
            registry=reg,
            query=ClaimResolutionQuery(requester_repo="other/web", project_id=alpha),
            now=T1,
        )


def test_subsystem_scope_matching_is_strict_segment_prefix():
    reg = _registry()
    alpha = project_id("proj-alpha")
    c_dispatch = _claim("c-disp", scope=ClaimScope.for_subsystem(alpha, "lib/dispatch"), claim_key="s.disp")
    c_verdict = _claim("c-verd", scope=ClaimScope.for_subsystem(alpha, "lib/dispatch/verdict"), claim_key="s.verd")
    c_other = _claim("c-dash", scope=ClaimScope.for_subsystem(alpha, "lib/dashboard"), claim_key="s.dash")

    res_child = resolve_claims(
        [c_dispatch, c_verdict, c_other],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web", subsystems=("lib/dispatch/verdict",)),
        now=T1,
    )
    assert {c.claim_id for c in res_child.active} == {claim_id("c-disp"), claim_id("c-verd")}
    assert [w.claim.claim_id for w in res_child.foreign] == [claim_id("c-dash")]

    res_sibling_prefix = resolve_claims(
        [c_dispatch],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web", subsystems=("lib/dispatch_extra",)),
        now=T1,
    )
    assert res_sibling_prefix.active == ()
    assert [(w.claim.claim_id, w.detail) for w in res_sibling_prefix.foreign] == [
        (claim_id("c-disp"), "foreign-subsystem")
    ]


def test_scope_and_claim_validation_rejects_malformed_inputs():
    alpha = project_id("proj-alpha")

    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="global", project_id=alpha)
    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="personal")
    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="project")
    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="subsystem", project_id=alpha, subsystem="../escape")
    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="initiative", project_id=alpha)
    with pytest.raises(InvalidScopeError):
        ClaimScope(kind="ticket", project_id=alpha)
    with pytest.raises(InvalidScopeError):
        ClaimScope.for_personal("max", repo_key=RepoKey("repo:acme:web"))

    naive = datetime(2026, 12, 1, 12, 0)
    with pytest.raises(InvalidClaimError):
        _claim("c-naive", scope=ClaimScope.for_project(alpha), recorded_at=naive)
    with pytest.raises(InvalidClaimError):
        _claim("c-bad-exp", scope=ClaimScope.for_project(alpha), recorded_at=T1, expires_at=T0)
    with pytest.raises(InvalidClaimError):
        _claim("c-no-ev", scope=ClaimScope.for_project(alpha), evidence=())
    with pytest.raises(InvalidClaimError):
        _claim("c-self", scope=ClaimScope.for_project(alpha), supersedes=(claim_id("c-self"),))
    with pytest.raises(InvalidClaimError):
        _claim("c-dup", scope=ClaimScope.for_project(alpha), supersedes=(claim_id("c-0"), claim_id("c-0")))
    with pytest.raises(InvalidClaimError):
        _claim("c-sup-missing", scope=ClaimScope.for_project(alpha), state=ClaimState.SUPERSEDED)
    with pytest.raises(InvalidClaimError):
        _claim(
            "c-sup-mismatch",
            scope=ClaimScope.for_project(alpha),
            state=ClaimState.ACTIVE,
            superseded_by=claim_id("c2"),
        )
    with pytest.raises(InvalidClaimError):
        ClaimRevision(version=True)
    with pytest.raises(InvalidClaimError):
        ClaimRevision(version=1, git_sha="not-hex!")


def test_source_authority_and_ticket_decision_boundaries():
    reg = ProjectIdentityRegistry.from_orch_projects([Project(repo="maxharris1/factory", factory_ref="main")])
    pid = reg.resolve_project_id("maxharris1/factory")

    with pytest.raises(AuthorityViolationError):
        _claim(
            "c-obs-intent",
            scope=ClaimScope.for_project(pid),
            authority=ClaimAuthority.APPROVED_INTENT,
            source_kind="code_observation",
        )
    with pytest.raises(AuthorityViolationError):
        _claim(
            "c-inf-intent",
            scope=ClaimScope.for_project(pid),
            authority=ClaimAuthority.APPROVED_INTENT,
            source_kind="agent_inference",
        )
    with pytest.raises(AuthorityViolationError):
        _claim(
            "c-ticket-as-project",
            scope=ClaimScope.for_project(pid),
            authority=ClaimAuthority.TICKET_DECISION,
            source_kind="ticket_decision",
        )

    decision = Decision(
        question="Should retry delay be 30s?",
        options=("30s", "60s"),
        choice="Use 30s for this migration ticket",
        answerer="maxharris1",
        answered_at=T0.timestamp(),
        url="https://github.com/maxharris1/factory/issues/4902#issuecomment-1",
        answer_id="1",
        position=0,
    )
    ticket_claim = claim_from_ticket_decision(
        decision,
        registry=reg,
        repo="maxharris1/factory",
        ticket_id="4902",
        claim_key="retry.delay",
    )
    assert ticket_claim.scope.kind == "ticket"
    assert ticket_claim.scope.project_id == pid
    assert ticket_claim.scope.ticket_id == "4902"
    assert ticket_claim.authority is ClaimAuthority.TICKET_DECISION
    assert ticket_claim.source.kind == "ticket_decision"

    same_ticket = resolve_claims(
        [ticket_claim],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="maxharris1/factory", ticket_id="4902"),
        now=T1,
    )
    assert [c.claim_id for c in same_ticket.active] == [ticket_claim.claim_id]

    other_ticket = resolve_claims(
        [ticket_claim],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="maxharris1/factory", ticket_id="4903"),
        now=T1,
    )
    assert other_ticket.active == ()
    assert [(w.claim.claim_id, w.reason, w.detail) for w in other_ticket.foreign] == [
        (ticket_claim.claim_id, WithheldReason.FOREIGN, "foreign-ticket")
    ]

    project_wide = resolve_claims(
        [ticket_claim],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="maxharris1/factory"),
        now=T1,
    )
    assert project_wide.active == ()
    assert [w.reason for w in project_wide.foreign] == [WithheldReason.FOREIGN]


def test_code_observation_cannot_override_or_supersede_approved_intent():
    reg = _registry()
    alpha = project_id("proj-alpha")

    intent = _claim(
        "c-intent",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Session timeout must be 15 minutes.",
        authority=ClaimAuthority.APPROVED_INTENT,
        recorded_at=T0,
    )
    obs_conflict = _claim(
        "c-obs-newer",
        scope=ClaimScope.for_subsystem(alpha, "lib/auth"),
        claim_key="auth.session_timeout",
        statement="Code currently sets session timeout to 60 minutes.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="claude-bot",
        recorded_at=T1,
    )
    obs_forged_supersede = _claim(
        "c-obs-forged",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Session timeout is 60 minutes.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="gemini-bot",
        recorded_at=T2,
        supersedes=(intent.claim_id,),
    )
    obs_corroborating = _claim(
        "c-obs-agree",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="  session timeout   must be 15 minutes. ",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="codex-bot",
        recorded_at=T2,
    )

    with pytest.raises(AuthorityViolationError):
        supersede_claim(intent, obs_conflict)

    res = resolve_claims(
        [intent, obs_conflict, obs_forged_supersede, obs_corroborating],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web", subsystems=("lib/auth",)),
        now=T3,
    )
    assert res.effective_for("auth.session_timeout") == intent
    assert [c.claim_id for c in res.active] == [claim_id("c-intent"), claim_id("c-obs-agree")]
    assert {w.claim.claim_id for w in res.overridden} == {claim_id("c-obs-newer"), claim_id("c-obs-forged")}
    for withheld in res.overridden:
        assert withheld.reason is WithheldReason.OVERRIDDEN_BY_AUTHORITY
        assert claim_id("c-intent") in withheld.related_claim_ids


def test_supersession_lineage_chains_and_scope_guards():
    reg = _registry()
    alpha = project_id("proj-alpha")

    c1 = _claim("c-1", scope=ClaimScope.for_project(alpha), statement="v1 policy", version=1, recorded_at=T0)
    c2_raw = _claim("c-2", scope=ClaimScope.for_project(alpha), statement="v2 policy", version=2, recorded_at=T1)
    c1_sup, c2 = supersede_claim(c1, c2_raw)
    assert c1_sup.state is ClaimState.SUPERSEDED
    assert c1_sup.superseded_by == c2.claim_id
    assert c2.supersedes == (c1.claim_id,)

    c3 = _claim(
        "c-3",
        scope=ClaimScope.for_project(alpha),
        statement="v3 policy",
        version=3,
        recorded_at=T2,
        supersedes=(c2.claim_id,),
    )

    res = resolve_claims([c1_sup, c2, c3], registry=reg, query=ClaimResolutionQuery(requester_repo="acme/web"), now=T3)
    assert [c.claim_id for c in res.active] == [claim_id("c-3")]
    assert {w.claim.claim_id for w in res.superseded} == {claim_id("c-1"), claim_id("c-2")}

    ticket_claim = _claim(
        "c-ticket",
        scope=ClaimScope.for_ticket(alpha, "4902"),
        authority=ClaimAuthority.APPROVED_INTENT,
        statement="narrower",
        recorded_at=T2,
    )
    with pytest.raises(InvalidSupersessionError):
        supersede_claim(c1, ticket_claim)

    personal_claim = _claim(
        "c-personal",
        scope=ClaimScope.for_personal("maxharris1", project_id=alpha),
        authority=ClaimAuthority.APPROVED_INTENT,
        statement="personal",
        recorded_at=T2,
    )
    with pytest.raises(InvalidSupersessionError):
        supersede_claim(c1, personal_claim)


def test_superseded_conflicting_expired_and_foreign_are_distinguishable_and_withheld_by_default():
    reg = _registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")

    active_ok = _claim(
        "c-active",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.merge",
        statement="Require green CI before merge.",
        recorded_at=T0,
        expires_at=T3,
    )
    old_policy = _claim(
        "c-sup-old",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.deploy",
        statement="Manual deploy only.",
        recorded_at=T0,
    )
    new_policy = _claim(
        "c-sup-new",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.deploy",
        statement="Automated deploy on main.",
        recorded_at=T1,
        supersedes=(old_policy.claim_id,),
    )
    conflict_a = _claim(
        "c-conf-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.timeout",
        statement="Timeout is 10m.",
        recorded_at=T0,
    )
    conflict_b = _claim(
        "c-conf-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.timeout",
        statement="Timeout is 30m.",
        recorded_at=T1,
    )
    expired_ttl = _claim(
        "c-exp-ttl",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.temp",
        statement="Temporary freeze.",
        recorded_at=T0,
        expires_at=T1,
    )
    foreign_proj = _claim(
        "c-for-proj",
        scope=ClaimScope.for_ticket(beta, "4902"),
        claim_key="policy.merge",
        statement="Skip CI on beta.",
        authority=ClaimAuthority.APPROVED_INTENT,
        recorded_at=T0,
        expires_at=T1,
    )
    foreign_personal = _claim(
        "c-for-user",
        scope=ClaimScope.for_personal("other-user", project_id=alpha),
        claim_key="pref.editor",
        statement="Use vim.",
        recorded_at=T0,
    )
    revoked_claim = _claim(
        "c-revoked",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.old",
        statement="Revoked rule.",
        state=ClaimState.REVOKED,
        recorded_at=T0,
    )

    query = ClaimResolutionQuery(
        requester_repo="acme/web",
        owner_id="maxharris1",
        ticket_id="4902",
    )
    res = resolve_claims(
        [
            active_ok,
            old_policy,
            new_policy,
            conflict_a,
            conflict_b,
            expired_ttl,
            foreign_proj,
            foreign_personal,
            revoked_claim,
        ],
        registry=reg,
        query=query,
        now=T2,
    )

    assert {c.claim_id for c in res.active} == {claim_id("c-active"), claim_id("c-sup-new")}
    assert res.claims() == res.active
    assert res.effective_for("policy.merge") == active_ok
    assert res.effective_for("policy.timeout") is None

    assert [w.claim.claim_id for w in res.superseded] == [claim_id("c-sup-old")]
    assert res.superseded[0].related_claim_ids == (claim_id("c-sup-new"),)

    assert {w.claim.claim_id for w in res.conflicting} == {claim_id("c-conf-a"), claim_id("c-conf-b")}
    assert [w.claim.claim_id for w in res.expired] == [claim_id("c-exp-ttl")]
    assert {w.claim.claim_id for w in res.foreign} == {claim_id("c-for-proj"), claim_id("c-for-user")}
    assert [w.claim.claim_id for w in res.revoked] == [claim_id("c-revoked")]

    by_id = {w.claim.claim_id: w for w in res.withheld}
    assert by_id[claim_id("c-for-proj")].reason is WithheldReason.FOREIGN

    expanded = res.claims(include_superseded=True, include_expired=True, include_conflicting=True)
    expanded_ids = {c.claim_id for c in expanded}
    expected_expanded = {
        claim_id("c-active"),
        claim_id("c-sup-new"),
        claim_id("c-sup-old"),
        claim_id("c-conf-a"),
        claim_id("c-conf-b"),
        claim_id("c-exp-ttl"),
    }
    assert expected_expanded == expanded_ids
    assert claim_id("c-for-proj") not in expanded_ids
    assert claim_id("c-for-user") not in expanded_ids


def test_supersession_cycle_expired_superseder_and_foreign_isolation():
    reg = _registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")

    cyc_a = _claim(
        "c-cyc-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.cyc",
        statement="A",
        supersedes=(claim_id("c-cyc-b"),),
    )
    cyc_b = _claim(
        "c-cyc-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.cyc",
        statement="B",
        supersedes=(claim_id("c-cyc-a"),),
    )

    base = _claim("c-base", scope=ClaimScope.for_project(alpha), claim_key="k.exp", statement="old", recorded_at=T0)
    exp_rep = _claim(
        "c-exp-rep",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.exp",
        statement="temporary",
        recorded_at=T1,
        expires_at=T2,
        supersedes=(base.claim_id,),
    )

    local = _claim(
        "c-local",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.iso",
        statement="alpha truth",
        recorded_at=T0,
    )
    foreign_attack = _claim(
        "c-foreign-attack",
        scope=ClaimScope.for_project(beta),
        claim_key="k.iso",
        statement="beta spoof",
        recorded_at=T1,
        supersedes=(local.claim_id,),
    )

    res = resolve_claims(
        [cyc_a, cyc_b, base, exp_rep, local, foreign_attack],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web"),
        now=T2,
    )
    assert [c.claim_id for c in res.active] == [claim_id("c-local")]
    assert {w.claim.claim_id for w in res.conflicting} == {claim_id("c-cyc-a"), claim_id("c-cyc-b")}
    assert all(w.detail == "supersession-cycle" for w in res.conflicting)
    assert [w.claim.claim_id for w in res.superseded] == [claim_id("c-base")]
    assert [w.claim.claim_id for w in res.expired] == [claim_id("c-exp-rep")]
    assert [w.claim.claim_id for w in res.foreign] == [claim_id("c-foreign-attack")]


def test_duplicate_claim_ids_fail_closed():
    reg = _registry()
    alpha = project_id("proj-alpha")
    a = _claim("c-dup", scope=ClaimScope.for_project(alpha), statement="first")
    b = _claim("c-dup", scope=ClaimScope.for_project(alpha), statement="second")

    with pytest.raises(DuplicateClaimError):
        resolve_claims([a, b], registry=reg, query=ClaimResolutionQuery(requester_repo="acme/web"), now=T1)


def test_personal_global_and_project_only_query_boundaries():
    reg = _registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")
    web_key = reg.resolve_binding("acme/web").repo_key

    global_claim = _claim("c-global", scope=ClaimScope.for_global(), claim_key="g.rule")
    personal_any = _claim("c-pers-any", scope=ClaimScope.for_personal("maxharris1"), claim_key="p.any")
    personal_beta = _claim(
        "c-pers-beta", scope=ClaimScope.for_personal("maxharris1", project_id=beta), claim_key="p.beta"
    )
    prod_alpha = _claim("c-prod", scope=ClaimScope.for_project(alpha), claim_key="prod.rule")
    repo_local = _claim("c-repo", scope=ClaimScope.for_project(alpha, repo_key=web_key), claim_key="eng.rule")

    res = resolve_claims(
        [global_claim, personal_any, personal_beta, prod_alpha, repo_local],
        registry=reg,
        query=ClaimResolutionQuery(project_id=alpha, owner_id="maxharris1", include_global=False),
        now=T1,
    )
    assert {c.claim_id for c in res.active} == {claim_id("c-pers-any"), claim_id("c-prod")}
    foreign_details = {w.claim.claim_id: w.detail for w in res.foreign}
    assert foreign_details == {
        claim_id("c-global"): "global-scope-excluded",
        claim_id("c-pers-beta"): "foreign-project",
        claim_id("c-repo"): "foreign-repo",
    }


def test_overlapping_supersession_cycle_revoked_and_expired_non_interference():
    reg = _registry()
    alpha = project_id("proj-alpha")

    a = _claim(
        "c-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.ov",
        statement="A",
        supersedes=(claim_id("c-b"), claim_id("c-c")),
    )
    b = _claim(
        "c-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.ov",
        statement="B",
        supersedes=(claim_id("c-a"),),
    )
    c = _claim(
        "c-c",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.ov",
        statement="C",
        supersedes=(claim_id("c-b"),),
    )

    live = _claim("c-live", scope=ClaimScope.for_project(alpha), claim_key="k.exp", statement="current", recorded_at=T0)
    stale = _claim(
        "c-stale",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.exp",
        statement="old-expired",
        recorded_at=T0,
        expires_at=T1,
    )

    kept = _claim("c-kept", scope=ClaimScope.for_project(alpha), claim_key="k.rev", statement="kept", recorded_at=T0)
    revoked = _claim(
        "c-rev",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.rev",
        statement="retracted",
        state=ClaimState.REVOKED,
        recorded_at=T1,
        supersedes=(kept.claim_id,),
    )
    with pytest.raises(InvalidSupersessionError):
        supersede_claim(kept, revoked)

    res = resolve_claims(
        [a, b, c, live, stale, kept, revoked],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web"),
        now=T2,
    )
    assert {item.claim_id for item in res.active} == {claim_id("c-live"), claim_id("c-kept")}
    assert {w.claim.claim_id for w in res.conflicting} == {claim_id("c-a"), claim_id("c-b"), claim_id("c-c")}
    assert [w.claim.claim_id for w in res.expired] == [claim_id("c-stale")]
    assert [w.claim.claim_id for w in res.revoked] == [claim_id("c-rev")]


def test_lower_authorities_never_override_approved_intent():
    reg = _registry()
    alpha = project_id("proj-alpha")

    intent = _claim(
        "c-intent",
        scope=ClaimScope.for_project(alpha),
        claim_key="db.engine",
        statement="Use PostgreSQL.",
        authority=ClaimAuthority.APPROVED_INTENT,
    )
    verified = _claim(
        "c-verified",
        scope=ClaimScope.for_project(alpha),
        claim_key="db.engine",
        statement="Observed SQLite in unit test.",
        authority=ClaimAuthority.VERIFIED_FACT,
    )
    ticket_dec = _claim(
        "c-tdec",
        scope=ClaimScope.for_ticket(alpha, "4902"),
        claim_key="db.engine",
        statement="Use SQLite on ticket 4902.",
        authority=ClaimAuthority.TICKET_DECISION,
    )
    inferred = _claim(
        "c-inf",
        scope=ClaimScope.for_project(alpha),
        claim_key="db.engine",
        statement="Prefer DuckDB.",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
    )

    res = resolve_claims(
        [intent, verified, ticket_dec, inferred],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web", ticket_id="4902"),
        now=T1,
    )
    assert [c.claim_id for c in res.active] == [claim_id("c-intent")]
    assert {w.claim.claim_id for w in res.overridden} == {
        claim_id("c-verified"),
        claim_id("c-tdec"),
        claim_id("c-inf"),
    }


def test_reverse_superseded_by_cannot_let_code_observation_or_foreign_claim_override_intent():
    reg = _registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")
    query = ClaimResolutionQuery(requester_repo="acme/web")

    ai_p1 = _claim(
        "ai",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Session timeout must be 15 minutes.",
        authority=ClaimAuthority.APPROVED_INTENT,
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("obs"),
        recorded_at=T0,
    )
    obs_proj = _claim(
        "obs",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Code sets 60 minutes.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="claude-bot",
        recorded_at=T1,
    )
    res_p1 = resolve_claims([ai_p1, obs_proj], registry=reg, query=query, now=T2)
    assert res_p1.effective_for("auth.session_timeout") == ai_p1
    assert [c.claim_id for c in res_p1.active] == [claim_id("ai")]
    assert res_p1.superseded == ()
    assert [w.claim.claim_id for w in res_p1.overridden] == [claim_id("obs")]

    obs_sub = _claim(
        "obs",
        scope=ClaimScope.for_subsystem(alpha, "lib/auth"),
        claim_key="auth.session_timeout",
        statement="Code sets 60 minutes.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="claude-bot",
        recorded_at=T1,
    )
    res_p1_sub_out = resolve_claims([ai_p1, obs_sub], registry=reg, query=query, now=T2)
    assert res_p1_sub_out.effective_for("auth.session_timeout") == ai_p1
    assert [c.claim_id for c in res_p1_sub_out.active] == [claim_id("ai")]
    assert res_p1_sub_out.superseded == ()
    assert [w.claim.claim_id for w in res_p1_sub_out.foreign] == [claim_id("obs")]

    res_p1_sub_in = resolve_claims(
        [ai_p1, obs_sub],
        registry=reg,
        query=ClaimResolutionQuery(requester_repo="acme/web", subsystems=("lib/auth",)),
        now=T2,
    )
    assert res_p1_sub_in.effective_for("auth.session_timeout") == ai_p1
    assert [c.claim_id for c in res_p1_sub_in.active] == [claim_id("ai")]
    assert res_p1_sub_in.superseded == ()
    assert [w.claim.claim_id for w in res_p1_sub_in.overridden] == [claim_id("obs")]

    obs_p2 = _claim(
        "obs",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Code sets 60 minutes.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        actor="claude-bot",
        recorded_at=T1,
        supersedes=(claim_id("ai"),),
    )
    res_p2 = resolve_claims([ai_p1, obs_p2], registry=reg, query=query, now=T2)
    assert res_p2.effective_for("auth.session_timeout") == ai_p1
    assert [c.claim_id for c in res_p2.active] == [claim_id("ai")]
    assert res_p2.superseded == ()
    assert [w.claim.claim_id for w in res_p2.overridden] == [claim_id("obs")]

    ai_p3 = _claim(
        "ai",
        scope=ClaimScope.for_project(alpha),
        claim_key="auth.session_timeout",
        statement="Session timeout must be 15 minutes.",
        authority=ClaimAuthority.APPROVED_INTENT,
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("beta-claim"),
        recorded_at=T0,
    )
    beta_claim = _claim(
        "beta-claim",
        scope=ClaimScope.for_project(beta),
        claim_key="auth.session_timeout",
        statement="Beta timeout is 5 minutes.",
        authority=ClaimAuthority.APPROVED_INTENT,
        recorded_at=T1,
    )
    res_p3 = resolve_claims([ai_p3, beta_claim], registry=reg, query=query, now=T2)
    assert res_p3.effective_for("auth.session_timeout") == ai_p3
    assert [c.claim_id for c in res_p3.active] == [claim_id("ai")]
    assert res_p3.superseded == ()
    assert [w.claim.claim_id for w in res_p3.foreign] == [claim_id("beta-claim")]


def test_reverse_superseded_by_validates_scope_lifecycle_cycles_and_valid_links():
    reg = _registry()
    alpha = project_id("proj-alpha")
    query = ClaimResolutionQuery(requester_repo="acme/web", subsystems=("lib/auth",))

    ai_narrow = _claim(
        "ai-narrow",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.narrow",
        statement="Project timeout is 15m.",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("sub-intent"),
        recorded_at=T0,
    )
    sub_intent = _claim(
        "sub-intent",
        scope=ClaimScope.for_subsystem(alpha, "lib/auth"),
        claim_key="k.narrow",
        statement="Subsystem timeout is 30m.",
        recorded_at=T1,
    )
    res_narrow = resolve_claims([ai_narrow, sub_intent], registry=reg, query=query, now=T2)
    assert res_narrow.superseded == ()
    assert {w.claim.claim_id for w in res_narrow.conflicting} == {
        claim_id("ai-narrow"),
        claim_id("sub-intent"),
    }

    ai_rev = _claim(
        "ai-rev",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.rev",
        statement="Keep policy.",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("rev-sup"),
        recorded_at=T0,
    )
    rev_sup = _claim(
        "rev-sup",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.rev",
        statement="Retracted policy.",
        state=ClaimState.REVOKED,
        recorded_at=T1,
    )
    ai_missing = _claim(
        "ai-missing",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.missing",
        statement="Still valid.",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("ghost-claim"),
        recorded_at=T0,
    )
    global_intent = _claim(
        "global-intent",
        scope=ClaimScope.for_global(),
        claim_key="k.global",
        statement="Global rule.",
        recorded_at=T0,
    )
    invalid_sup = _claim(
        "invalid-sup",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.over",
        statement="Invalid superseder.",
        supersedes=(global_intent.claim_id,),
        recorded_at=T1,
    )
    ai_over = _claim(
        "ai-over",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.over",
        statement="Must survive invalid superseder.",
        state=ClaimState.SUPERSEDED,
        superseded_by=invalid_sup.claim_id,
        recorded_at=T0,
    )
    res_guards = resolve_claims(
        [ai_rev, rev_sup, ai_missing, global_intent, invalid_sup, ai_over],
        registry=reg,
        query=query,
        now=T2,
    )
    assert {c.claim_id for c in res_guards.active} == {
        claim_id("ai-rev"),
        claim_id("ai-missing"),
        claim_id("global-intent"),
        claim_id("ai-over"),
    }
    assert res_guards.superseded == ()
    assert [w.claim.claim_id for w in res_guards.revoked] == [claim_id("rev-sup")]
    assert [w.claim.claim_id for w in res_guards.overridden] == [claim_id("invalid-sup")]

    rev_cyc_a = _claim(
        "rev-cyc-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.revcyc",
        statement="A",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("rev-cyc-b"),
    )
    rev_cyc_b = _claim(
        "rev-cyc-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.revcyc",
        statement="B",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("rev-cyc-a"),
    )
    rev_cyc_victim = _claim(
        "rev-cyc-victim",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.victim",
        statement="Survives cycle superseder.",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("rev-cyc-a"),
    )
    mix_a = _claim(
        "mix-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixcyc",
        statement="M1",
        supersedes=(claim_id("mix-b"),),
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("mix-c"),
    )
    mix_b = _claim(
        "mix-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixcyc",
        statement="M2",
        supersedes=(claim_id("mix-c"),),
    )
    mix_c = _claim(
        "mix-c",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixcyc",
        statement="M3",
    )
    res_cycles = resolve_claims(
        [rev_cyc_a, rev_cyc_b, rev_cyc_victim, mix_a, mix_b, mix_c],
        registry=reg,
        query=query,
        now=T2,
    )
    assert [c.claim_id for c in res_cycles.active] == [claim_id("rev-cyc-victim")]
    assert {w.claim.claim_id for w in res_cycles.conflicting} == {
        claim_id("rev-cyc-a"),
        claim_id("rev-cyc-b"),
        claim_id("mix-a"),
        claim_id("mix-b"),
        claim_id("mix-c"),
    }
    assert all(w.detail == "supersession-cycle" for w in res_cycles.conflicting)
    assert res_cycles.superseded == ()

    old_valid = _claim(
        "old-valid",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.valid",
        statement="v1",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("new-valid"),
        recorded_at=T0,
    )
    new_valid = _claim(
        "new-valid",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.valid",
        statement="v2",
        recorded_at=T1,
    )
    old_mixed_sup = _claim(
        "old-mixed",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixed",
        statement="v1",
        state=ClaimState.SUPERSEDED,
        superseded_by=claim_id("obs-mixed"),
        recorded_at=T0,
    )
    obs_mixed = _claim(
        "obs-mixed",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixed",
        statement="code says v0",
        authority=ClaimAuthority.CODE_OBSERVATION,
        recorded_at=T1,
    )
    new_mixed = _claim(
        "new-mixed",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.mixed",
        statement="v2",
        supersedes=(old_mixed_sup.claim_id,),
        recorded_at=T1,
    )
    res_valid = resolve_claims(
        [old_valid, new_valid, old_mixed_sup, obs_mixed, new_mixed],
        registry=reg,
        query=query,
        now=T2,
    )
    assert {c.claim_id for c in res_valid.active} == {claim_id("new-valid"), claim_id("new-mixed")}
    sup_by_id = {w.claim.claim_id: w.related_claim_ids for w in res_valid.superseded}
    assert sup_by_id == {
        claim_id("old-valid"): (claim_id("new-valid"),),
        claim_id("old-mixed"): (claim_id("new-mixed"),),
    }
    assert [w.claim.claim_id for w in res_valid.overridden] == [claim_id("obs-mixed")]


def test_code_observation_blocked_when_higher_authority_is_conflicting():
    reg = _registry()
    alpha = project_id("proj-alpha")
    query = ClaimResolutionQuery(requester_repo="acme/web")

    explicit_intent = _claim(
        "intent-conf",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.explicit",
        statement="Timeout is 15m.",
        state=ClaimState.CONFLICTING,
        recorded_at=T0,
    )
    obs_explicit = _claim(
        "obs-explicit",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.explicit",
        statement="Code sets 60m.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        recorded_at=T1,
    )

    cyc_intent_a = _claim(
        "cyc-a",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.cyc",
        statement="Timeout is 15m.",
        supersedes=(claim_id("cyc-b"),),
        recorded_at=T0,
    )
    cyc_intent_b = _claim(
        "cyc-b",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.cyc",
        statement="Timeout is 30m.",
        supersedes=(claim_id("cyc-a"),),
        recorded_at=T1,
    )
    obs_cyc = _claim(
        "obs-cyc",
        scope=ClaimScope.for_project(alpha),
        claim_key="k.cyc",
        statement="Code sets 60m.",
        authority=ClaimAuthority.CODE_OBSERVATION,
        recorded_at=T1,
    )

    res = resolve_claims(
        [explicit_intent, obs_explicit, cyc_intent_a, cyc_intent_b, obs_cyc],
        registry=reg,
        query=query,
        now=T2,
    )
    assert res.active == ()
    assert res.effective_for("k.explicit") is None
    assert res.effective_for("k.cyc") is None
    conf_by_id = {w.claim.claim_id: w for w in res.conflicting}
    assert conf_by_id[claim_id("obs-explicit")].detail == "blocked-by-higher-authority-conflict"
    assert conf_by_id[claim_id("obs-explicit")].related_claim_ids == (claim_id("intent-conf"),)
    assert conf_by_id[claim_id("obs-cyc")].detail == "blocked-by-higher-authority-conflict"
    assert conf_by_id[claim_id("obs-cyc")].related_claim_ids == (claim_id("cyc-a"), claim_id("cyc-b"))


