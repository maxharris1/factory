from dataclasses import replace
from pathlib import Path

import pytest

from lib.orch_yml import OrchConfig
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, project_id
from lib.project_manifest import TrustedSettings, validate_manifest
from lib.project_profiles import render_profile
from lib.project_provision import (
    ProvisionApproval,
    ProvisionHaltError,
    ProvisionResult,
    RemoteRepo,
    StagedRegistration,
    apply_plan,
)
from lib.project_provision_plan import CREATE, ProvisionRequest, preview

REPO = "acme/new-app"
TRUSTED = TrustedSettings(reviewers=frozenset({"alice"}))
REQUEST = ProvisionRequest(CREATE, "python", "private", frozenset({"acme"}))


class FakeTracker:
    def __init__(self):
        self.remote = None
        self.calls = []

    def get_repo(self, repo):
        self.calls.append(("get", repo, self.remote))
        return self.remote

    def create_repo(self, repo, visibility):
        self.calls.append(("create", repo, visibility))
        self.remote = RemoteRepo(repo, "R1", visibility)
        return self.remote

    def create_branch(self, repo, branch):
        self.calls.append(("branch", repo, branch))

    def put_file(self, repo, branch, path, content, executable):
        self.calls.append(("file", repo, branch, path, content, executable))

    def create_label(self, repo, label):
        self.calls.append(("label", repo, label))

    def stage_registration(self, registration):
        self.calls.append(("stage", registration))


@pytest.fixture
def approved():
    result = validate_manifest({
        "version": 1,
        "project": {"id": "new-app"},
        "trusted_ref": "release",
        "repos": [{"repo": "acme/other"}, {"repo": "Acme/New-App"}],
        "product_source": {"kind": "doc", "location": "docs/product.md"},
        "tracker": {"kind": "github"},
        "intake": {"label": "factory:ready"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "none"},
    }, TRUSTED)
    manifest = result.manifest
    assert manifest is not None, result.findings
    plan = preview(manifest, TRUSTED, REQUEST, repo=REPO)
    assert plan.ready
    return plan, manifest, ProvisionApproval("alice", plan.digest)


def test_approved_plan_creates_repo_branch_files_and_stages_registration(approved, tmp_path, monkeypatch):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    monkeypatch.chdir(tmp_path)
    config = Path("orch.yml")
    config.write_text("projects: []\n")

    def forbid(*args, **kwargs):
        pytest.fail("unexpected subprocess or network access")

    monkeypatch.setattr("subprocess.run", forbid)
    monkeypatch.setattr("socket.socket", forbid)
    result = apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)

    files = render_profile(manifest, REQUEST.profile, REPO)
    staged = StagedRegistration(REPO, manifest.project_id, plan.digest, plan.registration)
    assert tracker.remote == RemoteRepo(REPO, "R1", "private")
    assert [call for call in tracker.calls if call[0] != "get"] == [
        ("create", REPO, "private"),
        ("branch", REPO, "release"),
        *(("file", REPO, "release", f.path, f.text.encode(), f.executable) for f in files),
        ("label", REPO, "factory:ready"),
        ("stage", staged),
    ]
    assert result == ProvisionResult("R1", "release", tuple(f.path for f in files), plan.labels, staged)
    assert config.read_text() == "projects: []\n"


def test_every_write_follows_identity_and_visibility_check(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)

    assert tracker.calls[:2] == [("get", REPO, None), ("create", REPO, "private")]
    writes = ["branch", *("file" for _ in plan.files), "label", "stage"]
    for read, write, action in zip(tracker.calls[2::2], tracker.calls[3::2], writes, strict=True):
        assert read == ("get", REPO, RemoteRepo(REPO, "R1", "private"))
        assert write[0] == action


@pytest.mark.parametrize("drift", [{"visibility": "public"}, {"repo_id": "R2"}, {"repo": "acme/renamed"}])
def test_identity_or_visibility_drift_halts_before_next_write(approved, drift):
    class ChangedAfterBranch(FakeTracker):
        def create_branch(self, repo, branch):
            super().create_branch(repo, branch)
            self.remote = replace(self.remote, **drift)

    plan, manifest, approval = approved
    tracker = ChangedAfterBranch()
    with pytest.raises(ProvisionHaltError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert [call[0] for call in tracker.calls] == ["get", "create", "get", "branch", "get"]


@pytest.mark.parametrize("change", [{"visibility": "public"}, {"repo": "acme/other"}, {"repo_id": ""}])
def test_wrong_creation_response_halts_before_branch(approved, change):
    class WrongResponse(FakeTracker):
        def create_repo(self, repo, visibility):
            return replace(super().create_repo(repo, visibility), **change)

    plan, manifest, approval = approved
    tracker = WrongResponse()
    with pytest.raises(ProvisionHaltError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert [call[0] for call in tracker.calls] == ["get", "create"]


def test_retry_refuses_existing_repository(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    tracker.calls.clear()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "repository-exists"
    assert tracker.calls == [("get", REPO, tracker.remote)]


@pytest.mark.parametrize("logins", [frozenset({"Alice"}), None])
def test_approver_login_is_case_insensitive(approved, logins):
    _, manifest, _ = approved
    config = OrchConfig(
        poll_seconds=60, projects=(), approver_logins=logins, trusted_logins={"Alice": frozenset({"claude-bot"})},
    )
    trusted = TrustedSettings.from_orch_config(config)
    plan = preview(manifest, trusted, REQUEST, repo=REPO)
    assert plan.ready
    result = apply_plan(plan, manifest, trusted, REQUEST, ProvisionApproval("ALICE", plan.digest), FakeTracker())
    assert result.registration.repo == REPO


@pytest.mark.parametrize("change", [{"digest": "different"}, {"approver": "bob"}, {"approver": ["alice"]}])
def test_unapproved_plan_writes_nothing(approved, change):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, replace(approval, **change), tracker)
    assert error.value.code == "unapproved"
    assert tracker.calls == []


def test_changed_manifest_invalidates_approval(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, replace(manifest, name="Changed"), TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "stale-plan"
    assert tracker.calls == []


def test_approval_cannot_override_missing_owner_authority(approved):
    _, manifest, _ = approved
    request = replace(REQUEST, create_owners=frozenset())
    plan = preview(manifest, TRUSTED, request, repo=REPO)
    approval = ProvisionApproval("alice", plan.digest)
    tracker = FakeTracker()
    for candidate in (plan, replace(plan, blockers=())):
        with pytest.raises(ProvisionHaltError):
            apply_plan(candidate, manifest, TRUSTED, request, approval, tracker)
    assert tracker.calls == []


@pytest.mark.parametrize("change", [{"branch": "other"}, {"visibility": "public"}, {"files": ()}])
def test_altered_plan_cannot_reuse_digest(approved, change):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(replace(plan, **change), manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "plan-mismatch"
    assert tracker.calls == []


@pytest.mark.parametrize("expected_id", ["R1", "R2"])
def test_creation_respects_manifest_repository_id(approved, expected_id):
    _, manifest, _ = approved
    entry = replace(manifest.repos[1], repo_id=expected_id)
    manifest = replace(manifest, repos=(entry,), intake=None)
    request = replace(REQUEST, visibility="public")
    plan = preview(manifest, TRUSTED, request)
    approval = ProvisionApproval("alice", plan.digest)
    tracker = FakeTracker()

    if expected_id == "R1":
        result = apply_plan(plan, manifest, TRUSTED, request, approval, tracker)
        assert tracker.remote == RemoteRepo(REPO, expected_id, "public")
        assert result.labels == ()
        assert all(call[0] != "label" for call in tracker.calls)
    else:
        with pytest.raises(ProvisionHaltError) as error:
            apply_plan(plan, manifest, TRUSTED, request, approval, tracker)
        assert error.value.code == "identity-mismatch"
        assert [call[0] for call in tracker.calls] == ["get", "create"]


@pytest.mark.parametrize("owner, expected_id", [("billing", None), ("new-app", None), ("new-app", "R1")])
def test_creation_rejects_registered_id(approved, owner, expected_id):
    _, manifest, _ = approved
    binding = RepoBinding(project_id(owner), "acme/existing", repo_id="R1")
    trusted = replace(TRUSTED, registry=ProjectIdentityRegistry.from_bindings([binding]))
    entry = replace(manifest.repos[1], repo_id=expected_id)
    manifest = replace(manifest, repos=(entry,))
    plan = preview(manifest, trusted, REQUEST)
    assert plan.ready
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError, match="identity-mismatch"):
        apply_plan(plan, manifest, trusted, REQUEST, ProvisionApproval("alice", plan.digest), tracker)
    writes = [call[0] for call in tracker.calls if call[0] != "get"]
    assert writes == ([] if expected_id else ["create"])


def test_creation_rejects_sibling_id(approved):
    _, manifest, _ = approved
    sibling, target = manifest.repos
    manifest = replace(manifest, repos=(replace(sibling, repo_id="R1"), target))
    plan = preview(manifest, TRUSTED, REQUEST, repo=REPO)
    assert plan.ready
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError, match="identity-mismatch"):
        apply_plan(plan, manifest, TRUSTED, REQUEST, ProvisionApproval("alice", plan.digest), tracker)
    assert [call[0] for call in tracker.calls] == ["get", "create"]
