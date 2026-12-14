from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from types import MappingProxyType

import pytest

from lib.commands.knowledge import (
    CallerAuth,
    ClaimInspection,
    InspectionResult,
    KnowledgeCommandError,
    ScopedKnowledgeQuery,
    WhyCurrent,
    _collect_supersedes_lineage,
    authorize_caller,
    build_scoped_query,
    inspect_knowledge,
)
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    WithheldReason,
    claim_id,
    resolve_claims,
)
from lib.knowledge_store import KnowledgeStore, claim_fingerprint, downgrade, upgrade
from lib.orch_yml import GitHubApp, GitHubApps, OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry, default_project_id, project_id

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)


def _apps(*, enabled: bool) -> GitHubApps:
    app = GitHubApp(
        bot="claude-bot",
        bot_login="claude-app[bot]",
        app_id=1,
        installations=MappingProxyType({}),
        private_key_file=Path("/keys/claude.pem"),
    )
    return GitHubApps(apps=MappingProxyType({"claude-bot": app}), enabled=enabled)


def _config(**overrides) -> OrchConfig:
    values = {
        "poll_seconds": 60,
        "projects": (Project(repo="acme/web"), Project(repo="other/web", grok_bot="custom-bot")),
        "trusted_logins": MappingProxyType(
            {
                "MaxHarris1": frozenset({"grok-bot"}),
                "driver-user": frozenset({"custom-bot"}),
                "plain-user": frozenset({"not-a-bot"}),
            }
        ),
        "trusted_linear_users": MappingProxyType(
            {"linear:op-1": frozenset({"maxharris1"}), "linear:drv-1": frozenset({"claude-bot"})}
        ),
        "approver_linear_users": frozenset({"linear:op-1"}),
    }
    values.update(overrides)
    return OrchConfig(**values)


def _refused(code: str, call, *args, **kwargs) -> None:
    with pytest.raises(KnowledgeCommandError) as info:
        call(*args, **kwargs)
    assert info.value.code == code


def test_authorize_caller_accepts_trusted_github_and_linear_callers():
    legacy = _config()
    assert authorize_caller(legacy, "maxharris1") == CallerAuth(
        "maxharris1", "operator", "human_decision", "github", ("grok-bot",)
    )
    assert authorize_caller(legacy, "maxharris1", role="driver").role == "driver"
    assert authorize_caller(legacy, "driver-user", role="driver").identities == ("custom-bot",)

    approvers = _config(approver_logins=frozenset({"maxharris1", "approver-only"}))
    assert authorize_caller(approvers, "approver-only").role == "operator"

    app_trust = _config(github_app=_apps(enabled=True), approver_logins=frozenset({"maxharris1"}))
    assert authorize_caller(app_trust, "MAXHARRIS1").role == "operator"
    assert authorize_caller(app_trust, "claude-app[bot]") == CallerAuth(
        "claude-app[bot]", "driver", "code_observation", "github", ("claude-bot",)
    )

    assert authorize_caller(legacy, "linear:op-1") == CallerAuth(
        "linear:op-1", "operator", "human_decision", "linear", ("maxharris1",)
    )
    assert authorize_caller(legacy, "linear:drv-1") == CallerAuth(
        "linear:drv-1", "driver", "code_observation", "linear", ("claude-bot",)
    )


@pytest.mark.parametrize(
    ("config", "caller", "role"),
    [
        (_config(), "stranger", None),
        (_config(), "linear:stranger", None),
        (_config(), "", None),
        (_config(), "max harris", None),
        (_config(), "max\x07", None),
        (_config(), "linear:", None),
        (_config(), None, None),
        (_config(), "maxharris1", "admin"),
        (_config(), "plain-user", "driver"),
        (_config(), "linear:drv-1", "operator"),
        (_config(), "linear:op-1", "driver"),
        (_config(approver_linear_users=None), "linear:op-1", None),
        (_config(approver_logins=frozenset()), "plain-user", None),
        (_config(approver_logins=frozenset({"someone"})), "plain-user", None),
        (_config(trusted_logins=MappingProxyType({"ci[bot]": frozenset({"not-a-bot"})})), "ci[bot]", None),
        (_config(github_app=_apps(enabled=True), approver_logins=frozenset({"claude-app[bot]"})),
         "claude-app[bot]", "operator"),
        (_config(github_app=_apps(enabled=False)), "claude-app[bot]", None),
        (_config(github_app=_apps(enabled=True), approver_logins=frozenset({"maxharris1"}),
                 trusted_logins=MappingProxyType({"claude-app[bot]": frozenset({"grok-bot"})})),
         "claude-app[bot]", None),
        (_config(github_app=_apps(enabled=True)), "plain-user", None),
    ],
)
def test_authorize_caller_fails_closed(config, caller, role):
    _refused("untrusted-caller", authorize_caller, config, caller, role=role)


def _multi_repo_registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha")
    reg = reg.bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
    reg = reg.bind_repo("proj-alpha", "acme/api", trusted_ref="main", repo_id="gh-101")
    reg = reg.register_project("proj-beta")
    return reg.bind_repo("proj-beta", "other/web", trusted_ref="main", repo_id="gh-200")


@pytest.mark.parametrize(
    ("code", "kwargs"),
    [
        ("untrusted-caller", {"caller": "stranger", "repo": "nobody/nothing"}),
        ("untrusted-caller", {"caller": "stranger"}),
        ("foreign-project", {}),
        ("foreign-project", {"repo": "nobody/nothing"}),
        ("foreign-project", {"project_id": "repo:nobody:nothing"}),
        ("foreign-project", {"repo": "not a repo"}),
        ("foreign-project", {"project_id": "Not Valid"}),
        ("foreign-project", {"repo": "acme/web", "project_id": "proj-beta", "registry": _multi_repo_registry()}),
        ("invalid-scope", {"repo": "acme/web", "subsystems": "lib/dispatch"}),
        ("invalid-scope", {"repo": "acme/web", "subsystems": ("../etc",)}),
        ("invalid-scope", {"repo": "acme/web", "initiative_id": "has space"}),
        ("invalid-scope", {"repo": "acme/web", "ticket_id": ""}),
        ("invalid-scope", {"repo": "acme/web", "include_global": "yes"}),
        ("foreign-owner", {"repo": "acme/web", "owner_id": "someone-else"}),
        ("foreign-owner", {"repo": "acme/web", "owner_id": 7}),
    ],
)
def test_build_scoped_query_fails_closed_on_foreign_and_invalid_scope(code, kwargs):
    kwargs = {"caller": "maxharris1", **kwargs}
    _refused(code, build_scoped_query, _config(), **kwargs)


def _claim(cid: str, scope: ClaimScope, **overrides) -> KnowledgeClaim:
    values = {
        "claim_id": claim_id(cid),
        "scope": scope,
        "claim_key": f"fact.{cid}",
        "statement": f"Restricted fact {cid}.",
        "source": ClaimSource(kind="approved_doc", actor="maxharris1", ref=f"ref:{cid}", recorded_at=T0),
        "authority": ClaimAuthority.APPROVED_INTENT,
        "revision": ClaimRevision(version=1, git_sha="abcdef1234567", ref="main"),
        "evidence": (ClaimEvidence(kind="document_section", locator="factory.md#risk", summary="rule"),),
    }
    values.update(overrides)
    return KnowledgeClaim(**values)


def _store(tmp_path: Path, *claims: KnowledgeClaim, name: str = "knowledge.sqlite") -> KnowledgeStore:
    db_path = tmp_path / name
    conn = sqlite3.connect(db_path)
    try:
        upgrade(conn)
    finally:
        conn.close()
    store = KnowledgeStore(db_path)
    for claim in claims:
        store.record(claim)
    return store


def test_build_scoped_query_private_by_default_and_resolves_only_in_scope_claims():
    config = _config()
    web = default_project_id("acme/web")
    scoped = build_scoped_query(config, caller="maxharris1", repo="ACME/Web")
    assert scoped.project_id == web
    assert scoped.repo == "acme/web"
    assert scoped.query.requester_repo == "acme/web"
    assert scoped.query.project_id == web
    assert scoped.query.include_global is False
    assert scoped.query.owner_id is None
    assert build_scoped_query(config, caller="maxharris1", repo="acme/web", include_global=True).query.include_global

    project_only = build_scoped_query(config, caller="maxharris1", project_id=web)
    assert (project_only.repo, project_only.repo_key) == (None, None)

    assert build_scoped_query(config, caller="maxharris1", repo="acme/web", owner_id="MaxHarris1").query.owner_id
    assert build_scoped_query(config, caller="linear:op-1", repo="acme/web", owner_id="linear:op-1").query.owner_id
    _refused("foreign-owner", build_scoped_query, config, caller="linear:op-1", repo="acme/web", owner_id="LINEAR:OP-1")

    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    api_key = reg.resolve_binding("acme/api").repo_key
    claims = [
        _claim("mine", ClaimScope.for_project(alpha)),
        _claim("beta", ClaimScope.for_project(project_id("proj-beta"))),
        _claim("sibling", ClaimScope.for_ticket(alpha, "1", repo_key=api_key)),
        _claim("global", ClaimScope.for_global()),
        _claim("personal", ClaimScope.for_personal("someone-else", project_id=alpha)),
        _claim("own", ClaimScope.for_personal("maxharris1", project_id=alpha)),
    ]
    scoped = build_scoped_query(config, caller="maxharris1", repo="acme/web", registry=reg, ticket_id="1")
    result = resolve_claims(claims, registry=scoped.registry, query=scoped.query, now=T0)
    assert [str(claim.claim_id) for claim in result.active] == ["mine"]

    scoped = build_scoped_query(
        config, caller="maxharris1", repo="acme/web", registry=reg, owner_id="maxharris1", include_global=True
    )
    result = resolve_claims(claims, registry=scoped.registry, query=scoped.query, now=T0)
    assert sorted(str(claim.claim_id) for claim in result.active) == ["global", "mine", "own"]


def test_inspect_explains_why_active_claim_is_current(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    evidence = (ClaimEvidence(kind="test_run", locator="tests/test_x.py::test_ok", summary="passed"),)
    source = ClaimSource(kind="human_decision", actor="maxharris1", ref="pr#5335", recorded_at=T0)
    claims = [
        _claim(
            "c-full",
            ClaimScope.for_project(alpha),
            source=source,
            evidence=evidence,
            revision=ClaimRevision(version=2, git_sha="abcdef1234567", ref="main"),
        ),
        _claim(
            "c-sub",
            ClaimScope.for_subsystem(alpha, "lib/commands"),
            authority=ClaimAuthority.VERIFIED_FACT,
            source=ClaimSource(kind="test_proof", actor="gemini-bot", ref="run#42", recorded_at=T0),
            revision=ClaimRevision(version=3, ref="main"),
            expires_at=T2,
        ),
        _claim("c-sha", ClaimScope.for_project(alpha), revision=ClaimRevision(version=1, git_sha="1234567abcdef")),
        _claim(
            "c-hash",
            ClaimScope.for_project(alpha),
            revision=ClaimRevision(version=4, content_hash="sha256:deadbeef01"),
        ),
        _claim("c-ver", ClaimScope.for_project(alpha), revision=ClaimRevision(version=5)),
    ]
    store = _store(tmp_path, *claims)
    scoped = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, subsystems=("lib/commands/knowledge.py",)
    )

    result = inspect_knowledge(scoped, store, now=T1)
    assert isinstance(result, InspectionResult)
    assert result.project_id == alpha
    assert result.repo == "acme/web"
    assert result.evaluated_at == T1

    by_id = {str(item.claim.claim_id): item for item in result.claims}
    assert set(by_id) == {"c-full", "c-sub", "c-sha", "c-hash", "c-ver"}

    full = by_id["c-full"]
    assert isinstance(full, ClaimInspection)
    assert full.status == "current"
    assert (full.withheld_reason, full.withheld_detail, full.related_claim_ids) == (None, None, ())
    assert full.fingerprint == claim_fingerprint(full.claim)
    assert full.claim.source == source
    assert full.claim.evidence == evidence
    assert isinstance(full.why_current, WhyCurrent)
    assert full.why_current.scope_match == "permitted-project"
    assert full.why_current.authority is ClaimAuthority.APPROVED_INTENT
    assert full.why_current.authority_rank == ClaimAuthority.APPROVED_INTENT.rank
    assert full.why_current.freshness == "no-expiry"
    assert full.why_current.expires_at is None
    assert full.why_current.evaluated_at == T1
    assert full.why_current.revision_anchor == "main@abcdef1234567 (v2)"
    for token in ("approved_intent", "permitted-project", "human_decision", "maxharris1", "pr#5335", "main@abcdef1234567 (v2)", "no-expiry"):
        assert token in full.why_current.summary

    sub = by_id["c-sub"]
    assert sub.why_current is not None
    assert sub.why_current.scope_match == "permitted-subsystem"
    assert sub.why_current.authority is ClaimAuthority.VERIFIED_FACT
    assert sub.why_current.authority_rank == ClaimAuthority.VERIFIED_FACT.rank
    assert sub.why_current.freshness == "valid-until-expiry"
    assert sub.why_current.expires_at == T2
    assert sub.why_current.revision_anchor == "main (v3)"
    assert "valid-until-expiry" in sub.why_current.summary

    assert by_id["c-sha"].why_current is not None
    assert by_id["c-sha"].why_current.revision_anchor == "1234567abcdef (v1)"
    assert by_id["c-hash"].why_current is not None
    assert by_id["c-hash"].why_current.revision_anchor == "sha256:deadbeef01 (v4)"
    assert by_id["c-ver"].why_current is not None
    assert by_id["c-ver"].why_current.revision_anchor == "v5"
    assert inspect_knowledge(scoped, store, now=T1) == result


def test_inspect_reports_lineage_overrides_and_conflicts(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    scope = ClaimScope.for_project(alpha)
    obs_source = ClaimSource(kind="code_observation", actor="gemini-bot", ref="obs:1", recorded_at=T0)
    proof_source = ClaimSource(kind="test_proof", actor="gemini-bot", ref="test:1", recorded_at=T0)

    claims = [
        _claim("c1", scope, claim_key="policy.gate", statement="Rule v1."),
        _claim("c2", scope, claim_key="policy.gate", statement="Rule v2.", supersedes=(claim_id("c1"),)),
        _claim("c3", scope, claim_key="policy.gate", statement="Rule v3.", supersedes=(claim_id("c2"),)),
        _claim(
            "low-override",
            scope,
            claim_key="policy.gate",
            statement="Outranked observation.",
            authority=ClaimAuthority.VERIFIED_FACT,
            source=proof_source,
        ),
        _claim(
            "bad-superseder",
            scope,
            claim_key="policy.other",
            statement="Attempted low-authority supersession.",
            authority=ClaimAuthority.CODE_OBSERVATION,
            source=obs_source,
            supersedes=(claim_id("c3"),),
        ),
        _claim(
            "explicit-conflict",
            scope,
            claim_key="policy.gate",
            statement="Disputed lower claim.",
            authority=ClaimAuthority.CODE_OBSERVATION,
            source=obs_source,
            state=ClaimState.CONFLICTING,
        ),
        _claim(
            "tie-a",
            scope,
            claim_key="policy.tie",
            statement="Use option A.",
            authority=ClaimAuthority.VERIFIED_FACT,
            source=proof_source,
        ),
        _claim(
            "tie-b",
            scope,
            claim_key="policy.tie",
            statement="Use option B.",
            authority=ClaimAuthority.VERIFIED_FACT,
            source=proof_source,
        ),
    ]
    store = _store(tmp_path, *claims)
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)

    result = inspect_knowledge(scoped, store, now=T1, include_conflicting=True)
    by_id = {str(item.claim.claim_id): item for item in result.claims}

    c3 = by_id["c3"]
    assert c3.status == "current"
    assert c3.why_current is not None
    assert c3.why_current.supersedes == (claim_id("c2"), claim_id("c1"))
    assert c3.why_current.overridden_claim_ids == (claim_id("bad-superseder"), claim_id("low-override"))
    assert c3.why_current.conflicts == (claim_id("explicit-conflict"),)
    assert "supersedes 2" in c3.why_current.summary
    assert "overrides 2" in c3.why_current.summary
    assert "conflicts with 1" in c3.why_current.summary

    assert by_id["tie-a"].status == "withheld"
    assert by_id["tie-a"].withheld_reason is WithheldReason.CONFLICTING
    assert by_id["tie-a"].why_current is None
    assert by_id["tie-a"].related_claim_ids == (claim_id("tie-b"),)
    assert by_id["tie-b"].related_claim_ids == (claim_id("tie-a"),)

    cycle_edges = {
        claim_id("a"): (claim_id("b"),),
        claim_id("b"): (claim_id("c"),),
        claim_id("c"): (claim_id("a"),),
    }
    assert _collect_supersedes_lineage(claim_id("a"), cycle_edges) == (claim_id("b"), claim_id("c"))
    assert _collect_supersedes_lineage(claim_id("a"), {claim_id("a"): (claim_id("a"),)}) == ()


def test_inspect_history_is_opt_in_and_filters_preserve_lineage(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    scope = ClaimScope.for_project(alpha)
    obs_source = ClaimSource(kind="code_observation", actor="gemini-bot", ref="obs:2", recorded_at=T0)
    claims = [
        _claim("c1", scope, claim_key="policy.gate", statement="Rule v1."),
        _claim("c2", scope, claim_key="policy.gate", statement="Rule v2.", supersedes=(claim_id("c1"),)),
        _claim("c3", scope, claim_key="policy.gate", statement="Rule v3.", supersedes=(claim_id("c2"),)),
        _claim(
            "low",
            scope,
            claim_key="policy.gate",
            statement="Low claim.",
            authority=ClaimAuthority.CODE_OBSERVATION,
            source=obs_source,
        ),
        _claim("exp", scope, claim_key="policy.exp", statement="Expired.", expires_at=T1),
        _claim(
            "conf",
            scope,
            claim_key="policy.gate",
            statement="Conflicting.",
            authority=ClaimAuthority.CODE_OBSERVATION,
            source=obs_source,
            state=ClaimState.CONFLICTING,
        ),
        _claim("rev", scope, claim_key="policy.rev", statement="Revoked.", state=ClaimState.REVOKED),
    ]
    store = _store(tmp_path, *claims)
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)

    default_res = inspect_knowledge(scoped, store, now=T1)
    assert [str(item.claim.claim_id) for item in default_res.claims] == ["c3"]

    flag_cases = [
        ("include_superseded", WithheldReason.SUPERSEDED, {"c1", "c2"}),
        ("include_expired", WithheldReason.EXPIRED, {"exp"}),
        ("include_conflicting", WithheldReason.CONFLICTING, {"conf"}),
        ("include_overridden", WithheldReason.OVERRIDDEN_BY_AUTHORITY, {"low"}),
        ("include_revoked", WithheldReason.REVOKED, {"rev"}),
    ]
    for flag, expected_reason, expected_withheld in flag_cases:
        res = inspect_knowledge(scoped, store, now=T1, **{flag: True})
        withheld = [item for item in res.claims if item.status == "withheld"]
        assert {str(item.claim.claim_id) for item in withheld} == expected_withheld
        for item in withheld:
            assert item.withheld_reason is expected_reason
            assert item.withheld_detail
            assert item.why_current is None
            assert item.fingerprint == claim_fingerprint(item.claim)

    by_id = inspect_knowledge(scoped, store, now=T1, claim_id="c3")
    assert [str(item.claim.claim_id) for item in by_id.claims] == ["c3"]
    assert by_id.claims[0].why_current is not None
    assert by_id.claims[0].why_current.supersedes == (claim_id("c2"), claim_id("c1"))
    assert by_id.claims[0].why_current.overridden_claim_ids == (claim_id("low"),)
    assert by_id.claims[0].why_current.conflicts == (claim_id("conf"),)

    by_key = inspect_knowledge(scoped, store, now=T1, claim_key="policy.gate", include_superseded=True)
    assert {str(item.claim.claim_id) for item in by_key.claims} == {"c1", "c2", "c3"}
    assert inspect_knowledge(scoped, store, now=T1, claim_id="missing-claim").claims == ()

    missing_store = KnowledgeStore(tmp_path / "never-touched.sqlite")
    for bad_kwargs in (
        {"include_superseded": 1},
        {"include_expired": "yes"},
        {"include_conflicting": None},
        {"include_overridden": 0},
        {"include_revoked": []},
        {"claim_key": ""},
        {"claim_key": "Bad Key"},
        {"claim_key": 7},
        {"claim_id": ""},
        {"claim_id": "bad id"},
        {"claim_id": 7},
        {"now": datetime(2026, 12, 1, 12, 0)},
    ):
        _refused("invalid-scope", inspect_knowledge, scoped, missing_store, **bad_kwargs)
    assert not (tmp_path / "never-touched.sqlite").exists()


def test_inspect_refuses_missing_or_unmigrated_store(tmp_path: Path):
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")

    missing_path = tmp_path / "does-not-exist.sqlite"
    with pytest.raises(KnowledgeCommandError) as missing_err:
        inspect_knowledge(scoped, KnowledgeStore(missing_path), now=T1)
    assert missing_err.value.code == "store-unavailable"
    assert not missing_path.exists()
    assert str(missing_path) not in missing_err.value.message

    empty_path = tmp_path / "unmigrated.sqlite"
    sqlite3.connect(empty_path).close()
    _refused("schema-mismatch", inspect_knowledge, scoped, KnowledgeStore(empty_path), now=T1)

    downgraded_path = tmp_path / "downgraded.sqlite"
    conn = sqlite3.connect(downgraded_path)
    try:
        upgrade(conn)
        downgrade(conn, to_version=0)
    finally:
        conn.close()
    _refused("schema-mismatch", inspect_knowledge, scoped, KnowledgeStore(downgraded_path), now=T1)

    corrupt_path = tmp_path / "corrupt.sqlite"
    corrupt_path.write_bytes(b"not a sqlite database")
    with pytest.raises(KnowledgeCommandError) as corrupt_err:
        inspect_knowledge(scoped, KnowledgeStore(corrupt_path), now=T1)
    assert corrupt_err.value.code == "store-unavailable"
    assert str(corrupt_path) not in corrupt_err.value.message


def test_inspect_never_exposes_foreign_claims(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")
    api_key = reg.resolve_binding("acme/api").repo_key

    claims = [
        _claim("mine", ClaimScope.for_project(alpha), claim_key="fact.shared"),
        _claim(
            "mine-dangling-foreign",
            ClaimScope.for_project(alpha),
            claim_key="fact.ref",
            supersedes=(claim_id("foreign-beta"),),
        ),
        _claim("foreign-sibling", ClaimScope.for_ticket(alpha, "1", repo_key=api_key), claim_key="fact.shared"),
        _claim("foreign-beta", ClaimScope.for_project(beta), claim_key="fact.shared"),
        _claim("foreign-subsystem", ClaimScope.for_subsystem(alpha, "other/sub"), claim_key="fact.shared"),
        _claim("foreign-personal", ClaimScope.for_personal("someone-else", project_id=alpha), claim_key="fact.shared"),
        _claim("foreign-global", ClaimScope.for_global(), claim_key="fact.shared"),
        _claim(
            "foreign-superseder",
            ClaimScope.for_project(beta),
            claim_key="fact.shared",
            supersedes=(claim_id("mine"),),
        ),
        _claim(
            "foreign-superseded",
            ClaimScope.for_project(beta),
            claim_key="fact.shared",
            state=ClaimState.SUPERSEDED,
            superseded_by=claim_id("mine"),
        ),
    ]
    foreign_ids = {
        "foreign-sibling",
        "foreign-beta",
        "foreign-subsystem",
        "foreign-personal",
        "foreign-global",
        "foreign-superseder",
        "foreign-superseded",
    }
    store = _store(tmp_path, *claims)
    scoped = build_scoped_query(
        _config(),
        caller="maxharris1",
        repo="acme/web",
        registry=reg,
        subsystems=("lib/commands",),
        ticket_id="1",
    )

    result = inspect_knowledge(
        scoped,
        store,
        now=T1,
        include_superseded=True,
        include_expired=True,
        include_conflicting=True,
        include_overridden=True,
        include_revoked=True,
    )
    returned_ids = {str(item.claim.claim_id) for item in result.claims}
    assert returned_ids == {"mine", "mine-dangling-foreign"}
    assert returned_ids.isdisjoint(foreign_ids)

    for item in result.claims:
        assert set(str(cid) for cid in item.related_claim_ids).isdisjoint(foreign_ids)
        assert item.why_current is not None
        assert set(str(cid) for cid in item.why_current.supersedes).isdisjoint(foreign_ids)
        assert set(str(cid) for cid in item.why_current.overridden_claim_ids).isdisjoint(foreign_ids)
        assert set(str(cid) for cid in item.why_current.conflicts).isdisjoint(foreign_ids)
        for fid in foreign_ids:
            assert fid not in item.why_current.summary

    for fid in foreign_ids:
        assert (
            inspect_knowledge(
                scoped,
                store,
                now=T1,
                claim_id=fid,
                include_superseded=True,
                include_expired=True,
                include_conflicting=True,
                include_overridden=True,
                include_revoked=True,
            ).claims
            == ()
        )

    for bad_scoped in (None, scoped.query, {"project_id": alpha}):
        _refused("untrusted-caller", inspect_knowledge, bad_scoped, store, now=T1)

    unregistered = ScopedKnowledgeQuery(
        caller=scoped.caller,
        registry=ProjectIdentityRegistry.empty(),
        query=scoped.query,
        project_id=scoped.project_id,
        repo=scoped.repo,
        repo_key=scoped.repo_key,
    )
    _refused("foreign-project", inspect_knowledge, unregistered, store, now=T1)
