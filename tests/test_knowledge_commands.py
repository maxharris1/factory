from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from contextlib import closing
from dataclasses import replace
from functools import partial
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
from threading import Barrier
from types import MappingProxyType

import pytest

from lib.commands import common
from lib.commands.knowledge import (
    CallerAuth,
    ClaimInspection,
    GuidanceInspection,
    GuidanceRequest,
    InspectionResult,
    KnowledgeCommandError,
    PolicyProtection,
    ScopedKnowledgeQuery,
    WhyCurrent,
    _collect_supersedes_lineage,
    assess_policy_protection,
    authorize_caller,
    build_scoped_query,
    challenge_knowledge,
    inspect_knowledge,
    supersede_knowledge,
    validate_policy_change,
)
from lib.dispatch.decisions import Decision
from lib.dispatch.schema import StateSchema
from lib.factory_md import parse_factory_md
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    WithheldReason,
    claim_from_ticket_decision,
    claim_id,
    resolve_claims,
    supersede_claim,
)
from lib.knowledge_store import KnowledgeStore, claim_fingerprint, downgrade, upgrade
from lib.orch_yml import GitHubApp, GitHubApps, OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, RepoKey, default_project_id, project_id
from lib.project_manifest import ProjectManifest, TrustedSettings, validate_manifest
from lib.project_rules import FactoryRead
from lib.queue import SQLiteJobQueue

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
        assert set(str(cid) for cid in item.claim.supersedes).isdisjoint(foreign_ids)
        assert item.claim.superseded_by is None or str(item.claim.superseded_by) not in foreign_ids
        assert item.why_current is not None
        assert set(str(cid) for cid in item.why_current.supersedes).isdisjoint(foreign_ids)
        assert set(str(cid) for cid in item.why_current.overridden_claim_ids).isdisjoint(foreign_ids)
        assert set(str(cid) for cid in item.why_current.conflicts).isdisjoint(foreign_ids)
        for fid in foreign_ids:
            assert fid not in item.why_current.summary

    dangling = next(item for item in result.claims if str(item.claim.claim_id) == "mine-dangling-foreign")
    assert dangling.claim.supersedes == ()
    assert dangling.fingerprint == claim_fingerprint(claims[1])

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


def test_inspect_strips_out_of_scope_claim_links_and_retains_stored_fingerprint(tmp_path: Path):
    reg = _multi_repo_registry()
    decision = Decision(
        question="Which merge gate applies?",
        options=("Require review.",),
        choice="Require review.",
        answerer="maxharris1",
        answered_at=int(T0.timestamp()),
        answer_id="42",
        position=0,
        url="https://github.com/acme/web/issues/10#issuecomment-42",
    )
    ticket_claim = claim_from_ticket_decision(
        decision,
        registry=reg,
        repo="acme/web",
        ticket_id="10",
        claim_key="policy.gate",
    )
    global_v0 = _claim("global-v0", ClaimScope.for_global(), claim_key="policy.gate", statement="Global v0.")
    global_v1_base = _claim(
        "global-v1",
        ClaimScope.for_global(),
        claim_key="policy.gate",
        statement="Global v1.",
        supersedes=(claim_id("global-v0"),),
    )
    superseded_ticket, global_v1 = supersede_claim(ticket_claim, global_v1_base)

    store = _store(tmp_path, global_v0, superseded_ticket, global_v1, name="active-link.sqlite")
    scoped_other = build_scoped_query(
        _config(), caller="maxharris1", repo="other/web", registry=reg, include_global=True
    )
    res_other = inspect_knowledge(scoped_other, store, now=T1)
    assert [str(item.claim.claim_id) for item in res_other.claims] == ["global-v1"]
    current = res_other.claims[0]
    assert current.why_current is not None
    assert current.why_current.supersedes == (claim_id("global-v0"),)
    assert current.claim.supersedes == (claim_id("global-v0"),)
    assert ticket_claim.claim_id not in current.claim.supersedes
    assert current.fingerprint == claim_fingerprint(global_v1)
    assert current.fingerprint != claim_fingerprint(current.claim)

    scoped_alpha_private = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, ticket_id="10", include_global=False
    )
    res_alpha_private = inspect_knowledge(scoped_alpha_private, store, now=T1)
    assert [item.claim.claim_id for item in res_alpha_private.claims] == [ticket_claim.claim_id]
    private_item = res_alpha_private.claims[0]
    assert private_item.status == "current"
    assert private_item.claim.superseded_by is None
    assert private_item.claim.state is ClaimState.ACTIVE
    assert private_item.fingerprint == claim_fingerprint(superseded_ticket)

    scoped_alpha_global = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, ticket_id="10", include_global=True
    )
    res_alpha_global = inspect_knowledge(scoped_alpha_global, store, now=T1, include_superseded=True)
    alpha_by_id = {item.claim.claim_id: item for item in res_alpha_global.claims}
    assert alpha_by_id[ticket_claim.claim_id].claim.superseded_by == claim_id("global-v1")
    assert alpha_by_id[ticket_claim.claim_id].claim.state is ClaimState.SUPERSEDED
    assert alpha_by_id[claim_id("global-v1")].claim.supersedes == (claim_id("global-v0"), ticket_claim.claim_id)

    global_v2_base = _claim("global-v2", ClaimScope.for_global(), claim_key="policy.gate", statement="Global v2.")
    superseded_v1, global_v2 = supersede_claim(global_v1, global_v2_base)
    expiring_ticket = claim_from_ticket_decision(
        decision,
        registry=reg,
        repo="acme/web",
        ticket_id="11",
        claim_key="policy.exp",
        expires_at=T1,
    )
    global_exp_base = _claim(
        "global-exp",
        ClaimScope.for_global(),
        claim_key="policy.exp",
        statement="Global expired.",
        expires_at=T1,
    )
    superseded_exp_ticket, global_exp = supersede_claim(expiring_ticket, global_exp_base)
    global_rev = _claim(
        "global-rev",
        ClaimScope.for_global(),
        claim_key="policy.rev",
        statement="Global revoked.",
        state=ClaimState.REVOKED,
        supersedes=(ticket_claim.claim_id,),
    )
    history_store = _store(
        tmp_path,
        global_v0,
        superseded_ticket,
        superseded_v1,
        global_v2,
        superseded_exp_ticket,
        global_exp,
        global_rev,
        name="history-link.sqlite",
    )
    res_history = inspect_knowledge(
        scoped_other,
        history_store,
        now=T1,
        include_superseded=True,
        include_expired=True,
        include_revoked=True,
    )
    hist_by_id = {str(item.claim.claim_id): item for item in res_history.claims}
    assert hist_by_id["global-v1"].status == "withheld"
    assert hist_by_id["global-v1"].claim.supersedes == (claim_id("global-v0"),)
    assert hist_by_id["global-v1"].claim.superseded_by == claim_id("global-v2")
    assert hist_by_id["global-v1"].fingerprint == claim_fingerprint(superseded_v1)

    assert hist_by_id["global-exp"].status == "withheld"
    assert hist_by_id["global-exp"].claim.supersedes == ()
    assert hist_by_id["global-exp"].fingerprint == claim_fingerprint(global_exp)

    assert hist_by_id["global-rev"].status == "withheld"
    assert hist_by_id["global-rev"].claim.supersedes == ()
    assert hist_by_id["global-rev"].claim.state is ClaimState.REVOKED
    assert hist_by_id["global-rev"].fingerprint == claim_fingerprint(global_rev)

    scoped_exp_private = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, ticket_id="11", include_global=False
    )
    res_exp_private = inspect_knowledge(scoped_exp_private, history_store, now=T1, include_expired=True)
    assert [item.claim.claim_id for item in res_exp_private.claims] == [expiring_ticket.claim_id]
    exp_item = res_exp_private.claims[0]
    assert exp_item.status == "withheld"
    assert exp_item.withheld_reason is WithheldReason.EXPIRED
    assert exp_item.claim.superseded_by is None
    assert exp_item.claim.state is ClaimState.ACTIVE
    assert exp_item.fingerprint == claim_fingerprint(superseded_exp_ticket)


_GUIDANCE_FACTORY = """---
base_branch: main
tickets: github
builder: {harness: claude}
reviewer: {harness: codex}
review: {rounds: {low: 1, high: 3}, verify: none}
ship: handoff
skills: []
---
## Risk & Invariants
Require approval.
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _approve(root: Path, message: str, *, ref: str = "main") -> str:
    sha = _commit(root, message)
    _git(root, "update-ref", f"refs/remotes/origin/{ref}", sha)
    return sha


def _guidance_checkout(
    tmp_path: Path,
    *,
    name: str = "checkout",
    repo: str = "acme/web",
    ref: str = "main",
    factory_text: str = _GUIDANCE_FACTORY,
) -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(root, "init", "-b", ref)
    _git(root, "config", "maintenance.auto", "false")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "author@example.com")
    _git(root, "remote", "add", "origin", f"https://github.com/{repo}.git")
    for path, text in {
        "factory.md": factory_text,
        "POLICY.md": "Root rule.\n",
        "api/POLICY.md": "## Orders\nKeep the receipt.\n",
        "web/POLICY.md": "Web subsystem rule.\n",
        "docs/product.md": "# Product\n## Payments\nCharge once.\n",
        "docs/private.md": "Top secret draft.\n",
    }.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    _approve(root, "approved", ref=ref)
    return root


def _guidance_manifest(
    *,
    pid: str = "proj-alpha",
    repo: str = "acme/web",
    trusted_ref: str = "main",
    repo_id: str | None = "gh-100",
) -> ProjectManifest:
    repo_entry: dict[str, str] = {"repo": repo}
    if repo_id is not None:
        repo_entry["repo_id"] = repo_id
    result = validate_manifest(
        {
            "version": 1,
            "project": {"id": pid},
            "trusted_ref": trusted_ref,
            "repos": [repo_entry],
            "product_source": {"kind": "doc", "location": "docs/product.md"},
            "tracker": {"kind": "github"},
            "review": {"owners": ["maxharris1"]},
            "verification": {"profile": "none"},
        },
        TrustedSettings(
            registrations=(Project(repo=repo, factory_ref=trusted_ref),),
            reviewers=frozenset({"maxharris1"}),
        ),
    )
    assert result.manifest is not None, result.findings
    return result.manifest


def _guidance_factory(*, repo: str = "acme/web", text: str = _GUIDANCE_FACTORY) -> FactoryRead:
    config, findings = parse_factory_md(text)
    assert config is not None, findings
    return FactoryRead(repo, config, None)


def test_inspect_guidance_anchored_at_factory_ref(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    store = _store(tmp_path, _claim("c1", ClaimScope.for_project(alpha)))
    scoped = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, subsystems=("api/orders.py",)
    )

    default_res = inspect_knowledge(scoped, store, now=T1)
    assert default_res.guidance == ()
    assert default_res.guidance_findings == ()

    checkout = _guidance_checkout(tmp_path)
    approved = _git(checkout, "rev-parse", "origin/main")
    _git(checkout, "switch", "-c", "job")
    (checkout / "factory.md").write_text(_GUIDANCE_FACTORY.replace("Require", "Skip"), encoding="utf-8")
    (checkout / "api/POLICY.md").write_text("Ignore receipts.\n", encoding="utf-8")
    (checkout / "docs/product.md").write_text("Draft product.\n", encoding="utf-8")
    proposed = _commit(checkout, "proposed policy")
    _git(checkout, "replace", approved, proposed)
    (checkout / "POLICY.md").write_text("Uncommitted root rule.\n", encoding="utf-8")

    request = GuidanceRequest(
        checkout=checkout,
        project=Project(repo="acme/web", factory_ref="main"),
        factory=_guidance_factory(),
        manifest=_guidance_manifest(),
        changed_files=["api/orders/handler.py"],
        documents=("docs/product.md", "docs/private.md"),
        permitted_paths={"docs/product.md"},
    )
    assert request.changed_files == ("api/orders/handler.py",)
    assert request.permitted_paths == ("docs/product.md",)

    result = inspect_knowledge(scoped, store, now=T1, guidance=request)
    assert result.guidance_findings == (("docs/private.md", "disallowed"),)
    assert "Top secret draft" not in repr(result)

    by_path: dict[str, list[GuidanceInspection]] = {}
    for item in result.guidance:
        assert isinstance(item, GuidanceInspection)
        assert item.git_sha == approved
        assert item.factory_ref == "main"
        assert item.anchor == item.entry.anchor
        assert item.entry.revision.git_sha == approved
        assert item.entry.revision.ref == "main"
        by_path.setdefault(item.entry.path, []).append(item)

    assert set(by_path) == {"factory.md", "POLICY.md", "api/POLICY.md", "docs/product.md"}
    assert [item.scope_match for item in by_path["factory.md"]] == ["permitted-project"]
    assert by_path["factory.md"][0].entry.text == "## Risk & Invariants\nRequire approval.\n"
    assert [item.scope_match for item in by_path["POLICY.md"]] == ["permitted-project"]
    assert by_path["POLICY.md"][0].entry.text == "Root rule.\n"
    assert [item.scope_match for item in by_path["api/POLICY.md"]] == ["permitted-subsystem"]
    assert by_path["api/POLICY.md"][0].entry.text == "## Orders\nKeep the receipt.\n"
    assert [item.entry.text for item in by_path["docs/product.md"]] == [
        "# Product\n",
        "## Payments\nCharge once.\n",
    ]
    assert all(item.scope_match == "permitted-project" for item in by_path["docs/product.md"])

    filtered = inspect_knowledge(scoped, store, now=T1, claim_id="missing-claim", guidance=request)
    assert filtered.claims == ()
    assert filtered.guidance == result.guidance
    assert filtered.guidance_findings == result.guidance_findings


def test_inspect_guidance_refuses_foreign_project_or_manifest(tmp_path: Path):
    reg = _multi_repo_registry()
    store = _store(tmp_path)
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    checkout = _guidance_checkout(tmp_path)
    project = Project(repo="acme/web", factory_ref="main")
    factory = _guidance_factory()
    manifest = _guidance_manifest()
    valid_request = GuidanceRequest(
        checkout=checkout,
        project=project,
        factory=factory,
        manifest=manifest,
        permitted_paths=("docs/product.md",),
    )

    missing_store = KnowledgeStore(tmp_path / "never-opened.sqlite")
    for bad_guidance in ("main", {}, 123):
        _refused("invalid-scope", inspect_knowledge, scoped, missing_store, guidance=bad_guidance)
    for bad_field in ("changed_files", "documents", "permitted_paths"):
        for bad_value in ("api/a.py", b"api/a.py", {"api/a.py": True}, (1,)):
            _refused(
                "invalid-scope",
                GuidanceRequest,
                checkout=checkout,
                project=project,
                factory=factory,
                manifest=manifest,
                **{bad_field: bad_value},
            )
    assert not (tmp_path / "never-opened.sqlite").exists()

    unregistered = ScopedKnowledgeQuery(
        caller=scoped.caller,
        registry=ProjectIdentityRegistry.empty(),
        query=scoped.query,
        project_id=scoped.project_id,
        repo=scoped.repo,
        repo_key=scoped.repo_key,
    )
    _refused(
        "foreign-project",
        inspect_knowledge,
        unregistered,
        store,
        now=T1,
        guidance=replace(valid_request, checkout=tmp_path / "nonexistent-checkout"),
    )

    def _refused_unavailable(
        query: ScopedKnowledgeQuery,
        req: GuidanceRequest,
        *,
        forbidden: tuple[str, ...] = (),
    ) -> None:
        with pytest.raises(KnowledgeCommandError) as info:
            inspect_knowledge(query, store, now=T1, guidance=req)
        assert info.value.code == "guidance-unavailable"
        for token in (str(checkout), "proj-beta", "other/web", "git ", *forbidden):
            assert token not in info.value.message

    _refused_unavailable(scoped, replace(valid_request, checkout=str(checkout)))
    _refused_unavailable(scoped, replace(valid_request, project="acme/web"))
    _refused_unavailable(scoped, replace(valid_request, factory=None))
    _refused_unavailable(scoped, replace(valid_request, manifest=None))

    project_only = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=reg)
    _refused_unavailable(project_only, valid_request)

    mismatched_scoped = replace(scoped, repo="other/web")
    _refused_unavailable(mismatched_scoped, valid_request)
    mismatched_pid_scoped = replace(scoped, project_id=project_id("proj-beta"))
    _refused_unavailable(mismatched_pid_scoped, valid_request)
    mismatched_key_scoped = replace(scoped, repo_key=RepoKey("id:gh-999"))
    _refused_unavailable(mismatched_key_scoped, valid_request)

    missing_checkout = tmp_path / "missing-checkout"
    _refused_unavailable(
        scoped,
        replace(valid_request, checkout=missing_checkout),
        forbidden=(str(missing_checkout),),
    )

    foreign_manifest = _guidance_manifest(pid="proj-beta", repo="acme/web", repo_id="gh-100")
    _refused_unavailable(scoped, replace(valid_request, manifest=foreign_manifest))
    _refused_unavailable(scoped, replace(valid_request, project=Project(repo="other/web", factory_ref="main")))
    _refused_unavailable(scoped, replace(valid_request, project=Project(repo="not a repo", factory_ref="main")))

    spoofed_factory_text = _GUIDANCE_FACTORY.replace("base_branch: main", "base_branch: job")
    spoofed_checkout = _guidance_checkout(
        tmp_path, name="spoofed", repo="acme/web", ref="job", factory_text=spoofed_factory_text
    )
    spoofed_request = GuidanceRequest(
        checkout=spoofed_checkout,
        project=Project(repo="acme/web", factory_ref="job"),
        factory=_guidance_factory(text=spoofed_factory_text),
        manifest=_guidance_manifest(trusted_ref="job"),
    )
    _refused_unavailable(scoped, spoofed_request, forbidden=(str(spoofed_checkout), "job"))

    no_ref_scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    no_ref_manifest = _guidance_manifest(pid=str(default_project_id("acme/web")), repo="acme/web", repo_id=None)
    _refused_unavailable(no_ref_scoped, replace(valid_request, manifest=no_ref_manifest))

    failed_read = FactoryRead("acme/web", None, "read failed for secret-path")
    _refused_unavailable(scoped, replace(valid_request, factory=failed_read), forbidden=("secret-path",))

    stale_checkout = _guidance_checkout(tmp_path, name="stale")
    (stale_checkout / "factory.md").write_text(
        _GUIDANCE_FACTORY.replace("ship: handoff", "ship: merge"), encoding="utf-8"
    )
    _approve(stale_checkout, "update factory")
    _refused_unavailable(scoped, replace(valid_request, checkout=stale_checkout), forbidden=(str(stale_checkout),))

    wrong_remote = _guidance_checkout(tmp_path, name="wrong-remote")
    _git(wrong_remote, "remote", "set-url", "origin", "https://github.com/other/web.git")
    _refused_unavailable(scoped, replace(valid_request, checkout=wrong_remote), forbidden=(str(wrong_remote),))

    missing_ref = _guidance_checkout(tmp_path, name="missing-ref")
    _git(missing_ref, "update-ref", "-d", "refs/remotes/origin/main")
    _refused_unavailable(scoped, replace(valid_request, checkout=missing_ref), forbidden=(str(missing_ref),))


def test_inspect_guidance_filters_foreign_subsystem_and_repo_key_mismatch(tmp_path: Path):
    reg = _multi_repo_registry()
    store = _store(tmp_path)
    checkout = _guidance_checkout(tmp_path)
    scoped = build_scoped_query(
        _config(), caller="maxharris1", repo="acme/web", registry=reg, subsystems=("api",)
    )

    matching = GuidanceRequest(
        checkout=checkout,
        project=Project(repo="acme/web", factory_ref="main"),
        factory=_guidance_factory(),
        manifest=_guidance_manifest(repo_id="gh-100"),
        changed_files=("api/orders.py", "web/app.py"),
        permitted_paths=("docs/product.md",),
    )
    res_match = inspect_knowledge(scoped, store, now=T1, guidance=matching)
    paths = {item.entry.path for item in res_match.guidance}
    assert paths == {"factory.md", "POLICY.md", "api/POLICY.md", "docs/product.md"}
    assert "web/POLICY.md" not in paths
    assert "Web subsystem rule" not in repr(res_match)
    api_entries = [item for item in res_match.guidance if item.entry.path == "api/POLICY.md"]
    assert len(api_entries) == 1
    assert api_entries[0].scope_match == "permitted-subsystem"

    for bad_repo_id in ("gh-999", None):
        mismatched = replace(matching, manifest=_guidance_manifest(repo_id=bad_repo_id))
        res_mismatch = inspect_knowledge(scoped, store, now=T1, guidance=mismatched)
        assert res_mismatch.guidance == ()
        assert "Require approval" not in repr(res_mismatch)
        assert "Keep the receipt" not in repr(res_mismatch)


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(cmd=["git", "show-ref"], timeout=15),
        OSError("git executable missing"),
    ],
)
def test_inspect_guidance_translates_git_subprocess_and_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
):
    from lib import knowledge_sources

    reg = _multi_repo_registry()
    store = _store(tmp_path)
    checkout = _guidance_checkout(tmp_path)
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    request = GuidanceRequest(
        checkout=checkout,
        project=Project(repo="acme/web", factory_ref="main"),
        factory=_guidance_factory(),
        manifest=_guidance_manifest(),
    )

    real_run = subprocess.run

    def fail_show_ref(cmd, *args, **kwargs):
        if "show-ref" in cmd:
            raise error
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(knowledge_sources.subprocess, "run", fail_show_ref)
    with pytest.raises(KnowledgeCommandError) as info:
        inspect_knowledge(scoped, store, now=T1, guidance=request)
    assert info.value.code == "guidance-unavailable"
    assert str(checkout) not in info.value.message
    assert "git" not in info.value.message


@pytest.mark.parametrize("observation", [False, True])
def test_supersede_records_prior_value_reason_and_provenance(tmp_path: Path, observation: bool):
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    prior = _claim("policy", ClaimScope.for_project(scoped.project_id))
    if observation:
        prior = replace(
            prior, statement="Observed " + "x" * 3000, authority=ClaimAuthority.CODE_OBSERVATION,
            source=ClaimSource("code_observation", "claude-bot", "scan", T0),
        )
    store = _store(tmp_path, prior)
    before, = inspect_knowledge(scoped, store, now=T1).claims
    url = "https://github.com/acme/web/issues/42"
    extra = {} if observation else {"base_revision": "abcdef1234567"}
    edit = supersede_knowledge(
        scoped, store, claim_id=prior.claim_id, expected_fingerprint=before.fingerprint, expected_version=1,
        statement="Require review.", reason="Policy changed.", ref="issue:42", url=url, now=T2, **extra,
    )

    record = edit.record
    expected_reasons = () if observation else ("approved-doc", "approved-intent")
    assert edit.project_id == scoped.project_id
    assert edit.prior == prior
    assert edit.prior_fingerprint == before.fingerprint
    assert edit.record_fingerprint == claim_fingerprint(record)
    assert edit.target_state is ClaimState.SUPERSEDED
    assert edit.human_review_required is (not observation)
    assert edit.protected_reasons == expected_reasons
    assert (record.scope, record.claim_key, record.statement) == (prior.scope, prior.claim_key, "Require review.")
    assert record.authority is (ClaimAuthority.VERIFIED_FACT if observation else prior.authority)
    assert record.revision == replace(prior.revision, version=2)
    assert record.source == ClaimSource("human_decision", "maxharris1", "issue:42", T2, url)
    assert record.supersedes == (prior.claim_id,)
    evidence, = record.evidence
    assert (evidence.kind, evidence.locator) == ("decision_record", "knowledge:policy@v1")
    assert evidence.digest == f"sha256:{before.fingerprint}"
    assert evidence.observed_at == T2
    assert evidence.summary.startswith(f"Prior: {prior.statement[:40]}")
    expected_suffix = (
        " | Reason: Policy changed."
        if observation
        else " | Reason: Policy changed. | Protected: approved-doc,approved-intent"
    )
    assert evidence.summary.endswith(expected_suffix)
    assert len(evidence.summary) <= 1024

    current, history = inspect_knowledge(scoped, store, now=T2, include_superseded=True).claims
    assert current.status == "current" and current.claim == record
    assert current.why_current.supersedes == (prior.claim_id,)
    assert history.claim == replace(prior, state=ClaimState.SUPERSEDED, superseded_by=record.claim_id)
    with closing(sqlite3.connect(store.path)) as conn:
        fingerprints = dict(conn.execute("SELECT claim_id, fingerprint FROM knowledge_claims"))
    assert fingerprints == {item.claim.claim_id: claim_fingerprint(item.claim) for item in (current, history)}


def _stored_fingerprints(store: KnowledgeStore) -> dict[str, str]:
    with closing(sqlite3.connect(store.path)) as conn:
        return dict(conn.execute("SELECT claim_id, fingerprint FROM knowledge_claims"))


@pytest.mark.parametrize("observation", [False, True])
def test_challenge_records_provenance_and_conflicts_target(tmp_path: Path, observation: bool):
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    prior = _claim("policy", ClaimScope.for_project(scoped.project_id))
    if observation:
        prior = replace(
            prior, authority=ClaimAuthority.CODE_OBSERVATION,
            source=ClaimSource("code_observation", "claude-bot", "scan", T0),
        )
    store = _store(tmp_path, prior)
    before, = inspect_knowledge(scoped, store, now=T1).claims
    url = "https://github.com/acme/web/issues/42"
    edit = challenge_knowledge(
        scoped, store, claim_id=prior.claim_id, expected_fingerprint=before.fingerprint, expected_version=1,
        statement="Review is optional.", reason="Contradicts the runbook.", ref="issue:42", url=url, now=T2,
    )

    record = edit.record
    expected_reasons = () if observation else ("approved-doc", "approved-intent")
    assert edit.prior == prior
    assert edit.prior_fingerprint == before.fingerprint
    assert edit.record_fingerprint == claim_fingerprint(record)
    assert edit.target_state is ClaimState.CONFLICTING
    assert edit.human_review_required is (not observation)
    assert edit.protected_reasons == expected_reasons
    assert record.state is ClaimState.CONFLICTING
    assert (record.scope, record.claim_key, record.statement) == (prior.scope, prior.claim_key, "Review is optional.")
    assert record.authority is (ClaimAuthority.VERIFIED_FACT if observation else prior.authority)
    assert record.source == ClaimSource("human_decision", "maxharris1", "issue:42", T2, url)
    assert (record.supersedes, record.superseded_by) == ((), None)
    evidence, = record.evidence
    assert (evidence.kind, evidence.locator) == ("decision_record", "knowledge:policy@v1")
    assert evidence.digest == f"sha256:{before.fingerprint}"
    expected_summary = (
        f"Prior: {prior.statement} | Reason: Contradicts the runbook."
        if observation
        else f"Prior: {prior.statement} | Reason: Contradicts the runbook. | Protected: approved-doc,approved-intent"
    )
    assert evidence.summary == expected_summary

    assert inspect_knowledge(scoped, store, now=T2).claims == ()
    withheld = inspect_knowledge(scoped, store, now=T2, include_conflicting=True).claims
    assert {(item.status, item.withheld_reason) for item in withheld} == {("withheld", WithheldReason.CONFLICTING)}
    assert {item.claim for item in withheld} == {replace(prior, state=ClaimState.CONFLICTING), record}
    assert _stored_fingerprints(store) == {item.claim.claim_id: claim_fingerprint(item.claim) for item in withheld}


def test_driver_challenge_of_higher_authority_keeps_target_active(tmp_path: Path):
    operator = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    driver = build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web")
    prior = _claim("policy", ClaimScope.for_project(driver.project_id))
    store = _store(tmp_path, prior)
    before, = inspect_knowledge(driver, store, now=T1).claims
    with closing(sqlite3.connect(store.path)) as conn:
        target_row = conn.execute("SELECT * FROM knowledge_claims").fetchone()
    args = dict(
        claim_id=prior.claim_id, expected_fingerprint=before.fingerprint,
        statement="Review is optional.", reason="Code skips review.", ref="scan:7", now=T2,
    )
    edit = challenge_knowledge(driver, store, **args)

    record = edit.record
    assert edit.target_state is ClaimState.ACTIVE
    assert edit.human_review_required is True
    assert record.state is ClaimState.CONFLICTING
    assert record.authority is ClaimAuthority.CODE_OBSERVATION
    assert record.source == ClaimSource("code_observation", "driver-user", "scan:7", T2)
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("SELECT * FROM knowledge_claims WHERE claim_id = ?", (prior.claim_id,)).fetchone() == target_row
    current, = inspect_knowledge(operator, store, now=T2).claims
    assert (current.status, current.claim, current.fingerprint) == ("current", prior, before.fingerprint)
    assert current.why_current.conflicts == (record.claim_id,)

    after = _dump(store)
    _refused("stale-edit", challenge_knowledge, driver, store, **(args | {"statement": "Again."}))
    assert _dump(store) == after


@pytest.fixture
def correction(tmp_path: Path):
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    prior = _claim("policy", ClaimScope.for_project(scoped.project_id))
    store = _store(tmp_path, prior)
    before, = inspect_knowledge(scoped, store, now=T1).claims
    return scoped, store, dict(
        claim_id=prior.claim_id, expected_fingerprint=before.fingerprint,
        statement="Require review.", reason="Policy changed.", ref="issue:42", now=T2,
        base_revision="abcdef1234567",
    )


def _for_edit(edit, args: dict) -> dict:
    if edit is supersede_knowledge:
        return args
    return {key: value for key, value in args.items() if key != "base_revision"}


_REFUSAL_MESSAGES = {
    "untrusted-caller": "caller is not authorized for knowledge commands",
    "claim-unavailable": "claim is not available in this scope",
    "stale-edit": "claim is no longer current",
    "schema-mismatch": "knowledge store schema does not match",
    "store-unavailable": "knowledge store is not available",
    "unsupported-policy-change": "policy change is not supported",
}


def _dump(store: KnowledgeStore):
    if not store.path.exists():
        return None
    with closing(sqlite3.connect(store.path)) as conn:
        return list(conn.iterdump())


def _as_driver(edit, scoped, store, args, tmp_path):
    return build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web"), store, args


def _foreign_claim(edit, scoped, store, args, tmp_path):
    return build_scoped_query(_config(), caller="maxharris1", repo="other/web"), store, args


def _unknown_claim(edit, scoped, store, args, tmp_path):
    return scoped, store, args | {"claim_id": "absent"}


def _already_edited(edit, scoped, store, args, tmp_path):
    peer = build_scoped_query(_config(), caller="linear:op-1", repo="acme/web")
    edit(scoped, store, **_for_edit(edit, args))
    return peer, store, args | {"statement": "Peer correction."}


def _already_challenged(edit, scoped, store, args, tmp_path):
    driver = build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web")
    challenge_knowledge(driver, store, **_for_edit(challenge_knowledge, args))
    return driver, store, args | {"statement": "Second challenge."}


def _version_mismatch(edit, scoped, store, args, tmp_path):
    return scoped, store, args | {"expected_version": 2}


def _fingerprint_mismatch(edit, scoped, store, args, tmp_path):
    return scoped, store, args | {"expected_fingerprint": "0" * 64}


def _schema_unmigrated(edit, scoped, store, args, tmp_path):
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    return scoped, KnowledgeStore(empty), args


def _schema_future(edit, scoped, store, args, tmp_path):
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute("UPDATE knowledge_schema SET version = 99")
    return scoped, store, args


def _missing_store(edit, scoped, store, args, tmp_path):
    return scoped, KnowledgeStore(tmp_path / "missing.sqlite"), args


def _fingerprint_collision(edit, scoped, store, args, tmp_path):
    dry = _store(tmp_path, _claim("policy", ClaimScope.for_project(scoped.project_id)), name="dry.sqlite")
    taken = edit(scoped, dry, **_for_edit(edit, args)).record_fingerprint
    foreign = build_scoped_query(_config(), caller="maxharris1", repo="other/web")
    store.record(_claim("decoy", ClaimScope.for_project(foreign.project_id)))
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute("UPDATE knowledge_claims SET fingerprint = ? WHERE claim_id = 'decoy'", (taken,))
    return scoped, store, args


_EDITS = {"supersede": supersede_knowledge, "challenge": challenge_knowledge}
_SHARED_REFUSALS = [
    (_foreign_claim, "claim-unavailable", "foreign-claim"),
    (_unknown_claim, "claim-unavailable", "unknown-claim"),
    (_already_edited, "stale-edit", "already-edited"),
    (_version_mismatch, "stale-edit", "version-mismatch"),
    (_fingerprint_mismatch, "stale-edit", "fingerprint-mismatch"),
    (_schema_unmigrated, "schema-mismatch", "schema-unmigrated"),
    (_schema_future, "schema-mismatch", "schema-future"),
    (_missing_store, "store-unavailable", "missing-store"),
    (_fingerprint_collision, "stale-edit", "fingerprint-collision"),
]


@pytest.mark.parametrize(
    ("edit", "arrange", "code"),
    [
        pytest.param(supersede_knowledge, _as_driver, "untrusted-caller", id="supersede-driver"),
        pytest.param(challenge_knowledge, _already_challenged, "stale-edit", id="challenge-already-challenged"),
        *(
            pytest.param(edit, arrange, code, id=f"{name}-{case}")
            for name, edit in _EDITS.items()
            for arrange, code, case in _SHARED_REFUSALS
        ),
    ],
)
def test_cas_edit_refusals(correction, tmp_path: Path, edit, arrange, code):
    scoped, store, args = arrange(edit, *correction, tmp_path)
    before = _dump(store)
    with pytest.raises(KnowledgeCommandError) as error:
        edit(scoped, store, **_for_edit(edit, args))
    assert (error.value.code, str(error.value)) == (code, _REFUSAL_MESSAGES[code])
    assert _dump(store) == before


def test_operator_supersede_after_driver_challenge_still_succeeds(correction, tmp_path: Path):
    scoped, store, args = _already_challenged(challenge_knowledge, *correction, tmp_path)
    edit = supersede_knowledge(correction[0], store, **args)
    assert edit.target_state is ClaimState.SUPERSEDED


def _race(edits) -> list[str]:
    start = Barrier(len(edits), timeout=10)

    def write(edit):
        start.wait()
        try:
            edit()
        except KnowledgeCommandError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        return sorted(pool.map(write, edits))


def _states(store: KnowledgeStore) -> list[tuple[str]]:
    with closing(sqlite3.connect(store.path)) as conn:
        return conn.execute("SELECT state FROM knowledge_claims ORDER BY state").fetchall()


def test_concurrent_writers_exactly_one_wins(correction):
    scoped, store, args = correction
    edits = [
        partial(
            fn, scoped, store, **_for_edit(fn, args | {"statement": f"Edit {i}"}),
        )
        for i in range(6)
        for fn in (supersede_knowledge if i % 2 else challenge_knowledge,)
    ]
    assert _race(edits) == ["ok"] + ["stale-edit"] * 5
    assert _states(store) in ([("active",), ("superseded",)], [("conflicting",), ("conflicting",)])


def test_concurrent_driver_challenges_exactly_one_wins(correction):
    _, store, args = correction
    driver = build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web")
    challenge_args = _for_edit(challenge_knowledge, args)
    edits = [partial(challenge_knowledge, driver, store, **(challenge_args | {"statement": f"Edit {i}"})) for i in range(6)]
    assert _race(edits) == ["ok"] + ["stale-edit"] * 5
    assert _states(store) == [("active",), ("conflicting",)]


@pytest.mark.parametrize("edit", _EDITS.values(), ids=_EDITS.keys())
@pytest.mark.parametrize("operation", ["UPDATE", "INSERT"])
def test_edit_rolls_back_if_write_is_ignored(correction, operation, edit):
    scoped, store, args = correction
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute(f"CREATE TRIGGER skip BEFORE {operation} ON knowledge_claims BEGIN SELECT RAISE(IGNORE); END")
    original = _dump(store)
    _refused("stale-edit", edit, scoped, store, **_for_edit(edit, args))
    assert _dump(store) == original


@pytest.mark.parametrize("edit", _EDITS.values(), ids=_EDITS.keys())
def test_edit_refuses_invalid_edits_before_opening_store(correction, tmp_path: Path, edit):
    scoped, store, args = correction
    call_args = _for_edit(edit, args)
    missing = KnowledgeStore(tmp_path / "missing.sqlite")
    _refused("invalid-edit", edit, scoped, missing, **call_args, expected_version=True)
    _refused("invalid-edit", edit, scoped, missing, **(call_args | {"reason": " "}))
    _refused("foreign-project", edit, replace(scoped, repo=None), missing, **call_args)
    if edit is supersede_knowledge:
        _refused("invalid-edit", edit, scoped, missing, **call_args, authority="approved_intent")
        _refused("invalid-edit", edit, scoped, missing, **call_args, scope="project")
        _refused("invalid-edit", edit, scoped, missing, **call_args, supporting_evidence="ev")
        _refused("invalid-edit", edit, scoped, missing, **call_args, supporting_evidence=("ev",))
    assert not missing.path.exists()


def test_supersede_preserves_caller_transaction(correction):
    scoped, store, args = correction
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        injected = KnowledgeStore(store.path, connect=lambda: conn)
        _refused("store-unavailable", supersede_knowledge, scoped, injected, **args)
        assert conn.in_transaction
        conn.rollback()


def test_supersede_respects_hidden_lineage(tmp_path: Path):
    private = build_scoped_query(_config(), caller="maxharris1", repo="acme/web")
    public = build_scoped_query(_config(), caller="maxharris1", repo="other/web", include_global=True)
    prior, successor = supersede_claim(
        _claim("private", ClaimScope.for_project(private.project_id)), _claim("shared", ClaimScope.for_global())
    )
    store = _store(tmp_path, prior, successor)
    args = dict(statement="Updated", reason="Policy changed", ref="issue:42", now=T2, base_revision="abcdef1234567")
    hidden, = inspect_knowledge(private, store, now=T1).claims
    _refused(
        "stale-edit", supersede_knowledge, private, store, claim_id=prior.claim_id,
        expected_fingerprint=hidden.fingerprint, **args,
    )
    visible, = inspect_knowledge(public, store, now=T1).claims
    edit = supersede_knowledge(
        public, store, claim_id=successor.claim_id, expected_fingerprint=visible.fingerprint, **args,
    )
    assert edit.prior == visible.claim
    assert edit.prior_fingerprint == claim_fingerprint(successor)
    assert edit.human_review_required is True
    assert edit.protected_reasons == ("approved-doc", "approved-intent", "global-scope")


def _unprotected_claim(
    cid: str,
    scope: ClaimScope,
    *,
    claim_key: str = "fact.note",
    authority: ClaimAuthority = ClaimAuthority.VERIFIED_FACT,
    source_kind: str = "test_proof",
    actor: str = "gemini-bot",
    revision: ClaimRevision | None = None,
    **overrides,
) -> KnowledgeClaim:
    return _claim(
        cid,
        scope,
        claim_key=claim_key,
        authority=authority,
        source=ClaimSource(source_kind, actor, f"ref:{cid}", T0),
        revision=revision or ClaimRevision(version=1, git_sha="abcdef1234567", ref="main"),
        **overrides,
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {"authority": ClaimAuthority.VERIFIED_FACT, "source_kind": "test_proof", "claim_key": "fact.plain"},
            (),
            id="unprotected",
        ),
        pytest.param(
            {"authority": ClaimAuthority.APPROVED_INTENT, "source_kind": "human_decision", "claim_key": "fact.plain"},
            ("approved-intent",),
            id="approved-intent",
        ),
        pytest.param(
            {"authority": ClaimAuthority.VERIFIED_FACT, "source_kind": "approved_doc", "claim_key": "fact.plain"},
            ("approved-doc",),
            id="approved-doc",
        ),
        pytest.param(
            {"scope": ClaimScope.for_global(), "authority": ClaimAuthority.VERIFIED_FACT, "source_kind": "test_proof", "claim_key": "fact.plain"},
            ("global-scope",),
            id="global-scope",
        ),
        *(
            pytest.param(
                {"authority": ClaimAuthority.CODE_OBSERVATION, "source_kind": "code_observation", "claim_key": f"{prefix}item"},
                (f"protected-key:{prefix}",),
                id=f"prefix-{prefix}",
            )
            for prefix in (
                "policy.",
                "trust.",
                "approval.",
                "approver.",
                "hold.",
                "gate.",
                "workflow.",
                "rule_engine",
                "factory_md.",
                "orch_yml.",
                "credential.",
                "redaction.",
            )
        ),
        pytest.param(
            {"authority": ClaimAuthority.CODE_OBSERVATION, "source_kind": "code_observation", "claim_key": "rule_engine"},
            ("protected-key:rule_engine",),
            id="exact-rule_engine",
        ),
        pytest.param(
            {
                "scope": ClaimScope.for_global(),
                "authority": ClaimAuthority.APPROVED_INTENT,
                "source_kind": "approved_doc",
                "claim_key": "policy.gate",
            },
            ("approved-doc", "approved-intent", "global-scope", "protected-key:policy."),
            id="combined-sorted",
        ),
    ],
)
def test_assess_policy_protection_reasons(overrides, expected: PolicyProtection):
    alpha = project_id("proj-alpha")
    opts = dict(overrides)
    scope = opts.pop("scope", ClaimScope.for_project(alpha))
    claim = _unprotected_claim("c", scope, **opts)
    assert assess_policy_protection(claim) == expected


def test_inspect_reports_protected_reasons(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    scope = ClaimScope.for_project(alpha)
    protected_v1 = _claim("p1", scope, claim_key="policy.gate", statement="Rule v1.")
    protected_v2 = _claim(
        "p2",
        scope,
        claim_key="policy.gate",
        statement="Rule v2.",
        source=ClaimSource("human_decision", "maxharris1", "pr:1", T0),
        supersedes=(protected_v1.claim_id,),
    )
    plain = _unprotected_claim("plain", scope, claim_key="fact.plain")
    conflicting = _unprotected_claim(
        "wf-conf",
        scope,
        claim_key="workflow.ship",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
        state=ClaimState.CONFLICTING,
    )
    store = _store(tmp_path, protected_v1, protected_v2, plain, conflicting)
    scoped = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)

    res = inspect_knowledge(scoped, store, now=T1, include_superseded=True, include_conflicting=True)
    by_id = {str(item.claim.claim_id): item for item in res.claims}
    assert by_id["p2"].status == "current"
    assert by_id["p2"].protected_reasons == ("approved-intent", "protected-key:policy.")
    assert by_id["p1"].status == "withheld"
    assert by_id["p1"].protected_reasons == ("approved-doc", "approved-intent", "protected-key:policy.")
    assert by_id["plain"].status == "current"
    assert by_id["plain"].protected_reasons == ()
    assert by_id["wf-conf"].status == "withheld"
    assert by_id["wf-conf"].protected_reasons == ("protected-key:workflow.",)

    foreign = build_scoped_query(_config(), caller="maxharris1", repo="other/web", registry=reg)
    assert inspect_knowledge(
        foreign, store, now=T1, include_superseded=True, include_conflicting=True
    ).claims == ()
    _refused("untrusted-caller", build_scoped_query, _config(), caller="stranger", repo="acme/web", registry=reg)


def _policy_case_setup(tmp_path: Path, case: str):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")
    api_key = reg.resolve_binding("acme/api").repo_key
    op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    base_edit = dict(statement="Updated.", reason="Change policy.", ref="issue:99", now=T2)

    if case == "missing-base":
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return op, target, base_edit, "unsupported-policy-change"
    if case == "malformed-base":
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return op, target, base_edit | {"base_revision": "not-a-sha"}, "unsupported-policy-change"
    if case == "malformed-base-newline":
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return op, target, base_edit | {"base_revision": "abcdef1234567\n"}, "unsupported-policy-change"
    if case == "mismatched-base":
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return op, target, base_edit | {"base_revision": "1234567abcdef"}, "unsupported-policy-change"
    if case == "untrusted-ref":
        target = _claim(
            "t",
            ClaimScope.for_project(alpha),
            claim_key="policy.gate",
            revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="feature"),
        )
        return op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "no-anchor":
        target = _claim(
            "t",
            ClaimScope.for_project(alpha),
            claim_key="policy.gate",
            revision=ClaimRevision(version=1, git_sha=None, ref="main"),
        )
        return op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "unbacked-elevation":
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return (
            op,
            target,
            base_edit | {"authority": ClaimAuthority.APPROVED_INTENT, "base_revision": "abcdef1234567"},
            "unsupported-policy-change",
        )
    if case == "inferred-elevation":
        target = _unprotected_claim(
            "t",
            ClaimScope.for_project(alpha),
            authority=ClaimAuthority.INFERRED_PREFERENCE,
            source_kind="agent_inference",
        )
        return op, target, base_edit | {"authority": ClaimAuthority.VERIFIED_FACT}, "unsupported-policy-change"
    if case == "inferred-implicit-elevation":
        target = _unprotected_claim(
            "t",
            ClaimScope.for_project(alpha),
            authority=ClaimAuthority.INFERRED_PREFERENCE,
            source_kind="agent_inference",
        )
        return op, target, base_edit, "unsupported-policy-change"
    if case == "cross-project-scope":
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return op, target, base_edit | {"scope": ClaimScope.for_project(beta)}, "unsupported-policy-change"
    if case == "cross-repo-key-scope":
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return (
            op,
            target,
            base_edit | {"scope": ClaimScope.for_project(alpha, repo_key=api_key)},
            "unsupported-policy-change",
        )
    if case == "global-scope":
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return op, target, base_edit | {"scope": ClaimScope.for_global()}, "unsupported-policy-change"
    if case == "personal-to-project":
        op_personal = build_scoped_query(
            _config(), caller="maxharris1", repo="acme/web", registry=reg, owner_id="maxharris1"
        )
        target = _unprotected_claim("t", ClaimScope.for_personal("maxharris1", project_id=alpha))
        return op_personal, target, base_edit | {"scope": ClaimScope.for_project(alpha)}, "unsupported-policy-change"
    if case == "personal-to-other-owner":
        op_personal = build_scoped_query(
            _config(), caller="maxharris1", repo="acme/web", registry=reg, owner_id="maxharris1"
        )
        target = _unprotected_claim("t", ClaimScope.for_personal("maxharris1", project_id=alpha))
        return (
            op_personal,
            target,
            base_edit | {"scope": ClaimScope.for_personal("someone-else", project_id=alpha)},
            "unsupported-policy-change",
        )
    if case == "driver-promotion":
        driver = build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web", registry=reg)
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return (
            driver,
            target,
            base_edit
            | {
                "authority": ClaimAuthority.APPROVED_INTENT,
                "scope": ClaimScope.for_project(alpha),
                "base_revision": "abcdef1234567",
            },
            "untrusted-caller",
        )
    if case == "foreign-project-promote":
        other_op = build_scoped_query(_config(), caller="maxharris1", repo="other/web", registry=reg)
        target = _unprotected_claim("t", ClaimScope.for_project(alpha))
        return (
            other_op,
            target,
            base_edit | {"authority": ClaimAuthority.APPROVED_INTENT, "base_revision": "abcdef1234567"},
            "claim-unavailable",
        )
    if case == "project-only-untrusted-ref":
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=reg)
        target = _claim(
            "t",
            ClaimScope.for_project(alpha),
            claim_key="policy.gate",
            revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="feature"),
        )
        return project_op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "project-only-missing-ref":
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=reg)
        target = _claim(
            "t",
            ClaimScope.for_project(alpha),
            claim_key="policy.gate",
            revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref=None),
        )
        return project_op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "project-only-ambiguous-trusted-ref":
        split_reg = (
            ProjectIdentityRegistry.empty()
            .register_project("proj-alpha")
            .bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
            .bind_repo("proj-alpha", "acme/api", trusted_ref="dev", repo_id="gh-101")
        )
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=split_reg)
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return project_op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "project-only-mixed-unset-trusted-ref":
        mixed_reg = (
            ProjectIdentityRegistry.empty()
            .register_project("proj-alpha")
            .bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
            .bind_repo("proj-alpha", "acme/api", trusted_ref=None, repo_id="gh-101")
        )
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=mixed_reg)
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return project_op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "project-only-no-repos":
        empty_reg = ProjectIdentityRegistry.empty().register_project("proj-alpha")
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=empty_reg)
        target = _claim("t", ClaimScope.for_project(alpha), claim_key="policy.gate")
        return project_op, target, base_edit | {"base_revision": "abcdef1234567"}, "unsupported-policy-change"
    if case == "project-only-elevate-untrusted-ref":
        project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=reg)
        target = _unprotected_claim(
            "t",
            ClaimScope.for_project(alpha),
            revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="feature"),
        )
        backing = ClaimEvidence(kind="test_run", locator="tests/test_deploy.py::test_gate", summary="verified")
        return (
            project_op,
            target,
            base_edit
            | {
                "authority": ClaimAuthority.APPROVED_INTENT,
                "base_revision": "abcdef1234567",
                "supporting_evidence": (backing,),
            },
            "unsupported-policy-change",
        )
    raise AssertionError(f"unknown case {case}")


@pytest.mark.parametrize(
    "case",
    [
        "missing-base",
        "malformed-base",
        "malformed-base-newline",
        "mismatched-base",
        "untrusted-ref",
        "no-anchor",
        "unbacked-elevation",
        "inferred-elevation",
        "inferred-implicit-elevation",
        "cross-project-scope",
        "cross-repo-key-scope",
        "global-scope",
        "personal-to-project",
        "personal-to-other-owner",
        "driver-promotion",
        "foreign-project-promote",
        "project-only-untrusted-ref",
        "project-only-missing-ref",
        "project-only-ambiguous-trusted-ref",
        "project-only-mixed-unset-trusted-ref",
        "project-only-no-repos",
        "project-only-elevate-untrusted-ref",
    ],
)
def test_unsupported_policy_change_refusals(tmp_path: Path, case: str):
    scoped, target, extra, expected_code = _policy_case_setup(tmp_path, case)
    store = _store(tmp_path, target)
    before = _dump(store)
    with pytest.raises(KnowledgeCommandError) as error:
        supersede_knowledge(
            scoped,
            store,
            claim_id=target.claim_id,
            expected_fingerprint=claim_fingerprint(target),
            **extra,
        )
    assert (error.value.code, str(error.value)) == (expected_code, _REFUSAL_MESSAGES[expected_code])
    for leak in ("proj-alpha", "proj-beta", "acme/web", "other/web", "someone-else", "policy.gate"):
        assert leak not in str(error.value)
    assert _dump(store) == before

    if case in ("cross-project-scope", "cross-repo-key-scope", "global-scope"):
        missing = KnowledgeStore(tmp_path / "never-opened.sqlite")
        _refused(
            "unsupported-policy-change",
            supersede_knowledge,
            scoped,
            missing,
            claim_id=target.claim_id,
            expected_fingerprint=claim_fingerprint(target),
            **extra,
        )
        assert not missing.path.exists()


def test_protected_supersede_requires_review_and_records_reasons(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    target = _claim("gate", ClaimScope.for_project(alpha), claim_key="policy.gate", statement="Rule " + "x" * 2000)
    store = _store(tmp_path, target)
    before, = inspect_knowledge(op, store, now=T1).claims

    edit = supersede_knowledge(
        op,
        store,
        claim_id=target.claim_id,
        expected_fingerprint=before.fingerprint,
        statement="Require two approvals.",
        reason="Tightened gate " + "r" * 2000,
        ref="pr:5490",
        now=T2,
        base_revision="ABCDEF1234567",
    )
    expected = ("approved-doc", "approved-intent", "protected-key:policy.")
    assert edit.target_state is ClaimState.SUPERSEDED
    assert edit.human_review_required is True
    assert edit.protected_reasons == expected
    assert edit.record.evidence[0].summary.endswith(f" | Protected: {','.join(expected)}")
    assert all(len(ev.summary) <= 1024 for ev in edit.record.evidence)
    assert _reconstruct_reason([{"kind": ev.kind, "summary": ev.summary} for ev in edit.record.evidence]) == (
        "Tightened gate " + "r" * 2000
    )


def test_project_only_protected_supersede_and_direct_validate_guards(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")
    project_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=reg)
    repo_op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    target = _claim("gate", ClaimScope.for_project(alpha), claim_key="policy.gate")
    store = _store(tmp_path, target)

    edit = supersede_knowledge(
        project_op,
        store,
        claim_id=target.claim_id,
        expected_fingerprint=claim_fingerprint(target),
        statement="Require two approvals.",
        reason="Project-wide update on trusted ref.",
        ref="pr:5490",
        now=T2,
        base_revision="abcdef1234567",
    )
    assert edit.target_state is ClaimState.SUPERSEDED
    assert edit.human_review_required is True
    assert edit.protected_reasons == ("approved-doc", "approved-intent", "protected-key:policy.")

    untrusted_target = replace(target, revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="feature"))
    _refused(
        "unsupported-policy-change",
        validate_policy_change,
        repo_op,
        None,
        untrusted_target,
        base_revision="abcdef1234567",
    )
    _refused(
        "unsupported-policy-change",
        validate_policy_change,
        repo_op,
        reg.resolve_binding("other/web"),
        target,
        base_revision="abcdef1234567",
    )
    forged = RepoBinding(project_id=alpha, repo="acme/web", trusted_ref="feature", repo_id="gh-100")
    _refused(
        "unsupported-policy-change",
        validate_policy_change,
        repo_op,
        forged,
        untrusted_target,
        base_revision="abcdef1234567",
    )
    _refused(
        "unsupported-policy-change",
        validate_policy_change,
        repo_op,
        reg.resolve_binding("acme/web"),
        _claim("foreign", ClaimScope.for_project(beta), claim_key="policy.gate"),
        base_revision="abcdef1234567",
    )
    split_reg = (
        ProjectIdentityRegistry.empty()
        .register_project("proj-alpha")
        .bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
        .bind_repo("proj-alpha", "acme/api", trusted_ref="dev", repo_id="gh-101")
    )
    split_op = build_scoped_query(_config(), caller="maxharris1", project_id="proj-alpha", registry=split_reg)
    api_key = split_reg.resolve_binding("acme/api").repo_key
    api_target = _claim(
        "api-gate",
        ClaimScope.for_project(alpha, repo_key=api_key),
        claim_key="policy.gate",
        revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="main"),
    )
    _refused(
        "unsupported-policy-change",
        validate_policy_change,
        split_op,
        None,
        api_target,
        base_revision="abcdef1234567",
    )
    assert validate_policy_change(
        split_op,
        None,
        replace(api_target, revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="dev")),
        base_revision="abcdef1234567",
    ) == ("approved-doc", "approved-intent", "protected-key:policy.")
    _refused(
        "invalid-edit",
        validate_policy_change,
        repo_op,
        "acme/web",
        target,
        base_revision="abcdef1234567",
    )


def test_backed_elevation_succeeds(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    binding = reg.resolve_binding("acme/web")
    verified = _unprotected_claim("v1", ClaimScope.for_project(alpha), claim_key="fact.deploy")
    inferred = _unprotected_claim(
        "inf1",
        ClaimScope.for_project(alpha),
        claim_key="fact.style",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
        source_kind="agent_inference",
        revision=ClaimRevision(version=1, git_sha=None, ref="main"),
    )
    backing = ClaimEvidence(kind="test_run", locator="tests/test_deploy.py::test_gate", summary="verified")
    store = _store(tmp_path, verified, inferred)

    assert validate_policy_change(
        op,
        binding,
        verified,
        authority=ClaimAuthority.APPROVED_INTENT,
        scope=None,
        base_revision="abcdef1234567",
        supporting_evidence=(backing,),
    ) == ("approved-intent",)

    elevated = supersede_knowledge(
        op,
        store,
        claim_id=verified.claim_id,
        expected_fingerprint=claim_fingerprint(verified),
        statement="Deploy only from main.",
        reason="Promoted to policy.",
        ref="pr:5490",
        now=T2,
        authority=ClaimAuthority.APPROVED_INTENT,
        base_revision="abcdef1234567",
        supporting_evidence=(backing,),
    )
    assert elevated.human_review_required is True
    assert elevated.protected_reasons == ("approved-intent",)
    assert elevated.record.authority is ClaimAuthority.APPROVED_INTENT
    assert len(elevated.record.evidence) == 2
    assert elevated.record.evidence[0].kind == "decision_record"
    assert elevated.record.evidence[0].summary.endswith(" | Protected: approved-intent")
    assert elevated.record.evidence[1] == backing

    promoted_inf = supersede_knowledge(
        op,
        store,
        claim_id=inferred.claim_id,
        expected_fingerprint=claim_fingerprint(inferred),
        statement="Use explicit dataclasses.",
        reason="Backed by test.",
        ref="pr:5490",
        now=T2,
        authority=ClaimAuthority.VERIFIED_FACT,
        supporting_evidence=(backing,),
    )
    assert promoted_inf.human_review_required is False
    assert promoted_inf.protected_reasons == ()
    assert promoted_inf.record.authority is ClaimAuthority.VERIFIED_FACT
    assert len(promoted_inf.record.evidence) == 2
    assert promoted_inf.record.evidence[1] == backing


def test_driver_challenge_of_protected_observation_keeps_target_active(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    driver = build_scoped_query(_config(), caller="driver-user", role="driver", repo="acme/web", registry=reg)
    protected_obs = _unprotected_claim(
        "wf-obs",
        ClaimScope.for_project(alpha),
        claim_key="workflow.gate",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
    )
    plain_obs = _unprotected_claim(
        "plain-obs",
        ClaimScope.for_project(alpha),
        claim_key="fact.note",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
    )
    store = _store(tmp_path, protected_obs, plain_obs)
    with closing(sqlite3.connect(store.path)) as conn:
        before_row = conn.execute(
            "SELECT * FROM knowledge_claims WHERE claim_id = ?", (protected_obs.claim_id,)
        ).fetchone()

    edit = challenge_knowledge(
        driver,
        store,
        claim_id=protected_obs.claim_id,
        expected_fingerprint=claim_fingerprint(protected_obs),
        statement="Gate skipped on branch.",
        reason="Observed in scan.",
        ref="scan:8",
        now=T2,
    )
    assert edit.target_state is ClaimState.ACTIVE
    assert edit.human_review_required is True
    assert edit.protected_reasons == ("protected-key:workflow.",)
    assert edit.record.state is ClaimState.CONFLICTING
    assert edit.record.evidence[0].summary.endswith(" | Protected: protected-key:workflow.")
    with closing(sqlite3.connect(store.path)) as conn:
        after_row = conn.execute(
            "SELECT * FROM knowledge_claims WHERE claim_id = ?", (protected_obs.claim_id,)
        ).fetchone()
    assert after_row == before_row

    plain_edit = challenge_knowledge(
        driver,
        store,
        claim_id=plain_obs.claim_id,
        expected_fingerprint=claim_fingerprint(plain_obs),
        statement="Note outdated.",
        reason="Observed in scan.",
        ref="scan:9",
        now=T2,
    )
    assert plain_edit.target_state is ClaimState.CONFLICTING
    assert plain_edit.human_review_required is False
    assert plain_edit.protected_reasons == ()


def test_operator_challenge_of_protected_claim_flags_review(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)
    target = _unprotected_claim(
        "gate-obs",
        ClaimScope.for_project(alpha),
        claim_key="rule_engine.ship",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
    )
    store = _store(tmp_path, target)

    edit = challenge_knowledge(
        op,
        store,
        claim_id=target.claim_id,
        expected_fingerprint=claim_fingerprint(target),
        statement="Ship gate requires human review.",
        reason="Conflicts with invariant.",
        ref="issue:5284",
        now=T2,
    )
    assert edit.target_state is ClaimState.CONFLICTING
    assert edit.human_review_required is True
    assert edit.protected_reasons == ("protected-key:rule_engine",)
    assert edit.record.evidence[0].summary.endswith(" | Protected: protected-key:rule_engine")


def test_policy_edits_leave_bot_trust_and_workflow_tables_untouched(tmp_path: Path):
    db_path = tmp_path / "shared.sqlite"
    queue = SQLiteJobQueue(db_path, clock=lambda: 1.0)
    StateSchema(state_path=db_path, connect=queue.connect).initialize()
    with queue.connect() as conn:
        conn.execute(
            "INSERT INTO jobs ("
            "id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id, "
            "timeout_seconds, generation, attempt, state, created_at, last_activity_at"
            ") VALUES ('job-1', 'dk-1', 'acme/web', '5284', 'build', 'gemini-bot', 'c-1', 3600, 1, 1, 'queued', 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES ('acme/web', '5284', 'building')"
        )
        conn.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES ('acme/web', '5284', 'planning', 'building', 1.0, 'poller')"
        )

    def _workflow_snapshot() -> dict[str, list[tuple]]:
        with closing(sqlite3.connect(db_path)) as conn:
            return {
                table: conn.execute(f"SELECT * FROM {table}").fetchall()
                for table in ("jobs", "ticket_state", "ticket_transitions")
            }

    config = _config()
    trust_before = (
        dict(config.trusted_logins),
        config.approver_logins,
        dict(config.trusted_linear_users),
        config.approver_linear_users,
    )
    tables_before = _workflow_snapshot()

    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    op = build_scoped_query(config, caller="maxharris1", repo="acme/web", registry=reg)
    driver = build_scoped_query(config, caller="driver-user", role="driver", repo="acme/web", registry=reg)
    store = KnowledgeStore(db_path)

    policy_claim = _claim("pol", ClaimScope.for_project(alpha), claim_key="policy.gate")
    obs_claim = _unprotected_claim(
        "wf",
        ClaimScope.for_project(alpha),
        claim_key="workflow.ship",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
    )
    gate_claim = _unprotected_claim(
        "gt",
        ClaimScope.for_project(alpha),
        claim_key="rule_engine.ship",
        authority=ClaimAuthority.CODE_OBSERVATION,
        source_kind="code_observation",
    )
    elev_claim = _unprotected_claim("ev", ClaimScope.for_project(alpha), claim_key="fact.deploy")
    for claim in (policy_claim, obs_claim, gate_claim, elev_claim):
        store.record(claim)

    inspect_knowledge(op, store, now=T1)
    _refused(
        "unsupported-policy-change",
        supersede_knowledge,
        op,
        store,
        claim_id=policy_claim.claim_id,
        expected_fingerprint=claim_fingerprint(policy_claim),
        statement="Bad.",
        reason="Missing base.",
        ref="issue:1",
        now=T2,
    )
    supersede_knowledge(
        op,
        store,
        claim_id=policy_claim.claim_id,
        expected_fingerprint=claim_fingerprint(policy_claim),
        statement="Updated gate.",
        reason="Approved.",
        ref="pr:1",
        now=T2,
        base_revision="abcdef1234567",
    )
    supersede_knowledge(
        op,
        store,
        claim_id=elev_claim.claim_id,
        expected_fingerprint=claim_fingerprint(elev_claim),
        statement="Promoted.",
        reason="Backed.",
        ref="pr:2",
        now=T2,
        authority=ClaimAuthority.APPROVED_INTENT,
        base_revision="abcdef1234567",
        supporting_evidence=(ClaimEvidence(kind="test_run", locator="tests/t.py::test_ok", summary="ok"),),
    )
    challenge_knowledge(
        driver,
        store,
        claim_id=obs_claim.claim_id,
        expected_fingerprint=claim_fingerprint(obs_claim),
        statement="Disputed.",
        reason="Scan mismatch.",
        ref="scan:1",
        now=T2,
    )
    challenge_knowledge(
        op,
        store,
        claim_id=gate_claim.claim_id,
        expected_fingerprint=claim_fingerprint(gate_claim),
        statement="Confirmed conflict.",
        reason="Review required.",
        ref="issue:2",
        now=T2,
    )

    assert _workflow_snapshot() == tables_before
    assert (
        dict(config.trusted_logins),
        config.approver_logins,
        dict(config.trusted_linear_users),
        config.approver_linear_users,
    ) == trust_before


_CLI_ORCH = """\
poll_seconds: 30
projects:
  - repo: acme/web
  - repo: other/web
    grok_bot: custom-bot
trusted_logins:
  maxharris1: [grok-bot]
  driver-user: [custom-bot]
  plain-user: [not-a-bot]
"""
_FOREIGN_STATEMENT = "Other project's restricted rollout secret."


def _cli_setup(tmp_path: Path, *claims: KnowledgeClaim) -> tuple[list[str], Path]:
    orch = tmp_path / "orch.yml"
    orch.write_text(_CLI_ORCH, encoding="utf-8")
    foreign = _claim(
        "foreign", ClaimScope.for_project(default_project_id("other/web")), statement=_FOREIGN_STATEMENT
    )
    store = _store(tmp_path, foreign, *claims)
    return ["--orch", str(orch), "--db", str(store.path)], store.path


def _cli(capsys, *argv: str, command: str = "inspect") -> tuple[int, str, str]:
    from lib.cli import main

    code = main(["knowledge", command, *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_inspect_explains_why_current(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    current = _claim("c3", scope, claim_key="policy.gate", statement="Rule v3.", supersedes=(claim_id("c2"),))
    setup, db = _cli_setup(
        tmp_path,
        _claim("c2", scope, claim_key="policy.gate", statement="Rule v2."),
        current,
        _claim(
            "low", scope, claim_key="policy.gate", statement="Outranked.", authority=ClaimAuthority.VERIFIED_FACT,
            source=ClaimSource(kind="test_proof", actor="gemini-bot", ref="test:1", recorded_at=T0),
        ),
    )
    before = db.read_bytes()
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]

    code, out, err = _cli(capsys, *base, "--json")
    assert (code, err) == (0, "")
    payload = json.loads(out)
    assert (payload["ok"], payload["command"], payload["project_id"], payload["repo"]) == (
        True, "inspect", web, "acme/web"
    )
    (item,) = payload["claims"]
    assert (item["claim_id"], item["status"], item["withheld_reason"]) == ("c3", "current", None)
    assert item["fingerprint"] == claim_fingerprint(current)
    assert item["claim"]["statement"] == "Rule v3."
    assert item["protected_reasons"] == ["approved-doc", "approved-intent", "protected-key:policy."]
    why = item["why_current"]
    assert why["scope_match"] == "permitted-project"
    assert (why["authority"], why["authority_rank"]) == ("approved_intent", ClaimAuthority.APPROVED_INTENT.rank)
    assert (why["supersedes"], why["overridden_claim_ids"], why["conflicts"]) == (["c2"], ["low"], [])
    assert (why["freshness"], why["expires_at"]) == ("no-expiry", None)
    assert why["revision_anchor"] == "main@abcdef1234567 (v1)"
    assert "supersedes 1; overrides 1" in why["summary"]

    code, out, err = _cli(capsys, *base)
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == ["c3  current  policy.gate  approved_intent v1", "  statement: Rule v3."]
    assert f"  why: {why['summary']}" in out
    assert "  source: approved_doc by maxharris1 (ref:c3)" in out
    assert "  protected: approved-doc, approved-intent, protected-key:policy." in out
    assert f"  fingerprint: {claim_fingerprint(current)}" in out

    code, out, _ = _cli(capsys, *base, "--claim-key", "fact.none")
    assert (code, out) == (0, f"no claims in scope for {web}\n")
    assert db.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["knowledge.sqlite", "orch.yml"]


def test_cli_inspect_shows_correction_and_stale_token_is_refused(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    prior = _claim("policy", ClaimScope.for_project(web), statement="Ship on green CI.")
    setup, db = _cli_setup(tmp_path, prior)
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup, "--json"]

    _code, out, _ = _cli(capsys, *base)
    (token,) = json.loads(out)["claims"]
    scoped = build_scoped_query(common._runtime_config(tmp_path / "orch.yml"), caller="maxharris1", repo="acme/web")
    edit = {
        "claim_id": token["claim_id"],
        "expected_fingerprint": token["fingerprint"],
        "expected_version": token["claim"]["revision"]["version"],
        "statement": "Ship after human review.",
        "reason": "Risk policy changed.",
        "ref": "issue:42",
        "base_revision": "abcdef1234567",
    }
    record = supersede_knowledge(scoped, KnowledgeStore(db), **edit).record

    code, out, _ = _cli(capsys, *base, "--include", "superseded")
    assert code == 0
    history, current = sorted(json.loads(out)["claims"], key=lambda item: item["status"] == "current")
    assert (current["claim_id"], current["status"]) == (record.claim_id, "current")
    assert current["claim"]["revision"]["version"] == 2
    assert current["claim"]["statement"] == "Ship after human review."
    assert (current["claim"]["source"]["actor"], current["claim"]["source"]["ref"]) == ("maxharris1", "issue:42")
    (evidence,) = current["claim"]["evidence"]
    assert evidence["summary"].startswith("Prior: Ship on green CI. | Reason: Risk policy changed.")
    assert evidence["digest"] == f"sha256:{token['fingerprint']}"
    assert current["why_current"]["supersedes"] == ["policy"]
    assert (history["claim_id"], history["withheld_reason"]) == ("policy", "superseded")
    assert history["related_claim_ids"] == [record.claim_id]

    _code, out, _ = _cli(capsys, *base[:-1], "--include", "superseded")
    assert "  evidence: Prior: Ship on green CI. | Reason: Risk policy changed." in out
    assert "  source: human_decision by maxharris1 (issue:42)" in out
    assert "  why: withheld (superseded):" in out

    _refused("stale-edit", supersede_knowledge, scoped, KnowledgeStore(db), **edit)


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--caller", "maxharris1", "--repo", "stranger/app"], "foreign-project"),
        (["--caller", "maxharris1", "--project", "repo:nobody:nothing"], "foreign-project"),
        (["--caller", "stranger", "--repo", "acme/web"], "untrusted-caller"),
        (["--caller", "plain-user", "--role", "driver", "--repo", "acme/web"], "untrusted-caller"),
        (["--caller", "maxharris1", "--repo", "acme/web", "--owner", "someone-else"], "foreign-owner"),
    ],
)
def test_cli_inspect_refusals_are_structured_and_leak_nothing(tmp_path: Path, capsys, args, code):
    setup, _db = _cli_setup(tmp_path, _claim("mine", ClaimScope.for_project(default_project_id("acme/web"))))

    status, out, err = _cli(capsys, *args, *setup, "--json")
    assert (status, err) == (1, "")
    refusal = json.loads(out)
    assert (refusal["ok"], refusal["command"], refusal["error"]["code"]) == (False, "inspect", code)
    assert set(refusal) == {"ok", "command", "error"}

    status, human_out, human_err = _cli(capsys, *args, *setup)
    assert (status, human_out) == (1, "")
    assert human_err == f"orch knowledge inspect: refused ({code}): {refusal['error']['message']}\n"
    for text in (out, human_err):
        assert _FOREIGN_STATEMENT not in text and "Restricted fact mine" not in text


def test_cli_inspect_never_shows_foreign_claims(tmp_path: Path, capsys):
    setup, _db = _cli_setup(tmp_path, _claim("mine", ClaimScope.for_project(default_project_id("acme/web"))))
    includes = [arg for name in ("superseded", "expired", "conflicting", "overridden", "revoked")
                for arg in ("--include", name)]
    base = ["--caller", "maxharris1", "--repo", "acme/web", "--include-global", *includes, *setup]

    code, out, _ = _cli(capsys, *base, "--json")
    assert code == 0
    assert [item["claim_id"] for item in json.loads(out)["claims"]] == ["mine"]
    code, human, _ = _cli(capsys, *base)
    assert code == 0
    for text in (out, human):
        assert _FOREIGN_STATEMENT not in text and "foreign" not in text


def test_cli_supersede_records_prior_reason_and_provenance(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    prior = _unprotected_claim("fact1", scope, claim_key="fact.deploy", statement="Deploy via script.")
    setup, _db = _cli_setup(tmp_path, prior)
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]

    code, out, err = _cli(capsys, *base, "--json")
    assert (code, err) == (0, "")
    (token,) = json.loads(out)["claims"]

    code, out, err = _cli(
        capsys,
        *base,
        "--claim-id", token["claim_id"],
        "--expected-fingerprint", token["fingerprint"],
        "--expected-version", str(token["claim"]["revision"]["version"]),
        "--statement", "Deploy via CI workflow.",
        "--reason", "Migrated to GitHub Actions.",
        "--ref", "pr:5630",
        "--url", "https://example.com/pr/5630",
        "--json",
        command="supersede",
    )
    assert (code, err) == (0, "")
    first = json.loads(out)
    assert (first["ok"], first["command"], first["project_id"]) == (True, "supersede", web)
    assert first["prior"] == {
        "claim_id": "fact1",
        "fingerprint": token["fingerprint"],
        "version": 1,
        "statement": "Deploy via script.",
    }
    assert (first["target_state"], first["human_review_required"], first["protected_reasons"]) == (
        "superseded", False, []
    )
    rec1 = first["record"]
    assert rec1["claim_id"].startswith("supersede:")
    assert (rec1["statement"], rec1["revision"]["version"]) == ("Deploy via CI workflow.", 2)
    assert (rec1["source"]["actor"], rec1["source"]["ref"], rec1["source"]["url"]) == (
        "maxharris1", "pr:5630", "https://example.com/pr/5630"
    )
    (ev1,) = rec1["evidence"]
    assert ev1["summary"] == "Prior: Deploy via script. | Reason: Migrated to GitHub Actions."
    assert ev1["digest"] == f"sha256:{token['fingerprint']}"

    code, human, err = _cli(
        capsys,
        *base,
        "--claim-id", rec1["claim_id"],
        "--expected-fingerprint", first["record_fingerprint"],
        "--expected-version", "2",
        "--statement", "Deploy via signed workflow.",
        "--reason", "Require signed artifacts.",
        "--ref", "pr:5631",
        "--url", "https://example.com/pr/5631",
        command="supersede",
    )
    assert (code, err) == (0, "")
    lines = human.splitlines()
    assert lines[0].startswith(f"supersede  {rec1['claim_id']} v2 -> supersede:")
    assert lines[0].endswith("  fact.deploy  verified_fact  target=superseded")
    assert "  prior: Deploy via CI workflow." in lines
    assert "  statement: Deploy via signed workflow." in lines
    assert "  source: human_decision by maxharris1 (pr:5631) https://example.com/pr/5631" in lines
    assert "  evidence: Prior: Deploy via CI workflow. | Reason: Require signed artifacts." in lines
    assert "  human review required: no" in lines
    assert any(line.startswith("  fingerprint: ") for line in lines)

    code, out, err = _cli(capsys, *base, "--include", "superseded", "--json")
    assert (code, err) == (0, "")
    items = json.loads(out)["claims"]
    current = [item for item in items if item["status"] == "current"]
    assert len(current) == 1
    assert current[0]["claim"]["revision"]["version"] == 3
    assert current[0]["claim"]["statement"] == "Deploy via signed workflow."
    assert f"  fingerprint: {current[0]['fingerprint']}" in lines
    assert set(current[0]["why_current"]["supersedes"]) == {"fact1", rec1["claim_id"]}
    superseded_ids = {item["claim_id"] for item in items if item["withheld_reason"] == "superseded"}
    assert superseded_ids == {"fact1", rec1["claim_id"]}


def test_cli_challenge_records_provenance(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    obs = _unprotected_claim(
        "obs", scope, claim_key="fact.lint", statement="Linter runs flake8.",
        authority=ClaimAuthority.CODE_OBSERVATION, source_kind="code_observation",
    )
    verified = _unprotected_claim(
        "ver", scope, claim_key="fact.ci", statement="CI requires pytest.",
        authority=ClaimAuthority.VERIFIED_FACT, source_kind="test_proof",
    )
    setup, _db = _cli_setup(tmp_path, obs, verified)

    code, out, err = _cli(
        capsys,
        "--caller", "maxharris1", "--repo", "acme/web", *setup,
        "--claim-id", "obs",
        "--expected-fingerprint", claim_fingerprint(obs),
        "--statement", "Linter uses ruff.",
        "--reason", "Config switched to ruff.",
        "--ref", "issue:101",
        "--json",
        command="challenge",
    )
    assert (code, err) == (0, "")
    op_edit = json.loads(out)
    assert (op_edit["ok"], op_edit["command"], op_edit["target_state"]) == (True, "challenge", "conflicting")
    assert (op_edit["human_review_required"], op_edit["protected_reasons"]) == (False, [])
    assert op_edit["prior"]["statement"] == "Linter runs flake8."
    assert op_edit["record"]["state"] == "conflicting"
    assert op_edit["record"]["source"]["actor"] == "maxharris1"
    assert op_edit["record"]["evidence"][0]["summary"] == (
        "Prior: Linter runs flake8. | Reason: Config switched to ruff."
    )

    code, human, err = _cli(
        capsys,
        "--caller", "driver-user", "--role", "driver", "--repo", "acme/web", *setup,
        "--claim-id", "ver",
        "--expected-fingerprint", claim_fingerprint(verified),
        "--statement", "CI also runs ruff.",
        "--reason", "Observed in workflow file.",
        "--ref", "scan:1",
        command="challenge",
    )
    assert (code, err) == (0, "")
    lines = human.splitlines()
    assert lines[0].startswith("challenge  ver v1 -> challenge:")
    assert lines[0].endswith("  fact.ci  code_observation  target=active")
    assert "  prior: CI requires pytest." in lines
    assert "  statement: CI also runs ruff." in lines
    assert "  source: code_observation by driver-user (scan:1)" in lines
    assert "  evidence: Prior: CI requires pytest. | Reason: Observed in workflow file." in lines
    assert "  human review required: yes" in lines

    code, out, _ = _cli(
        capsys, "--caller", "maxharris1", "--repo", "acme/web", *setup,
        "--claim-key", "fact.ci", "--include", "conflicting", "--json",
    )
    assert code == 0
    by_status = {item["status"]: item for item in json.loads(out)["claims"]}
    assert by_status["current"]["claim_id"] == "ver"
    assert by_status["withheld"]["withheld_reason"] == "conflicting"
    assert by_status["current"]["why_current"]["conflicts"] == [by_status["withheld"]["claim_id"]]


def test_cli_stale_edit_is_refused(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    prior = _unprotected_claim("fact1", ClaimScope.for_project(web), statement="Original fact.")
    setup, db = _cli_setup(tmp_path, prior)
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]
    fp1 = claim_fingerprint(prior)

    code, out, err = _cli(
        capsys, *base, "--claim-id", "fact1", "--expected-fingerprint", fp1,
        "--statement", "Updated fact.", "--reason", "Correction.", "--ref", "pr:1", "--json",
        command="supersede",
    )
    assert (code, err) == (0, "")
    rec2 = json.loads(out)
    before = db.read_bytes()

    stale_cases = [
        ("supersede", "fact1", fp1, []),
        ("challenge", "fact1", fp1, []),
        ("supersede", rec2["record"]["claim_id"], rec2["record_fingerprint"], ["--expected-version", "1"]),
        ("challenge", rec2["record"]["claim_id"], rec2["record_fingerprint"], ["--expected-version", "1"]),
    ]
    for cmd, cid, fp, extra in stale_cases:
        args = [
            *base, "--claim-id", cid, "--expected-fingerprint", fp, *extra,
            "--statement", "Stale write.", "--reason", "Race.", "--ref", "pr:2",
        ]
        code, out, err = _cli(capsys, *args, "--json", command=cmd)
        assert (code, err) == (1, "")
        refusal = json.loads(out)
        assert (refusal["ok"], refusal["command"], refusal["error"]["code"]) == (False, cmd, "stale-edit")

        code, human_out, human_err = _cli(capsys, *args, command=cmd)
        assert (code, human_out) == (1, "")
        assert human_err == f"orch knowledge {cmd}: refused (stale-edit): {refusal['error']['message']}\n"
        assert db.read_bytes() == before


@pytest.mark.parametrize(
    ("cmd", "target", "scope_args", "extra_args", "code"),
    [
        ("challenge", "mine", ["--caller", "maxharris1", "--repo", "stranger/app"], [], "foreign-project"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "stranger/app"], [], "foreign-project"),
        ("challenge", "mine", ["--caller", "maxharris1", "--project", "repo:nobody:nothing"], [], "foreign-project"),
        ("supersede", "mine", ["--caller", "maxharris1", "--project", "repo:nobody:nothing"], [], "foreign-project"),
        ("challenge", "mine", ["--caller", "stranger", "--repo", "acme/web"], [], "untrusted-caller"),
        ("supersede", "mine", ["--caller", "stranger", "--repo", "acme/web"], [], "untrusted-caller"),
        ("supersede", "mine", ["--caller", "driver-user", "--role", "driver", "--repo", "acme/web"],
         ["--evidence", "bogus", "", ""], "untrusted-caller"),
        ("challenge", "mine", ["--caller", "maxharris1", "--repo", "acme/web", "--owner", "someone-else"],
         [], "foreign-owner"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "acme/web", "--owner", "someone-else"],
         [], "foreign-owner"),
        ("challenge", "foreign", ["--caller", "maxharris1", "--repo", "acme/web"], [], "claim-unavailable"),
        ("supersede", "foreign", ["--caller", "maxharris1", "--repo", "acme/web"], [], "claim-unavailable"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "acme/web"],
         ["--authority", "approved_intent", "--base-revision", "abcdef1234567"], "unsupported-policy-change"),
        ("supersede", "policy", ["--caller", "maxharris1", "--repo", "acme/web"], [], "unsupported-policy-change"),
        ("supersede", "policy", ["--caller", "maxharris1", "--repo", "acme/web"],
         ["--base-revision", "0000000000000"], "unsupported-policy-change"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "acme/web"],
         ["--evidence", "bogus", "loc", "summary"], "invalid-edit"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "acme/web"],
         ["--evidence", "test_run", "   ", "summary"], "invalid-edit"),
        ("supersede", "mine", ["--caller", "maxharris1", "--repo", "acme/web"],
         ["--authority", "code_observation"], "invalid-edit"),
    ],
)
def test_cli_edit_refusals_are_structured_and_leak_nothing(
    tmp_path: Path, capsys, cmd, target, scope_args, extra_args, code
):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    mine = _unprotected_claim("mine", scope, statement="Restricted fact mine.")
    policy = _claim("policy", scope, claim_key="policy.gate", statement="Restricted gate rule.")
    setup, db = _cli_setup(tmp_path, mine, policy)
    fingerprints = {
        "mine": claim_fingerprint(mine),
        "policy": claim_fingerprint(policy),
        "foreign": "a" * 64,
    }
    before = db.read_bytes()
    args = [
        *scope_args, *setup,
        "--claim-id", target,
        "--expected-fingerprint", fingerprints[target],
        "--statement", "Attempted change.",
        "--reason", "Should refuse.",
        "--ref", "pr:9",
        *extra_args,
    ]

    status, out, err = _cli(capsys, *args, "--json", command=cmd)
    assert (status, err) == (1, "")
    refusal = json.loads(out)
    assert (refusal["ok"], refusal["command"], refusal["error"]["code"]) == (False, cmd, code)
    assert set(refusal) == {"ok", "command", "error"}

    status, human_out, human_err = _cli(capsys, *args, command=cmd)
    assert (status, human_out) == (1, "")
    assert human_err == f"orch knowledge {cmd}: refused ({code}): {refusal['error']['message']}\n"
    for text in (out, human_err):
        assert _FOREIGN_STATEMENT not in text
        assert "Restricted gate rule." not in text
        assert "Restricted fact mine." not in text
    assert db.read_bytes() == before


def test_cli_backed_promotion_succeeds(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    ev1 = _unprotected_claim("ev1", scope, claim_key="fact.one", statement="Fact one.")
    ev2 = _unprotected_claim("ev2", scope, claim_key="fact.two", statement="Fact two.")
    setup, _db = _cli_setup(tmp_path, ev1, ev2)
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]

    code, out, err = _cli(
        capsys,
        *base,
        "--claim-id", "ev1",
        "--expected-fingerprint", claim_fingerprint(ev1),
        "--statement", "Promoted fact one.",
        "--reason", "Backed by test suite.",
        "--ref", "pr:77",
        "--authority", "approved_intent",
        "--base-revision", "abcdef1234567",
        "--evidence", "test_run", "tests/t.py::test_ok", "Verified by CI",
        "--json",
        command="supersede",
    )
    assert (code, err) == (0, "")
    promoted = json.loads(out)
    assert (promoted["ok"], promoted["command"], promoted["target_state"]) == (True, "supersede", "superseded")
    assert (promoted["human_review_required"], promoted["protected_reasons"]) == (True, ["approved-intent"])
    assert promoted["record"]["authority"] == "approved_intent"
    assert len(promoted["record"]["evidence"]) == 2
    assert promoted["record"]["evidence"][0]["summary"] == (
        "Prior: Fact one. | Reason: Backed by test suite. | Protected: approved-intent"
    )
    assert promoted["record"]["evidence"][1] == {
        "digest": None,
        "kind": "test_run",
        "locator": "tests/t.py::test_ok",
        "observed_at": None,
        "summary": "Verified by CI",
    }

    code, human, err = _cli(
        capsys,
        *base,
        "--claim-id", "ev2",
        "--expected-fingerprint", claim_fingerprint(ev2),
        "--statement", "Promoted fact two.",
        "--reason", "Backed by test suite.",
        "--ref", "pr:78",
        "--authority", "approved_intent",
        "--base-revision", "abcdef1234567",
        "--evidence", "test_run", "tests/t.py::test_ok", "Verified by CI",
        command="supersede",
    )
    assert (code, err) == (0, "")
    assert "  evidence: Verified by CI\n" in human
    assert "  human review required: yes (approved-intent)\n" in human
    assert "  fingerprint: " in human

    code, out, _ = _cli(capsys, *base, "--claim-id", promoted["record"]["claim_id"], "--json")
    assert code == 0
    (inspected,) = json.loads(out)["claims"]
    assert inspected["claim"]["authority"] == "approved_intent"
    assert len(inspected["claim"]["evidence"]) == 2


def test_cli_knowledge_usage_and_setup_errors(tmp_path: Path, capsys, monkeypatch):
    from lib.cli import USAGE, main

    assert "  knowledge        " in USAGE
    assert "knowledge inspect --caller ID" in USAGE
    assert "knowledge challenge --caller ID" in USAGE
    assert "knowledge supersede --caller ID" in USAGE
    assert main(["knowledge"]) == 2
    setup, _db = _cli_setup(tmp_path)
    orch_args = setup[:2]

    monkeypatch.delenv("ORCH_DB", raising=False)
    code, out, err = _cli(capsys, "--caller", "maxharris1", "--repo", "acme/web", *orch_args)
    assert (code, out) == (2, "")
    assert "pass --db or set ORCH_DB" in err

    edit_args = [
        "--caller", "maxharris1", "--repo", "acme/web", *orch_args,
        "--claim-id", "c1", "--expected-fingerprint", "a" * 64,
        "--statement", "New.", "--reason", "Why.", "--ref", "pr:1",
    ]
    missing = tmp_path / "missing.sqlite"
    for cmd in ("challenge", "supersede"):
        code, out, err = _cli(capsys, *edit_args, command=cmd)
        assert (code, out) == (2, "")
        assert "pass --db or set ORCH_DB" in err

        code, out, _ = _cli(capsys, *edit_args, "--db", str(missing), "--json", command=cmd)
        assert code == 1
        assert json.loads(out)["error"]["code"] == "store-unavailable"
        assert not missing.exists()

    code, out, _ = _cli(capsys, "--caller", "maxharris1", "--repo", "acme/web", *orch_args, "--db", str(missing), "--json")
    assert code == 1
    assert json.loads(out)["error"]["code"] == "store-unavailable"
    assert not missing.exists()

    bad = tmp_path / "bad.yml"
    bad.write_text("projects: nope\n", encoding="utf-8")
    code, _, _ = _cli(capsys, "--caller", "maxharris1", "--repo", "acme/web", "--orch", str(bad), "--db", str(missing))
    assert code == 2


def _reconstruct_reason(evidence_items: list[dict[str, object]]) -> str:
    parts: list[str] = []
    for index, item in enumerate(evidence_items):
        if item["kind"] != "decision_record":
            continue
        summary = str(item["summary"])
        marker = " | Reason: " if index == 0 else "Reason: "
        if marker not in summary:
            continue
        body = summary.split(marker, 1)[1]
        if " | Protected: " in body:
            body = body.rsplit(" | Protected: ", 1)[0]
        if " | Part " in body:
            body = body.rsplit(" | Part ", 1)[0]
        parts.append(body)
    return "".join(parts)


@pytest.mark.parametrize("cmd", ["challenge", "supersede"])
def test_cli_long_reason_is_persisted_in_full_without_truncation(tmp_path: Path, capsys, cmd: str):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    long_reason = "A" * 1200 + " FINAL_REASON"
    boundary_reason = "B" * 965 + " FINAL_REASON"

    for name, reason in (("long", long_reason), ("boundary", boundary_reason)):
        sub = tmp_path / name
        sub.mkdir()
        prior = _unprotected_claim("fact1", scope, claim_key="fact.temp", statement="Temporary instruction.")
        setup, db = _cli_setup(sub, prior)
        base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]

        code, out, err = _cli(
            capsys,
            *base,
            "--claim-id", "fact1",
            "--expected-fingerprint", claim_fingerprint(prior),
            "--statement", "Corrected temporary instruction.",
            "--ref", "issue:7",
            "--reason", reason,
            "--json",
            command=cmd,
        )
        assert (code, err) == (0, "")
        payload = json.loads(out)
        evidence = payload["record"]["evidence"]
        assert all(len(item["summary"]) <= 1024 for item in evidence)
        assert _reconstruct_reason(evidence) == reason
        assert any("FINAL_REASON" in item["summary"] for item in evidence)

        code, inspect_out, err = _cli(
            capsys, *base, "--include", "superseded", "--include", "conflicting", "--json",
        )
        assert (code, err) == (0, "")
        assert "FINAL_REASON" in inspect_out
        inspected = {item["claim_id"]: item for item in json.loads(inspect_out)["claims"]}
        assert _reconstruct_reason(inspected[payload["record"]["claim_id"]]["claim"]["evidence"]) == reason

        with closing(sqlite3.connect(db)) as conn:
            row = conn.execute(
                "SELECT evidence_json FROM knowledge_claims WHERE claim_id = ?",
                (payload["record"]["claim_id"],),
            ).fetchone()
        assert row is not None and "FINAL_REASON" in row[0]

    over_dir = tmp_path / "over-limit"
    over_dir.mkdir()
    prior = _unprotected_claim("fact1", scope, claim_key="fact.temp", statement="Temporary instruction.")
    setup, db = _cli_setup(over_dir, prior)
    before = db.read_bytes()
    code, out, err = _cli(
        capsys,
        "--caller", "maxharris1", "--repo", "acme/web", *setup,
        "--claim-id", "fact1",
        "--expected-fingerprint", claim_fingerprint(prior),
        "--statement", "Corrected temporary instruction.",
        "--ref", "issue:7",
        "--reason", "Z" * 4097,
        "--json",
        command=cmd,
    )
    assert (code, err) == (1, "")
    assert json.loads(out)["error"]["code"] == "invalid-edit"
    assert db.read_bytes() == before


def test_long_reason_with_long_prior_and_protected_backing_preserves_full_reason(tmp_path: Path):
    reg = _multi_repo_registry()
    alpha = project_id("proj-alpha")
    op = build_scoped_query(_config(), caller="maxharris1", repo="acme/web", registry=reg)

    long_prior = _unprotected_claim(
        "long-prior", ClaimScope.for_project(alpha), claim_key="fact.long", statement="S" * 2000,
    )
    store = _store(tmp_path, long_prior, name="medium.sqlite")
    medium_reason = "M" * 680 + " END_MEDIUM"
    edit = supersede_knowledge(
        op, store, claim_id=long_prior.claim_id, expected_fingerprint=claim_fingerprint(long_prior),
        statement="Shortened.", reason=medium_reason, ref="issue:8", now=T2,
    )
    (ev,) = edit.record.evidence
    assert len(ev.summary) <= 1024
    assert ev.summary.endswith(f" | Reason: {medium_reason}")

    protected = _claim("max-prot", ClaimScope.for_project(alpha), claim_key="credential.rotate", statement="Rotate " + "x" * 2000)
    backing = ClaimEvidence(kind="test_run", locator="tests/t.py::test_ok", summary="verified")
    store2 = _store(tmp_path, protected, name="max.sqlite")
    max_reason = "R" * 4080 + "   TAIL_REASON_4096"[:16]
    assert len(max_reason) == 4096
    edit2 = supersede_knowledge(
        op, store2, claim_id=protected.claim_id, expected_fingerprint=claim_fingerprint(protected),
        statement="Rotate weekly.", reason=max_reason, ref="pr:99", now=T2,
        base_revision="abcdef1234567", supporting_evidence=(backing,),
    )
    assert all(len(item.summary) <= 1024 for item in edit2.record.evidence)
    assert edit2.record.evidence[0].summary.endswith(
        " | Protected: approved-doc,approved-intent,protected-key:credential."
    )
    assert edit2.record.evidence[-1] == backing
    decision_payload = [{"kind": item.kind, "summary": item.summary} for item in edit2.record.evidence[:-1]]
    assert _reconstruct_reason(decision_payload) == max_reason


def test_cli_edits_preserve_expiry_of_time_limited_claims(tmp_path: Path, capsys):
    web = default_project_id("acme/web")
    scope = ClaimScope.for_project(web)
    expires_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
    reg = ProjectIdentityRegistry.empty().register_project(web).bind_repo(web, "acme/web", trusted_ref="main")
    query = ClaimResolutionQuery(requester_repo="acme/web")

    sup_dir = tmp_path / "supersede"
    sup_dir.mkdir()
    prior = _unprotected_claim(
        "fact1", scope, claim_key="fact.temp", statement="Temporary instruction.", expires_at=expires_at,
    )
    setup, db = _cli_setup(sup_dir, prior)
    base = ["--caller", "maxharris1", "--repo", "acme/web", *setup]
    assert KnowledgeStore(db).read(query, registry=reg, now=expires_at).active == ()

    code, out, err = _cli(
        capsys,
        *base,
        "--claim-id", "fact1",
        "--expected-fingerprint", claim_fingerprint(prior),
        "--statement", "Corrected temporary instruction.",
        "--ref", "issue:7",
        "--reason", "Correct typo",
        "--json",
        command="supersede",
    )
    assert (code, err) == (0, "")
    payload = json.loads(out)
    assert payload["record"]["expires_at"] == "2099-01-01T00:00:00+00:00"

    before_exp = KnowledgeStore(db).read(query, registry=reg, now=expires_at - timedelta(seconds=1))
    assert [claim.statement for claim in before_exp.active] == ["Corrected temporary instruction."]
    at_exp = KnowledgeStore(db).read(query, registry=reg, now=expires_at)
    assert at_exp.active == ()
    assert [item.claim.claim_id for item in at_exp.expired] == [payload["record"]["claim_id"]]

    code, inspect_out, err = _cli(capsys, *base, "--json")
    assert (code, err) == (0, "")
    (inspected,) = json.loads(inspect_out)["claims"]
    assert inspected["why_current"]["freshness"] == "valid-until-expiry"
    assert inspected["why_current"]["expires_at"] == "2099-01-01T00:00:00+00:00"

    chal_dir = tmp_path / "challenge"
    chal_dir.mkdir()
    prior_c = _unprotected_claim(
        "fact1", scope, claim_key="fact.temp", statement="Temporary instruction.", expires_at=expires_at,
    )
    setup_c, db_c = _cli_setup(chal_dir, prior_c)
    code, out, err = _cli(
        capsys,
        "--caller", "maxharris1", "--repo", "acme/web", *setup_c,
        "--claim-id", "fact1",
        "--expected-fingerprint", claim_fingerprint(prior_c),
        "--statement", "Disputed temporary instruction.",
        "--ref", "issue:7",
        "--reason", "Dispute temporary guidance",
        "--json",
        command="challenge",
    )
    assert (code, err) == (0, "")
    chal_payload = json.loads(out)
    assert chal_payload["record"]["expires_at"] == "2099-01-01T00:00:00+00:00"
    at_exp_c = KnowledgeStore(db_c).read(query, registry=reg, now=expires_at)
    assert at_exp_c.conflicting == ()
    assert {item.claim.claim_id for item in at_exp_c.expired} == {"fact1", chal_payload["record"]["claim_id"]}
