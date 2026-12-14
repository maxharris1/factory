from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType

import pytest

from lib.commands.knowledge import (
    CallerAuth,
    KnowledgeCommandError,
    authorize_caller,
    build_scoped_query,
)
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    KnowledgeClaim,
    claim_id,
    resolve_claims,
)
from lib.orch_yml import GitHubApp, GitHubApps, OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry, default_project_id, project_id

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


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


def _claim(cid: str, scope: ClaimScope) -> KnowledgeClaim:
    return KnowledgeClaim(
        claim_id=claim_id(cid),
        scope=scope,
        claim_key=f"fact.{cid}",
        statement=f"Restricted fact {cid}.",
        source=ClaimSource(kind="approved_doc", actor="maxharris1", ref=f"ref:{cid}", recorded_at=T0),
        authority=ClaimAuthority.APPROVED_INTENT,
        revision=ClaimRevision(version=1, git_sha="abcdef1234567", ref="main"),
        evidence=(ClaimEvidence(kind="document_section", locator="factory.md#risk", summary="rule"),),
    )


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
