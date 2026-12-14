from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib import project_provision_plan as provision
from lib.orch_yml import Intake, Project, QaStorage
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, project_id
from lib.project_manifest import ProjectManifest, TrustedSettings, validate_manifest
from lib.project_profiles import PROFILES, render_profile
from lib.project_scaffold import CHECK, INSTRUCTIONS, SETUP

NEW = "acme/new-app"
SHOP = "acme/shop"
ADDITIVE = {"create-repository", "push-initial-commit", "open-pull-request", "ensure-label", "register-project"}
READ_ONLY_GIT = {"remote", "check-ref-format", "rev-parse", "ls-tree", "cat-file"}


def _trusted(*registrations: Project) -> TrustedSettings:
    return TrustedSettings(
        registrations=registrations,
        reviewers=frozenset({"alice"}),
        registry=ProjectIdentityRegistry.from_bindings(
            [RepoBinding(project_id("shop"), p.repo, trusted_ref="main") for p in registrations]
        ),
    )


def _manifest(repo: str, trusted: TrustedSettings, **changes: Any) -> ProjectManifest:
    data: dict[str, Any] = {
        "version": 1,
        "project": {"id": "shop" if repo == SHOP else "new-app"},
        "trusted_ref": "main",
        "repos": [{"repo": repo}],
        "product_source": {"kind": "doc", "location": "docs/product.md"},
        "tracker": {"kind": "github"},
        "intake": {"label": "factory:ready"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "none"},
    }
    data.update(changes)
    data = {key: value for key, value in data.items() if value is not None}
    result = validate_manifest(data, trusted)
    assert result.manifest is not None, result.findings
    return result.manifest


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git", "-C", root, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args,
        ], text=True,
    ).strip()


def _shop(root: Path, files: dict[str, str | bytes]) -> None:
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", f"https://github.com/{SHOP}.git")
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            (root / path).write_bytes(text)
        else:
            (root / path).write_text(text)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")


def _subcommand(argv: list[str]) -> str:
    args = argv[argv.index("-C") + 2:]
    while args[0] == "-c":
        args = args[2:]
    return args[0]


def _snapshot(root: Path) -> dict[Path, bytes | None]:
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.fixture
def git_calls(monkeypatch):
    calls: list[list[str]] = []
    real = subprocess.run

    def spy(argv, *args, **kwargs):
        calls.append([str(item) for item in argv])
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    return calls


@pytest.fixture
def adopted(tmp_path):
    trusted = _trusted(Project(repo=SHOP, factory_ref="main", intake=Intake(label="factory:ready")))
    manifest = _manifest(SHOP, trusted)
    rendered = {item.path: item.text for item in render_profile(manifest, "python")}
    root = tmp_path / "shop"
    _shop(root, {
        INSTRUCTIONS: "# Our own agent rules\n",
        SETUP: rendered[SETUP],
        "app/cli.py": "print('existing app')\n",
        "README.md": "# Shop\n",
    })
    return root, manifest, trusted


def test_creation_dry_run_lists_every_effect_without_running_anything(git_calls):
    trusted = _trusted()
    manifest = _manifest(NEW, trusted)
    request = provision.ProvisionRequest(provision.CREATE, "python", "private", frozenset({"acme"}))

    plan = provision.preview(manifest, trusted, request)

    assert git_calls == []
    assert plan.ready
    assert (plan.owner, plan.visibility, plan.branch, plan.revision) == ("acme", "private", "main", None)
    assert plan.labels == ("factory:ready",)
    assert plan.checks == (SETUP, CHECK, *PROFILES["python"].verification)
    assert plan.access == (
        "An admin of acme creates acme/new-app.",
        "The factory's GitHub account can push branches and open pull requests in acme/new-app.",
        "alice can review and approve pull requests in acme/new-app.",
    )
    assert [(c.field, c.before, c.after) for c in plan.registration] == [
        ("repo", None, NEW), ("factory_ref", None, "main"), ("intake", None, "label factory:ready"),
    ]
    assert {f.action for f in plan.files} == {"add"}
    assert plan.host_tasks[0].startswith(f"Apply the registration diff for {NEW} to orch.yml")
    assert [op.kind for op in plan.operations] == [
        "create-repository", "push-initial-commit", "ensure-label", "register-project",
    ]
    assert all(op.rollback for op in plan.operations)

    text = provision.render(plan)
    for heading in (
        "Labels", "Checks", "Access prerequisites", "Registration diff", "Files",
        "Host-only tasks", "Operations", "Rollback boundaries",
    ):
        assert f"\n## {heading}\n" in text
    assert "- Owner: acme\n- Visibility: private\n- Branch: main\n" in text
    assert "- intake: (none) -> label factory:ready\n" in text


def test_adoption_preserves_existing_contents_and_only_reads_the_checkout(adopted, git_calls):
    root, manifest, trusted = adopted
    before = _snapshot(root)
    refs = _git(root, "for-each-ref")
    git_calls.clear()

    plan = provision.preview(
        manifest, trusted, provision.ProvisionRequest(provision.ADOPT, "python", "private"), checkout=root,
    )

    assert git_calls and {_subcommand(call) for call in git_calls} <= READ_ONLY_GIT
    assert _snapshot(root) == before and _git(root, "for-each-ref") == refs
    actions = {f.path: f.action for f in plan.files}
    assert actions[INSTRUCTIONS] == "preserve"
    assert actions["app/cli.py"] == "preserve"
    assert actions[SETUP] == "keep"
    assert actions[CHECK] == "add"
    assert "README.md" not in actions
    assert plan.revision == _git(root, "rev-parse", "HEAD")
    assert plan.registration == ()
    assert "register-project" not in {op.kind for op in plan.operations}
    assert {op.kind for op in plan.operations} <= ADDITIVE
    pull = next(op for op in plan.operations if op.kind == "open-pull-request")
    assert pull.target == f"{sum(a == 'add' for a in actions.values())} new files against main"
    assert "every existing file stay untouched" in pull.rollback


def test_a_changed_approved_input_invalidates_the_preview(adopted):
    root, manifest, trusted = adopted
    request = provision.ProvisionRequest(provision.ADOPT, "python", "private")
    plan = provision.preview(manifest, trusted, request, checkout=root)
    provision.require_current(plan, manifest, trusted, request, checkout=root)

    changed_registration = _trusted(Project(repo=SHOP, factory_ref="main", intake=Intake(label="factory:go")))
    for args in (
        (replace(manifest, review_owners=("alice", "bob")), trusted, request),
        (manifest, changed_registration, request),
        (manifest, trusted, replace(request, visibility="public")),
        (manifest, trusted, replace(request, profile="custom")),
    ):
        with pytest.raises(provision.StalePreviewError):
            provision.require_current(plan, *args, checkout=root)

    (root / "README.md").write_text("# Shop v2\n")
    _git(root, "commit", "-qam", "edit readme")
    with pytest.raises(provision.StalePreviewError):
        provision.require_current(plan, manifest, trusted, request, checkout=root)


def test_missing_authority_blocks_instead_of_being_inferred():
    trusted = _trusted()
    manifest = _manifest(NEW, trusted)

    plan = provision.preview(manifest, trusted, provision.ProvisionRequest(provision.CREATE, "python", None))

    assert not plan.ready
    assert {b.code for b in plan.blockers} == {"missing-visibility", "missing-authority"}
    assert plan.visibility is None
    assert "- missing-authority: No approval to create repositories under acme.\n" in provision.render(plan)


def test_creating_a_registered_repository_is_refused_not_overwritten(adopted):
    _root, manifest, trusted = adopted
    request = provision.ProvisionRequest(provision.CREATE, "python", "private", frozenset({"acme"}))

    plan = provision.preview(manifest, trusted, request)

    assert [b.code for b in plan.blockers] == ["repository-exists"]


def test_adoption_without_the_base_branch_plans_no_files(adopted):
    root, manifest, trusted = adopted
    _git(root, "branch", "-m", "develop")
    plan = provision.preview(
        manifest, trusted, provision.ProvisionRequest(provision.ADOPT, "python", "private"), checkout=root,
    )

    assert [b.code for b in plan.blockers] == ["missing-branch"]
    assert plan.files == ()
    assert "open-pull-request" not in {op.kind for op in plan.operations}


def test_mode_and_checkout_must_be_explicit_and_match(adopted, tmp_path):
    root, manifest, trusted = adopted
    with pytest.raises(ValueError, match="mode"):
        provision.preview(manifest, trusted, provision.ProvisionRequest("replace", "python", "private"))
    with pytest.raises(ValueError, match="checkout"):
        provision.preview(manifest, trusted, provision.ProvisionRequest(provision.ADOPT, "python", "private"))
    with pytest.raises(ValueError, match="checkout"):
        provision.preview(
            manifest, trusted, provision.ProvisionRequest(provision.CREATE, "python", "private"), checkout=root,
        )
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "remote", "add", "origin", "https://github.com/acme/other.git")
    with pytest.raises(ValueError, match="not a clone of acme/shop"):
        provision.preview(
            manifest, trusted, provision.ProvisionRequest(provision.ADOPT, "python", "private"), checkout=other,
        )


ADOPT_PYTHON = provision.ProvisionRequest(provision.ADOPT, "python", "private")
LINEAR = {"kind": "linear", "linear_project_ids": ["L1"]}


def test_changed_authority_invalidates_the_preview_and_blocks_a_fresh_one(adopted):
    root, manifest, trusted = adopted
    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)
    assert plan.ready

    no_reviewers = replace(trusted, reviewers=frozenset())
    with pytest.raises(provision.StalePreviewError):
        provision.require_current(plan, manifest, no_reviewers, ADOPT_PYTHON, checkout=root)
    fresh = provision.preview(manifest, no_reviewers, ADOPT_PYTHON, checkout=root)
    assert "untrusted-owner" in {b.code for b in fresh.blockers}

    registered = trusted.registrations[0]
    narrowed = replace(
        trusted, registrations=(replace(registered, intake=replace(registered.intake, trusted=frozenset({"bob"}))),),
    )
    assert validate_manifest(_data_of(manifest), narrowed).manifest is not None
    with pytest.raises(provision.StalePreviewError):
        provision.require_current(plan, manifest, narrowed, ADOPT_PYTHON, checkout=root)


def _data_of(manifest: ProjectManifest) -> dict[str, Any]:
    return {
        "version": 1, "project": {"id": manifest.project_id}, "trusted_ref": manifest.trusted_ref,
        "repos": [{"repo": r.repo, "base": r.base} for r in manifest.repos],
        "product_source": {"kind": "doc", "location": "docs/product.md"}, "tracker": {"kind": "github"},
        "intake": {"label": manifest.intake.label}, "review": {"owners": list(manifest.review_owners)},
        "verification": {"profile": "none"},
    }


def test_omitted_settings_keep_the_existing_registration(adopted):
    root, _manifest_with_intake, trusted = adopted
    plan = provision.preview(_manifest(SHOP, trusted, intake=None), trusted, ADOPT_PYTHON, checkout=root)
    assert plan.registration == ()

    linear = _trusted(Project(
        repo=SHOP, factory_ref="main", linear_project_ids=frozenset({"L1", "L2"}), intake=Intake(linear_state="Ready"),
    ))
    subset = _manifest(SHOP, linear, tracker=LINEAR, intake={"linear_state": "Ready"})
    plan = provision.preview(subset, linear, ADOPT_PYTHON, checkout=root)
    assert plan.registration == ()
    assert plan.ready


def test_the_registration_diff_carries_the_previewed_branch():
    trusted = _trusted()
    create = provision.ProvisionRequest(provision.CREATE, "python", "private", frozenset({"acme"}))
    manifest = _manifest(
        NEW, trusted, repos=[{"repo": NEW, "base": "release"}], tracker=LINEAR, intake={"linear_state": "Ready"},
    )

    plan = provision.preview(manifest, trusted, create)

    assert plan.ready
    assert ("base_branches", None, "L1 -> release") in [(c.field, c.before, c.after) for c in plan.registration]

    github = _manifest(NEW, trusted, repos=[{"repo": NEW, "base": "release"}])
    plan = provision.preview(github, trusted, create)
    assert [b.code for b in plan.blockers] == ["base-mismatch"]


def test_a_tag_is_not_a_base_branch(adopted):
    root, manifest, trusted = adopted
    _git(root, "branch", "-m", "develop")
    _git(root, "tag", "main")

    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)

    assert [b.code for b in plan.blockers] == ["missing-branch"]
    assert "open-pull-request" not in {op.kind for op in plan.operations}


def test_head_is_not_a_base_branch(tmp_path):
    trusted = TrustedSettings(reviewers=frozenset({"alice"}))
    manifest = _manifest(SHOP, trusted, trusted_ref="HEAD")
    root = tmp_path / "shop"
    _shop(root, {"README.md": "# Shop\n"})
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)

    assert "missing-branch" in [b.code for b in plan.blockers]
    assert plan.revision is None
    assert "open-pull-request" not in {op.kind for op in plan.operations}


def test_adoption_previews_a_registration_with_qa_storage(adopted):
    root, _manifest_unused, _trusted_unused = adopted
    storage = QaStorage(
        "review-bucket", "us-east-1", None, "EXAMPLE_ACCESS", "EXAMPLE_SECRET", Path("/tmp/qa"),
        evidence_url="https://qa.example.org",
    )
    trusted = _trusted(Project(
        repo=SHOP, factory_ref="main", intake=Intake(label="factory:ready"), qa_storage=storage,
    ))
    manifest = _manifest(SHOP, trusted)

    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)

    assert plan.ready
    moved = _trusted(Project(
        repo=SHOP, factory_ref="main", intake=Intake(label="factory:ready"),
        qa_storage=replace(storage, evidence_root=Path("/tmp/qa-other")),
    ))
    with pytest.raises(provision.StalePreviewError):
        provision.require_current(plan, manifest, moved, ADOPT_PYTHON, checkout=root)


def test_adoption_never_adds_over_an_occupied_path(tmp_path):
    trusted = _trusted(Project(repo=SHOP, factory_ref="main", intake=Intake(label="factory:ready")))
    manifest = _manifest(SHOP, trusted)
    root = tmp_path / "shop"
    _shop(root, {"README.md": "# Shop\n", "scripts": "not a directory\n"})
    (root / "factory.md").symlink_to("README.md")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "occupied")

    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)

    actions = {f.path: f.action for f in plan.files}
    assert actions["factory.md"] == "preserve"
    assert actions[SETUP] == actions[CHECK] == "conflict"
    assert [b.code for b in plan.blockers] == ["occupied-path"]
    pull = next(op for op in plan.operations if op.kind == "open-pull-request")
    assert pull.target == f"{sum(a == 'add' for a in actions.values())} new files against main"


def test_a_differing_file_that_is_not_utf8_is_preserved(tmp_path):
    trusted = _trusted(Project(repo=SHOP, factory_ref="main", intake=Intake(label="factory:ready")))
    manifest = _manifest(SHOP, trusted)
    root = tmp_path / "shop"
    _shop(root, {INSTRUCTIONS: "hello".encode("utf-16")})

    plan = provision.preview(manifest, trusted, ADOPT_PYTHON, checkout=root)

    assert {f.path: f.action for f in plan.files}[INSTRUCTIONS] == "preserve"
