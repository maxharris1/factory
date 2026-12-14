from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lib.orch_yml import Intake, OrchConfig, Project, load_orch_yml
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, UnknownRepoError, project_id
from lib.project_manifest import (
    ManifestFinding,
    ProjectManifest,
    TrustedSettings,
    import_registration,
    validate_manifest,
)

GITHUB_PROJECT = Project(repo="acme/shop-web", factory_ref="main", intake=Intake(label="factory:ready"))
LINEAR_PROJECT = Project(
    repo="acme/shop-api",
    factory_ref="dev",
    linear_project_ids=frozenset({"lin-shop"}),
    intake=Intake(linear_state="Ready", base_branches={"lin-shop": "release"}),
)
CONFIG = OrchConfig(
    poll_seconds=60,
    projects=(GITHUB_PROJECT, LINEAR_PROJECT),
    trusted_logins={"alice": frozenset({"claude-bot"}), "Bob": frozenset()},
)
TRUSTED = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout", "login"))


def _manifest(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "project": {"id": "acme-shop", "name": "Acme Shop"},
        "trusted_ref": "main",
        "repos": [{"repo": "acme/shop-web", "base": "main", "repo_id": "R_1"}],
        "product_source": {"kind": "doc", "location": "docs/product.md"},
        "tracker": {"kind": "github"},
        "intake": {"label": "factory:ready"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "full-stack", "verify": "verify-shop", "journeys": ["checkout"]},
        "capabilities": ["browser diagnostics", "app services"],
    }
    data.update(overrides)
    return data


def _codes(findings: tuple[ManifestFinding, ...]) -> list[tuple[str, str]]:
    return [(item.field, item.code) for item in findings]


def test_manifest_describes_every_project_input():
    result = validate_manifest(_manifest(), TRUSTED)

    assert result.findings == ()
    manifest = result.manifest
    assert isinstance(manifest, ProjectManifest)
    assert manifest.version == 1
    assert manifest.project_id == project_id("acme-shop")
    assert manifest.name == "Acme Shop"
    assert manifest.trusted_ref == "main"
    assert [(r.repo, r.base, r.repo_id) for r in manifest.repos] == [("acme/shop-web", "main", "R_1")]
    assert (manifest.product_source.kind, manifest.product_source.location) == ("doc", "docs/product.md")
    assert manifest.tracker.kind == "github"
    assert manifest.intake.label == "factory:ready"
    assert manifest.review_owners == ("alice",)
    assert manifest.verification.profile == "full-stack"
    assert manifest.verification.verify == "verify-shop"
    assert manifest.verification.journeys == ("checkout",)
    assert manifest.capabilities == ("browser diagnostics", "app services")


def test_new_project_with_unregistered_repos_is_valid():
    data = _manifest(
        project={"id": "fresh"},
        trusted_ref="trunk",
        repos=[{"repo": "acme/new-thing", "base": "trunk"}],
        intake=None,
    )
    data.pop("intake")

    result = validate_manifest(data, TRUSTED)

    assert result.findings == ()
    assert result.manifest is not None
    assert result.manifest.repos[0].base == "trunk"


def test_repo_base_defaults_to_trusted_ref():
    result = validate_manifest(_manifest(repos=[{"repo": "acme/shop-web"}]), TRUSTED)

    assert result.findings == ()
    assert result.manifest is not None
    assert result.manifest.repos[0].base == "main"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("api_token", "not-a-pattern-but-a-secret-key", "host-secret"),
        ("product_source", {"kind": "doc", "location": "ghp_" + "a" * 36}, "host-secret"),
        ("review", {"owners": ["alice"], "password": "hunter2"}, "host-secret"),
        ("tracker", {"kind": "github", "note": "sk-" + "b" * 30}, "host-secret"),
    ],
)
def test_host_only_secret_values_are_rejected(field: str, value: object, code: str):
    result = validate_manifest(_manifest(**{field: value}), TRUSTED)

    assert result.manifest is None
    assert code in {item.code for item in result.findings}
    for item in result.findings:
        assert "hunter2" not in item.message
        assert "ghp_" not in item.message
        assert "sk-" not in item.message


def test_secret_finding_names_the_exact_field():
    data = _manifest(product_source={"kind": "doc", "location": "ghp_" + "a" * 36})

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("product_source.location", "host-secret")]


def test_secret_named_key_is_not_also_reported_as_unknown():
    findings = validate_manifest(_manifest(api_token="x"), TRUSTED).findings

    assert _codes(findings) == [("api_token", "host-secret")]


def test_base_mismatch_is_field_specific():
    data = _manifest(repos=[{"repo": "acme/shop-web", "base": "feature-x"}])

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("repos[0].base", "base-mismatch")]
    assert "main" in findings[0].message


def test_linear_base_branch_override_is_an_allowed_base():
    data = _manifest(
        trusted_ref="dev",
        repos=[{"repo": "acme/shop-api", "base": "release"}],
        tracker={"kind": "linear", "linear_project_ids": ["lin-shop"]},
        intake={"linear_state": "Ready"},
        product_source={"kind": "linear", "location": "lin-shop"},
    )

    assert validate_manifest(data, TRUSTED).findings == ()


def _linear(base: str, ids: list[str]) -> dict[str, Any]:
    return _manifest(
        trusted_ref="dev",
        repos=[{"repo": "acme/shop-api", "base": base}],
        tracker={"kind": "linear", "linear_project_ids": ids},
        intake={"linear_state": "Ready"},
        product_source={"kind": "linear", "location": ids[0]},
    )


def test_linear_base_must_be_the_selected_projects_base_not_factory_ref():
    findings = validate_manifest(_linear("dev", ["lin-shop"]), TRUSTED).findings

    assert _codes(findings) == [("repos[0].base", "base-mismatch")]
    assert "release" in findings[0].message


def test_linear_base_must_belong_to_a_selected_linear_project():
    project = Project(
        repo="acme/shop-api",
        factory_ref="dev",
        linear_project_ids=frozenset({"api", "web"}),
        intake=Intake(linear_state="Ready", base_branches={"api": "api-release", "web": "web-release"}),
    )
    config = OrchConfig(poll_seconds=60, projects=(project,), trusted_logins={"alice": frozenset()})
    trusted = TrustedSettings.from_orch_config(config, journeys=("checkout",))

    assert validate_manifest(_linear("api-release", ["api"]), trusted).findings == ()
    findings = validate_manifest(_linear("web-release", ["api"]), trusted).findings
    assert _codes(findings) == [("repos[0].base", "base-mismatch")]
    assert _codes(validate_manifest(_linear("dev", ["api"]), trusted).findings) == [
        ("repos[0].base", "base-mismatch")
    ]


def test_linear_project_without_override_bases_on_factory_ref():
    project = Project(
        repo="acme/shop-api",
        factory_ref="dev",
        linear_project_ids=frozenset({"api", "web"}),
        intake=Intake(linear_state="Ready", base_branches={"web": "web-release"}),
    )
    config = OrchConfig(poll_seconds=60, projects=(project,), trusted_logins={"alice": frozenset()})
    trusted = TrustedSettings.from_orch_config(config, journeys=("checkout",))

    assert validate_manifest(_linear("dev", ["api"]), trusted).findings == ()
    assert _codes(validate_manifest(_linear("web-release", ["api"]), trusted).findings) == [
        ("repos[0].base", "base-mismatch")
    ]


def test_trusted_ref_must_match_registration():
    data = _manifest(trusted_ref="develop", repos=[{"repo": "acme/shop-web", "base": "main"}])

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("trusted_ref", "trusted-ref-mismatch")]


def test_absent_journey_is_field_specific():
    data = _manifest(verification={"profile": "full-stack", "journeys": ["checkout", "refund"]})

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("verification.journeys[1]", "absent-journey")]
    assert "refund" in findings[0].message


def test_duplicate_repo_in_manifest_is_field_specific():
    data = _manifest(
        repos=[{"repo": "acme/shop-web", "base": "main"}, {"repo": "ACME/Shop-Web", "base": "main"}]
    )

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("repos[1].repo", "duplicate-repo")]


def test_duplicate_repo_id_in_manifest_is_field_specific():
    data = _manifest(
        repos=[{"repo": "acme/shop-web", "repo_id": "R_1"}, {"repo": "acme/shop-old", "repo_id": "R_1"}]
    )

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("repos[1].repo_id", "duplicate-repo")]


def test_repo_id_bound_to_another_project_is_a_duplicate():
    registry = ProjectIdentityRegistry.from_bindings(
        [RepoBinding(project_id=project_id("other"), repo="acme/elsewhere", repo_id="R_1")]
    )
    trusted = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)

    findings = validate_manifest(_manifest(), trusted).findings

    assert _codes(findings) == [("repos[0].repo_id", "duplicate-repo")]
    assert "other" in findings[0].message


def test_repo_bound_under_a_different_repo_id_is_a_duplicate():
    registry = ProjectIdentityRegistry.from_bindings(
        [RepoBinding(project_id=project_id("acme-shop"), repo="acme/shop-web", repo_id="R_9")]
    )
    trusted = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)

    findings = validate_manifest(_manifest(), trusted).findings

    assert _codes(findings) == [("repos[0].repo_id", "duplicate-repo")]


def test_same_project_may_restate_its_repo_id_or_rename_the_repo():
    registry = ProjectIdentityRegistry.from_bindings(
        [RepoBinding(project_id=project_id("acme-shop"), repo="acme/shop-old", repo_id="R_1")]
    )
    trusted = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)

    assert validate_manifest(_manifest(), trusted).findings == ()


def _shop_web_bound_to_r1() -> TrustedSettings:
    registry = ProjectIdentityRegistry.from_bindings(
        [RepoBinding(project_id=project_id("acme-shop"), repo="acme/shop-web", repo_id="R_1")]
    )
    return TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)


@pytest.mark.parametrize(
    ("repos", "field"),
    [
        ([{"repo": "acme/shop-web"}, {"repo": "acme/shop-new", "repo_id": "R_1"}], "repos[1].repo_id"),
        ([{"repo": "acme/shop-new", "repo_id": "R_1"}, {"repo": "acme/shop-web"}], "repos[1].repo"),
    ],
)
def test_repo_id_resolved_from_a_slug_counts_as_a_duplicate(repos, field):
    findings = validate_manifest(_manifest(repos=repos), _shop_web_bound_to_r1()).findings

    assert _codes(findings) == [(field, "duplicate-repo")]
    assert "R_1" in findings[0].message


def test_standalone_rename_of_a_bound_repo_id_is_valid():
    data = _manifest(repos=[{"repo": "acme/shop-new", "repo_id": "R_1"}])

    assert validate_manifest(data, _shop_web_bound_to_r1()).findings == ()


def test_valid_manifest_bindings_build_a_registry():
    data = _manifest(
        repos=[{"repo": "acme/shop-web", "repo_id": "R_1"}, {"repo": "acme/shop-old", "repo_id": "R_2"}]
    )
    manifest = validate_manifest(data, TRUSTED).manifest
    assert manifest is not None

    ProjectIdentityRegistry.from_bindings(
        RepoBinding(project_id=manifest.project_id, repo=r.repo, repo_id=r.repo_id) for r in manifest.repos
    )


def test_repo_explicitly_owned_by_another_project_is_a_duplicate():
    registry = ProjectIdentityRegistry.from_bindings(
        [RepoBinding(project_id=project_id("other"), repo="acme/shop-web", binding_source="explicit")]
    )
    trusted = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)

    findings = validate_manifest(_manifest(), trusted).findings

    assert _codes(findings) == [("repos[0].repo", "duplicate-repo")]


def test_single_repo_registration_can_be_adopted_under_a_new_id():
    registry = ProjectIdentityRegistry.from_orch_config(CONFIG)
    trusted = TrustedSettings.from_orch_config(CONFIG, journeys=("checkout",), registry=registry)

    assert validate_manifest(_manifest(), trusted).findings == ()


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"intake": {"linear_state": "Ready"}}, [("intake.linear_state", "incompatible-intake")]),
        ({"intake": {"label": "factory:go"}}, [("intake.label", "incompatible-intake")]),
        (
            {"tracker": {"kind": "github", "linear_project_ids": ["lin-shop"]}},
            [("tracker.linear_project_ids", "incompatible-intake")],
        ),
        (
            {"tracker": {"kind": "linear", "linear_project_ids": ["lin-shop"]}, "intake": {"linear_state": "Ready"}},
            [("tracker.kind", "incompatible-intake")],
        ),
    ],
)
def test_incompatible_intake_is_field_specific(overrides: dict[str, Any], expected: list[tuple[str, str]]):
    findings = validate_manifest(_manifest(**overrides), TRUSTED).findings

    assert _codes(findings) == expected


def test_linear_ids_outside_the_registration_are_incompatible():
    data = _manifest(
        trusted_ref="dev",
        repos=[{"repo": "acme/shop-api", "base": "release"}],
        tracker={"kind": "linear", "linear_project_ids": ["lin-shop", "lin-other"]},
        intake={"linear_state": "Ready"},
    )

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("tracker.linear_project_ids[1]", "incompatible-intake")]


def test_intake_for_a_registration_without_intake_is_incompatible():
    config = OrchConfig(poll_seconds=60, projects=(Project(repo="acme/shop-web", factory_ref="main"),),
                        trusted_logins={"alice": frozenset()})
    trusted = TrustedSettings.from_orch_config(config, journeys=("checkout",))

    findings = validate_manifest(_manifest(), trusted).findings

    assert _codes(findings) == [("intake", "incompatible-intake")]


def test_linear_tracker_needs_project_ids():
    data = _manifest(project={"id": "fresh"}, repos=[{"repo": "acme/new-thing"}],
                     tracker={"kind": "linear"}, intake={"linear_state": "Ready"})

    findings = validate_manifest(data, TRUSTED).findings

    assert _codes(findings) == [("tracker.linear_project_ids", "required")]


def test_review_owner_outside_trusted_logins_is_rejected():
    findings = validate_manifest(_manifest(review={"owners": ["alice", "mallory"]}), TRUSTED).findings

    assert _codes(findings) == [("review.owners[1]", "untrusted-owner")]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"version": 2}, [("version", "unsupported-version")]),
        ({"version": True}, [("version", "unsupported-version")]),
        ({"project": {"id": "Not Valid"}}, [("project.id", "invalid")]),
        ({"repos": []}, [("repos", "required")]),
        ({"repos": [{"repo": "no-slash"}]}, [("repos[0].repo", "invalid")]),
        ({"repos": [{"repo": "acme/shop-web", "base": "bad..ref"}]}, [("repos[0].base", "invalid")]),
        ({"repos": [{"repo": "acme/shop-web", "repo_id": "R 1"}]}, [("repos[0].repo_id", "invalid")]),
        ({"product_source": {"kind": "wiki", "location": "x"}}, [("product_source.kind", "invalid")]),
        ({"product_source": {"kind": "github", "location": "nope"}}, [("product_source.location", "invalid")]),
        ({"verification": {"profile": "mobile"}}, [("verification.profile", "invalid")]),
        ({"capabilities": ["teleport"]}, [("capabilities[0]", "invalid")]),
        ({"capabilities": ["artifacts", "artifacts"]}, [("capabilities[1]", "duplicate")]),
        ({"review": {"owners": []}}, [("review.owners", "required")]),
        ({"extra": 1}, [("extra", "unknown-field")]),
    ],
)
def test_schema_findings_name_the_field(overrides: dict[str, Any], expected: list[tuple[str, str]]):
    findings = validate_manifest(_manifest(**overrides), TRUSTED).findings

    assert _codes(findings) == expected


def test_missing_required_sections_are_each_reported():
    findings = validate_manifest({"version": 1}, TRUSTED).findings

    assert _codes(findings) == [
        ("project", "required"),
        ("trusted_ref", "required"),
        ("repos", "required"),
        ("product_source", "required"),
        ("tracker", "required"),
        ("review", "required"),
        ("verification", "required"),
    ]


def test_non_mapping_manifest_is_rejected():
    assert _codes(validate_manifest(["nope"], TRUSTED).findings) == [("", "type")]


@pytest.mark.parametrize("project", [GITHUB_PROJECT, LINEAR_PROJECT])
def test_existing_registration_imports_read_only_and_validates(project: Project):
    before = repr(CONFIG)

    data = import_registration(CONFIG, project.repo)
    result = validate_manifest(data, TrustedSettings.from_orch_config(CONFIG))

    assert repr(CONFIG) == before
    assert result.findings == ()
    assert result.manifest is not None
    assert result.manifest.repos[0].repo == project.repo
    assert result.manifest.trusted_ref == project.factory_ref
    assert result.manifest.repos[0].base == project.base_for(min(project.linear_project_ids, default=None))
    assert result.manifest.review_owners == ("Bob", "alice")


def test_import_of_linear_registration_carries_tracker_and_intake():
    data = import_registration(CONFIG, "ACME/shop-api")

    assert data["project"] == {"id": "repo:acme:shop-api"}
    assert data["tracker"] == {"kind": "linear", "linear_project_ids": ["lin-shop"]}
    assert data["intake"] == {"linear_state": "Ready"}
    assert data["product_source"] == {"kind": "linear", "location": "lin-shop"}
    assert data["trusted_ref"] == "dev"
    assert data["repos"] == [{"repo": "acme/shop-api", "base": "release"}]


def test_import_of_unregistered_repo_fails():
    with pytest.raises(UnknownRepoError):
        import_registration(CONFIG, "acme/unknown")


def test_every_registration_in_the_repo_orch_yml_imports_cleanly():
    config, problems = load_orch_yml(Path(__file__).resolve().parents[1] / "orch.yml", allow_placeholders=True, overlay=False)
    assert config is not None, problems
    trusted = TrustedSettings.from_orch_config(config)

    for project in config.projects:
        result = validate_manifest(import_registration(config, project.repo), trusted)
        assert result.findings == (), project.repo
