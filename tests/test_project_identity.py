from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lib.orch_yml import Project, load_orch_yml
from lib.project_identity import (
    AmbiguousOwnershipError,
    DuplicateBindingError,
    DuplicateProjectError,
    InvalidProjectIdError,
    InvalidRepoError,
    ProjectId,
    ProjectIdentityError,
    ProjectIdentityRegistry,
    ProjectRecord,
    RepoBinding,
    RepoKey,
    UnknownProjectError,
    UnknownRepoError,
    default_project_id,
    default_repo_key,
    normalize_repo,
    project_id,
)


def test_single_repo_orch_project_registration_is_compatible():
    orch_project = Project(
        repo="maxharris1/Cleffy",
        factory_ref="dev",
        linear_project_ids=frozenset({"lin-cleffy"}),
    )
    registry = ProjectIdentityRegistry.from_orch_projects([orch_project])

    expected_pid = default_project_id("maxharris1/Cleffy")
    assert expected_pid == ProjectId("repo:maxharris1:cleffy")
    assert registry.resolve_project_id("maxharris1/Cleffy") == expected_pid
    assert registry.resolve_project_id("MAXHARRIS1/CLEFFY") == expected_pid

    binding = registry.resolve_binding("maxharris1/Cleffy")
    assert binding.project_id == expected_pid
    assert binding.repo == "maxharris1/Cleffy"
    assert binding.normalized_repo == "maxharris1/cleffy"
    assert binding.trusted_ref == "dev"
    assert binding.binding_source == "single_repo"
    assert binding.linear_project_ids == frozenset({"lin-cleffy"})

    product_access = registry.authorize_access("maxharris1/Cleffy", expected_pid, scope="product")
    assert product_access.allowed is True
    assert product_access.reason == "authorized-product"

    eng_access = registry.authorize_access(
        "maxharris1/Cleffy",
        expected_pid,
        scope="engineering",
        target_repo="MAXHARRIS1/CLEFFY",
    )
    assert eng_access.allowed is True
    assert eng_access.reason == "authorized-repo-engineering"


def test_from_orch_config_loads_repo_orch_yml_without_auto_linking():
    config, findings = load_orch_yml(
        Path("orch.yml"),
        allow_placeholders=True,
        overlay=False,
    )
    assert config is not None
    assert not [item for item in findings if item.severity == "error"]

    registry = ProjectIdentityRegistry.from_orch_config(config)
    assert len(registry.projects) == len(config.projects)

    pids = [registry.resolve_project_id(proj.repo) for proj in config.projects]
    assert len(set(pids)) == len(config.projects)

    first, second = config.projects[0].repo, config.projects[1].repo
    assert registry.authorize_repo_sharing(first, second, scope="product").allowed is False


def test_renamed_repo_keeps_project_id_and_repo_local_identity():
    registry = ProjectIdentityRegistry.from_orch_projects(
        [Project(repo="acme/old-web", factory_ref="main")]
    )
    original_pid = registry.resolve_project_id("acme/old-web")
    original_boundary = registry.knowledge_boundary("acme/old-web")

    renamed = registry.rename_repo("acme/old-web", "acme/new-web")

    assert renamed.resolve_project_id("acme/new-web") == original_pid
    new_binding = renamed.resolve_binding("acme/new-web")
    assert new_binding.repo == "acme/new-web"
    assert new_binding.trusted_ref == "main"
    assert new_binding.previous_repos == frozenset({"acme/old-web"})

    new_boundary = renamed.knowledge_boundary("acme/new-web")
    assert new_boundary.project_id == original_pid
    assert new_boundary.product_scope == original_boundary.product_scope
    assert new_boundary.engineering_scope == original_boundary.engineering_scope

    with pytest.raises(UnknownRepoError):
        renamed.resolve_project_id("acme/old-web")
    denied_old = renamed.authorize_access("acme/old-web", original_pid, scope="product")
    assert denied_old.allowed is False
    assert denied_old.reason == "unknown-repo"

    reverted = renamed.rename_repo("acme/new-web", "acme/old-web")
    assert reverted.resolve_project_id("acme/old-web") == original_pid
    assert reverted.resolve_binding("acme/old-web").previous_repos == frozenset({"acme/new-web"})
    assert reverted.knowledge_boundary("acme/old-web").engineering_scope == original_boundary.engineering_scope


def test_reusing_renamed_repo_name_without_distinct_repo_id_fails_closed():
    renamed = ProjectIdentityRegistry.from_orch_projects(
        [Project(repo="acme/old-web", factory_ref="main")]
    ).rename_repo("acme/old-web", "acme/new-web")
    other_pid = project_id("other")

    with pytest.raises(AmbiguousOwnershipError):
        renamed.register_project(other_pid).bind_repo(other_pid, "acme/old-web")

    distinct = renamed.register_project(other_pid).bind_repo(other_pid, "acme/old-web", repo_id="gh:2002")
    assert distinct.resolve_project_id("acme/old-web") == other_pid
    assert distinct.knowledge_boundary("acme/old-web").engineering_scope != distinct.knowledge_boundary("acme/new-web").engineering_scope


def test_rename_by_immutable_repo_id_preserves_project_id_and_rejects_mismatch():
    pid = project_id("acme-core")
    registry = ProjectIdentityRegistry.empty().register_project(pid).bind_repo(
        pid, "acme/web", trusted_ref="main", repo_id="gh:1001"
    )
    original_key = registry.resolve_binding("acme/web").repo_key

    renamed = registry.rename_repo_by_id("gh:1001", "acme/frontend")
    assert renamed.resolve_project_id("acme/frontend") == pid
    assert renamed.resolve_binding_by_id("gh:1001").repo == "acme/frontend"
    assert renamed.resolve_binding("acme/frontend").repo_key == original_key

    with pytest.raises(AmbiguousOwnershipError):
        renamed.rename_repo("acme/frontend", "acme/ui", repo_id="gh:9999")

    with pytest.raises(UnknownRepoError):
        renamed.rename_repo_by_id("gh:unknown", "acme/ui")


def test_second_repo_shares_product_only_after_explicit_binding_and_keeps_engineering_local():
    separate = ProjectIdentityRegistry.from_orch_projects(
        [
            Project(repo="acme/web", factory_ref="main", linear_project_ids=frozenset({"lin-shared"})),
            Project(repo="acme/api", factory_ref="main", linear_project_ids=frozenset({"lin-shared"})),
        ]
    )
    web_pid = separate.resolve_project_id("acme/web")
    api_pid = separate.resolve_project_id("acme/api")
    assert web_pid != api_pid
    assert separate.authorize_access("acme/api", web_pid, scope="product").allowed is False
    assert separate.authorize_repo_sharing("acme/web", "acme/api", scope="product").allowed is False

    single = ProjectIdentityRegistry.from_orch_projects(
        [Project(repo="acme/web", factory_ref="main", linear_project_ids=frozenset({"lin-shared"}))]
    )
    pid = single.resolve_project_id("acme/web")
    before_bind = single.authorize_access("acme/api", pid, scope="product")
    assert before_bind.allowed is False
    assert before_bind.reason == "unknown-repo"
    assert single.authorize_repo_sharing("acme/web", "acme/api", scope="product").allowed is False

    bound = single.bind_repo(
        pid,
        "acme/api",
        trusted_ref="main",
        linear_project_ids=frozenset({"lin-shared"}),
    )
    assert bound.resolve_project_id("acme/api") == pid
    assert bound.resolve_binding("acme/api").binding_source == "explicit"

    assert bound.authorize_access("acme/api", pid, scope="product").allowed is True
    assert bound.authorize_access("acme/web", pid, scope="product").allowed is True
    assert bound.authorize_repo_sharing("acme/web", "acme/api", scope="product").allowed is True

    web_boundary = bound.knowledge_boundary("acme/web")
    api_boundary = bound.knowledge_boundary("acme/api")
    assert web_boundary.product_scope == api_boundary.product_scope
    assert web_boundary.engineering_scope != api_boundary.engineering_scope

    assert bound.authorize_access("acme/api", pid, scope="engineering", target_repo="acme/api").allowed is True
    assert bound.authorize_access("acme/web", pid, scope="engineering", target_repo="acme/web").allowed is True

    cross_eng = bound.authorize_access("acme/api", pid, scope="engineering", target_repo="acme/web")
    assert cross_eng.allowed is False
    assert cross_eng.reason == "repo-local-engineering-isolated"

    shared_eng = bound.authorize_repo_sharing("acme/web", "acme/api", scope="engineering")
    assert shared_eng.allowed is False
    assert shared_eng.reason == "repo-local-engineering-isolated"

    after_rename = bound.rename_repo("acme/web", "acme/frontend")
    assert after_rename.authorize_repo_sharing("acme/frontend", "acme/api", scope="product").allowed is True
    assert after_rename.authorize_repo_sharing("acme/frontend", "acme/api", scope="engineering").allowed is False


def test_matching_repo_names_across_owners_never_establish_access():
    registry = ProjectIdentityRegistry.from_orch_projects(
        [
            Project(repo="alice/service", factory_ref="main", linear_project_ids=frozenset({"lin-1"})),
            Project(repo="bob/service", factory_ref="main", linear_project_ids=frozenset({"lin-1"})),
        ]
    )
    alice_pid = registry.resolve_project_id("alice/service")
    bob_pid = registry.resolve_project_id("bob/service")
    assert alice_pid != bob_pid

    product = registry.authorize_access("bob/service", alice_pid, scope="product")
    assert product.allowed is False
    assert product.reason == "project-mismatch"

    engineering = registry.authorize_access(
        "bob/service", alice_pid, scope="engineering", target_repo="alice/service"
    )
    assert engineering.allowed is False
    assert engineering.reason == "project-mismatch"

    assert registry.authorize_repo_sharing("alice/service", "bob/service", scope="product").allowed is False
    assert registry.authorize_repo_sharing("alice/service", "bob/service", scope="engineering").allowed is False

    unregistered = registry.authorize_access("carol/service", alice_pid, scope="product")
    assert unregistered.allowed is False
    assert unregistered.reason == "unknown-repo"

    bare = registry.authorize_access("service", alice_pid, scope="product")
    assert bare.allowed is False
    assert bare.reason == "invalid-repo"


def test_duplicate_bindings_fail_closed():
    pid = project_id("acme")

    with pytest.raises(DuplicateBindingError):
        ProjectIdentityRegistry.from_orch_projects(
            [Project(repo="Acme/Web"), Project(repo="acme/web")]
        )

    with pytest.raises(DuplicateBindingError):
        ProjectRecord(
            project_id=pid,
            repos=(
                RepoBinding(project_id=pid, repo="Acme/Web"),
                RepoBinding(project_id=pid, repo="acme/web"),
            ),
        )

    with pytest.raises(DuplicateBindingError):
        ProjectRecord(
            project_id=pid,
            repos=(
                RepoBinding(project_id=pid, repo="acme/web", repo_id="gh:42"),
                RepoBinding(project_id=pid, repo="acme/api", repo_id="gh:42"),
            ),
        )

    with pytest.raises(DuplicateBindingError):
        ProjectRecord(
            project_id=pid,
            repos=(
                RepoBinding(project_id=pid, repo="acme/web", repo_key=RepoKey("shared-key")),
                RepoBinding(project_id=pid, repo="acme/api", repo_key=RepoKey("shared-key")),
            ),
        )

    with pytest.raises(DuplicateBindingError):
        ProjectRecord(
            project_id=pid,
            repos=(
                RepoBinding(project_id=pid, repo="acme/web", binding_source="single_repo"),
                RepoBinding(project_id=pid, repo="acme/api", binding_source="single_repo"),
            ),
        )

    registry = ProjectIdentityRegistry.empty().register_project(pid).bind_repo(pid, "acme/web")
    with pytest.raises(DuplicateBindingError):
        registry.bind_repo(pid, "ACME/WEB")
    with pytest.raises(DuplicateBindingError):
        registry.rename_repo("acme/web", "ACME/WEB")

    with pytest.raises(DuplicateProjectError):
        registry.register_project(pid)

    with pytest.raises(DuplicateProjectError):
        ProjectIdentityRegistry.from_records(
            [
                ProjectRecord(project_id=pid, repos=(RepoBinding(project_id=pid, repo="acme/web"),)),
                ProjectRecord(project_id=pid, repos=(RepoBinding(project_id=pid, repo="acme/api"),)),
            ]
        )


def test_ambiguous_ownership_fails_closed():
    pid_a = project_id("proj-a")
    pid_b = project_id("proj-b")

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_records(
            [
                ProjectRecord(project_id=pid_a, repos=(RepoBinding(project_id=pid_a, repo="Acme/Web"),)),
                ProjectRecord(project_id=pid_b, repos=(RepoBinding(project_id=pid_b, repo="acme/web"),)),
            ]
        )

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_bindings(
            [
                RepoBinding(project_id=pid_a, repo="acme/web"),
                RepoBinding(project_id=pid_b, repo="acme/web"),
            ]
        )

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_bindings(
            [
                RepoBinding(project_id=pid_a, repo="acme/web", repo_id="gh:77"),
                RepoBinding(project_id=pid_b, repo="acme/web-mirror", repo_id="gh:77"),
            ]
        )

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_bindings(
            [
                RepoBinding(project_id=pid_a, repo="acme/web", repo_key=RepoKey("k1")),
                RepoBinding(project_id=pid_b, repo="acme/api", repo_key=RepoKey("k1")),
            ]
        )

    with pytest.raises(AmbiguousOwnershipError):
        ProjectRecord(
            project_id=pid_a,
            repos=(RepoBinding(project_id=pid_b, repo="acme/web"),),
        )

    registry = (
        ProjectIdentityRegistry.empty()
        .register_project(pid_a)
        .bind_repo(pid_a, "acme/web")
        .register_project(pid_b)
        .bind_repo(pid_b, "acme/api")
    )
    with pytest.raises(AmbiguousOwnershipError):
        registry.bind_repo(pid_b, "acme/web")
    with pytest.raises(AmbiguousOwnershipError):
        registry.rename_repo("acme/api", "acme/web")

    shared_linear = ProjectIdentityRegistry.from_orch_projects(
        [
            Project(repo="acme/web", linear_project_ids=frozenset({"lin-dup"})),
            Project(repo="acme/api", linear_project_ids=frozenset({"lin-dup"})),
        ]
    )
    with pytest.raises(AmbiguousOwnershipError):
        shared_linear.resolve_by_linear_project_id("lin-dup")


def test_unknown_project_ids_and_invalid_inputs_fail_closed():
    pid = project_id("acme")
    registry = ProjectIdentityRegistry.empty().register_project(pid).bind_repo(pid, "acme/web")

    assert registry.get_project("does-not-exist") is None
    assert registry.get_project("INVALID ID") is None

    with pytest.raises(UnknownProjectError):
        registry.require_project("does-not-exist")
    with pytest.raises(UnknownProjectError):
        registry.bind_repo("does-not-exist", "acme/api")
    with pytest.raises(UnknownProjectError):
        registry.resolve_by_linear_project_id("lin-missing")
    with pytest.raises(UnknownRepoError):
        registry.resolve_binding("acme/missing")
    with pytest.raises(UnknownRepoError):
        registry.rename_repo("acme/missing", "acme/renamed")

    unknown_proj = registry.authorize_access("acme/web", "does-not-exist", scope="product")
    assert unknown_proj.allowed is False
    assert unknown_proj.reason == "unknown-project"

    bad_proj = registry.authorize_access("acme/web", "Bad/Project", scope="product")
    assert bad_proj.allowed is False
    assert bad_proj.reason == "invalid-project-id"

    missing_target = registry.authorize_access("acme/web", pid, scope="engineering")
    assert missing_target.allowed is False
    assert missing_target.reason == "missing-target-repo"

    bad_target = registry.authorize_access("acme/web", pid, scope="engineering", target_repo="web")
    assert bad_target.allowed is False
    assert bad_target.reason == "invalid-target-repo"

    unknown_target = registry.authorize_access("acme/web", pid, scope="engineering", target_repo="acme/other")
    assert unknown_target.allowed is False
    assert unknown_target.reason == "unknown-target-repo"

    untrusted_scope: Any = "global"
    bad_scope = registry.authorize_access("acme/web", pid, scope=untrusted_scope)
    assert bad_scope.allowed is False
    assert bad_scope.reason == "unknown-scope"


@pytest.mark.parametrize("bad_pid", ["", "   ", "Upper", "-leading", "a/b", "has space", "a\nb", "a" * 201, 123])
def test_invalid_project_ids_rejected(bad_pid):
    with pytest.raises(InvalidProjectIdError):
        project_id(bad_pid)


def test_long_valid_github_repo_slug_derives_valid_default_project_id():
    long_repo = f"{'a' * 39}/{'b' * 100}"
    pid = default_project_id(long_repo)
    assert pid == ProjectId(f"repo:{'a' * 39}:{'b' * 100}")


def test_long_slug_and_max_repo_id_keep_identity_through_rename():
    long_slug = f"{'a' * 39}/{'b' * 100}"
    short_slug = f"{'a' * 39}/short"
    shorter_slug = f"{'a' * 39}/shorter"

    registry = ProjectIdentityRegistry.from_orch_projects([Project(long_slug)])
    original_pid = registry.resolve_project_id(long_slug)
    original_boundary = registry.knowledge_boundary(long_slug)

    renamed = registry.rename_repo(long_slug, short_slug)
    assert renamed.resolve_project_id(short_slug) == original_pid
    assert renamed.knowledge_boundary(short_slug).repo_key == original_boundary.repo_key
    assert renamed.knowledge_boundary(short_slug).product_scope == original_boundary.product_scope
    assert renamed.knowledge_boundary(short_slug).engineering_scope == original_boundary.engineering_scope

    renamed_again = renamed.rename_repo(short_slug, shorter_slug)
    assert renamed_again.resolve_project_id(shorter_slug) == original_pid
    assert renamed_again.knowledge_boundary(shorter_slug).engineering_scope == original_boundary.engineering_scope

    max_repo_id = "x" * 128
    pid = project_id("long-id-proj")
    id_registry = ProjectIdentityRegistry.empty().register_project(pid).bind_repo(
        pid, "acme/web", repo_id=max_repo_id
    )
    original_key = id_registry.resolve_binding("acme/web").repo_key
    assert original_key == default_repo_key("acme/web", repo_id=max_repo_id)

    id_renamed = id_registry.rename_repo("acme/web", "acme/frontend")
    assert id_renamed.resolve_project_id("acme/frontend") == pid
    assert id_renamed.resolve_binding("acme/frontend").repo_key == original_key

    id_renamed_again = id_renamed.rename_repo_by_id(max_repo_id, "acme/ui")
    assert id_renamed_again.resolve_project_id("acme/ui") == pid
    assert id_renamed_again.resolve_binding("acme/ui").repo_key == original_key


@pytest.mark.parametrize(
    "bad_repo_key",
    [
        "repo:",
        "repo:acme",
        "repo:acme:",
        "repo::web",
        "repo:Acme:Web",
        "repo:acme:web:extra",
        "repo:.:web",
        "repo:acme:..",
        "id:",
        f"id:{'x' * 129}",
        "has space",
        "x" * 129,
    ],
)
def test_invalid_repo_keys_rejected(bad_repo_key):
    with pytest.raises(ProjectIdentityError):
        RepoBinding(project_id=project_id("acme"), repo="acme/web", repo_key=RepoKey(bad_repo_key))


def test_engineering_scope_keys_unambiguously_identify_single_repository():
    registry = (
        ProjectIdentityRegistry.empty()
        .register_project("alpha")
        .register_project("alpha:id")
        .bind_repo("alpha", "one/web", repo_id="repo:two:web")
        .bind_repo("alpha:id", "two/web")
    )
    one_boundary = registry.knowledge_boundary("one/web")
    two_boundary = registry.knowledge_boundary("two/web")
    assert one_boundary.engineering_scope != two_boundary.engineering_scope
    assert one_boundary.product_scope != two_boundary.product_scope

    encoded_collision = (
        ProjectIdentityRegistry.empty()
        .register_project("alpha")
        .register_project("alpha:id:b")
        .bind_repo("alpha", "acme/a", repo_id="b:c")
        .bind_repo("alpha", "acme/b", repo_id="foo%3Abar")
        .bind_repo("alpha", "acme/c", repo_id="foo:bar")
        .bind_repo("alpha:id:b", "acme/d", repo_id="c")
    )
    scopes = [
        encoded_collision.knowledge_boundary(repo).engineering_scope
        for repo in ("acme/a", "acme/b", "acme/c", "acme/d")
    ]
    assert len(set(scopes)) == 4


def test_reusing_any_former_repo_name_without_distinct_repo_id_fails_closed():
    chained = (
        ProjectIdentityRegistry.from_orch_projects([Project("acme/a")])
        .rename_repo("acme/a", "acme/b")
        .rename_repo("acme/b", "acme/c")
        .register_project("other")
    )
    orig_pid = chained.resolve_project_id("acme/c")

    with pytest.raises(AmbiguousOwnershipError):
        chained.bind_repo("other", "acme/a")
    with pytest.raises(AmbiguousOwnershipError):
        chained.bind_repo("other", "acme/b")
    with pytest.raises(AmbiguousOwnershipError):
        chained.bind_repo("other", "ACME/B")

    with pytest.raises(DuplicateBindingError):
        chained.bind_repo(orig_pid, "acme/b")

    rebound_same = chained.bind_repo(orig_pid, "acme/b", repo_id="gh:4004")
    assert rebound_same.resolve_project_id("acme/b") == orig_pid
    assert rebound_same.authorize_repo_sharing("acme/c", "acme/b", scope="engineering").allowed is False

    rebound_other = chained.bind_repo("other", "acme/b", repo_id="gh:2002")
    assert rebound_other.authorize_access("acme/b", "other", scope="product").allowed is True
    assert rebound_other.knowledge_boundary("acme/b").engineering_scope != rebound_other.knowledge_boundary("acme/c").engineering_scope

    with_other_repo = chained.bind_repo("other", "other/x")
    with pytest.raises(AmbiguousOwnershipError):
        with_other_repo.rename_repo("other/x", "acme/a")
    with pytest.raises(AmbiguousOwnershipError):
        with_other_repo.rename_repo("other/x", "acme/b")

    renamed_with_id = with_other_repo.rename_repo("other/x", "acme/b", repo_id="gh:3003")
    assert renamed_with_id.resolve_project_id("acme/b") == project_id("other")

    id_originally = (
        ProjectIdentityRegistry.empty()
        .register_project("p1")
        .bind_repo("p1", "acme/a", repo_id="gh:1001")
        .rename_repo("acme/a", "acme/b")
        .register_project("other")
    )
    with pytest.raises(AmbiguousOwnershipError):
        id_originally.bind_repo("other", "acme/a")
    distinct_after_id = id_originally.bind_repo("other", "acme/a", repo_id="gh:2002")
    assert distinct_after_id.resolve_project_id("acme/a") == project_id("other")

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_records(
            [
                ProjectRecord(
                    project_id=project_id("other"),
                    repos=(RepoBinding(project_id=project_id("other"), repo="acme/b", repo_key=RepoKey("custom-key")),),
                ),
                ProjectRecord(
                    project_id=project_id("p1"),
                    repos=(
                        RepoBinding(
                            project_id=project_id("p1"),
                            repo="acme/c",
                            previous_repos=frozenset({"acme/a", "acme/b"}),
                        ),
                    ),
                ),
            ]
        )

    with pytest.raises(AmbiguousOwnershipError):
        ProjectIdentityRegistry.from_records(
            [
                ProjectRecord(
                    project_id=project_id("p1"),
                    repos=(
                        RepoBinding(
                            project_id=project_id("p1"),
                            repo="acme/c",
                            previous_repos=frozenset({"acme/b"}),
                        ),
                    ),
                ),
                ProjectRecord(
                    project_id=project_id("other"),
                    repos=(
                        RepoBinding(
                            project_id=project_id("other"),
                            repo="other/d",
                            previous_repos=frozenset({"acme/b"}),
                        ),
                    ),
                ),
            ]
        )

    moved_distinct = rebound_other.rename_repo("acme/b", "other/moved")
    assert moved_distinct.resolve_project_id("other/moved") == project_id("other")
    assert moved_distinct.resolve_project_id("acme/c") == orig_pid


def test_string_passed_as_linear_project_ids_or_previous_repos_fails_closed():
    pid = project_id("acme")
    raw_linear: Any = "lin-1"
    raw_previous: Any = "acme/old"
    with pytest.raises(ValueError):
        RepoBinding(project_id=pid, repo="acme/web", linear_project_ids=raw_linear)
    with pytest.raises(InvalidRepoError):
        RepoBinding(project_id=pid, repo="acme/web", previous_repos=raw_previous)
    registry = ProjectIdentityRegistry.empty().register_project(pid)
    with pytest.raises(ValueError):
        registry.bind_repo(pid, "acme/web", linear_project_ids=raw_linear)


@pytest.mark.parametrize(
    "bad_repo",
    ["", "   ", "bare", "owner/", "/name", "a/b/c", "owner/.", "owner/..", "./repo", "../repo", " a/b", "a/b\n", 123],
)
def test_invalid_repo_slugs_rejected(bad_repo):
    with pytest.raises(InvalidRepoError):
        normalize_repo(bad_repo)
