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
    ProvisionMarker,
    ProvisionResult,
    RemoteFile,
    RemoteRepo,
    StagedRegistration,
    apply_plan,
)
from lib.project_provision_plan import CREATE, ProvisionRequest, preview

REPO = "acme/new-app"
TRUSTED = TrustedSettings(reviewers=frozenset({"alice"}))
REQUEST = ProvisionRequest(CREATE, "python", "private", frozenset({"acme"}))


WRITES = {"create", "branch", "file", "label", "stage"}


class FakeTracker:
    def __init__(self, lose=None, assigned_id=None):
        self.assigned_id = assigned_id
        self.remote = None
        self.branches = set()
        self.files = {}
        self.labels = set()
        self.staged = None
        self.calls = []
        self.lose = lose

    def _record(self, call):
        self.calls.append(call)
        if self.lose is not None and call[:len(self.lose)] == self.lose:
            self.lose = None
            raise TimeoutError("response lost")

    def get_repo(self, repo):
        self.calls.append(("get", repo, self.remote))
        return self.remote

    def assigned_repo_id(self, repo):
        return self.assigned_id

    def create_repo(self, repo, visibility, marker):
        self.remote = RemoteRepo(repo, self.assigned_id or "R1", visibility, marker)
        self._record(("create", repo, visibility))
        return self.remote

    def branch_exists(self, repo, branch):
        self.calls.append(("branch?", repo, branch))
        return branch in self.branches

    def create_branch(self, repo, branch):
        self.branches.add(branch)
        self._record(("branch", repo, branch))

    def list_files(self, repo, branch):
        self.calls.append(("list", repo, branch))
        return dict(self.files)

    def get_file(self, repo, branch, path):
        self.calls.append(("read", repo, branch, path))
        return self.files.get(path)

    def create_file(self, repo, branch, path, content, executable):
        created = path not in self.files
        if created:
            self.files[path] = RemoteFile(content, executable)
        self._record(("file", repo, branch, path, content, executable))
        return created

    def has_label(self, repo, label):
        self.calls.append(("label?", repo, label))
        return label in self.labels

    def create_label(self, repo, label):
        self.labels.add(label)
        self._record(("label", repo, label))

    def get_staged_registration(self, repo):
        self.calls.append(("staged?", repo))
        return self.staged

    def stage_registration(self, registration):
        self.staged = registration
        self._record(("stage", registration))

    def state(self):
        return self.remote, self.branches, self.files, self.labels, self.staged

    def writes(self):
        return [call for call in self.calls if call[0] in WRITES]


@pytest.fixture(autouse=True)
def no_process_or_network(monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("unexpected subprocess or network access")

    for target in ("subprocess.run", "subprocess.Popen", "socket.socket", "socket.create_connection"):
        monkeypatch.setattr(target, forbid)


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
    result = apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)

    files = render_profile(manifest, REQUEST.profile, REPO)
    staged = StagedRegistration(REPO, manifest.project_id, plan.digest, plan.registration)
    assert tracker.remote == RemoteRepo(REPO, "R1", "private", ProvisionMarker(manifest.project_id, plan.digest))
    assert tracker.writes() == [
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
    assert [call[0] for call in tracker.writes()[1:]] == writes
    lookups = {call[0] for call in tracker.calls} - WRITES - {"get"}
    assert lookups == {"branch?", "list", "label?", "staged?"}
    previous = 1
    for index, call in enumerate(tracker.calls[2:], start=2):
        if call[0] in WRITES:
            reads = tracker.calls[previous + 1:index]
            assert reads and reads[-1] == ("get", REPO, tracker.remote)
            previous = index


@pytest.mark.parametrize("lookup", ["branch_exists", "list_files", "has_label", "get_staged_registration"])
def test_identity_change_during_lookup_halts_before_write(approved, lookup):
    plan, manifest, approval = approved
    last_file = plan.files[-1].path
    lose = {
        "branch_exists": ("create",),
        "list_files": ("branch",),
        "has_label": ("file", REPO, "release", last_file),
        "get_staged_registration": ("label",),
    }[lookup]

    class SwapsMarker(FakeTracker):
        armed = False

    def swapping(self, *args):
        result = getattr(FakeTracker, lookup)(self, *args)
        if self.armed:
            self.remote = replace(self.remote, marker=ProvisionMarker(project_id("other"), plan.digest))
        return result

    setattr(SwapsMarker, lookup, swapping)
    tracker = SwapsMarker(lose=lose)
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    state = tracker.state()
    tracker.calls.clear()
    tracker.armed = True

    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "project-mismatch"
    assert tracker.writes() == []
    assert tracker.state()[1:] == state[1:]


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
    assert [call[0] for call in tracker.calls] == ["get", "create", "branch?", "get", "branch", "list", "get"]
    assert tracker.writes() == [("create", REPO, "private"), ("branch", REPO, "release")]


@pytest.mark.parametrize("change", [
    {"visibility": "public"}, {"repo": "acme/other"}, {"repo_id": ""}, {"marker": None},
    {"marker": ProvisionMarker(project_id("billing"), "digest")},
])
def test_wrong_creation_response_halts_before_branch(approved, change):
    class WrongResponse(FakeTracker):
        def create_repo(self, repo, visibility, marker):
            return replace(super().create_repo(repo, visibility, marker), **change)

    plan, manifest, approval = approved
    tracker = WrongResponse()
    with pytest.raises(ProvisionHaltError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert [call[0] for call in tracker.calls] == ["get", "create"]


def test_retry_after_completion_writes_nothing(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    first = apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    state = tracker.state()
    tracker.calls.clear()
    assert apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker) == first
    assert tracker.writes() == []
    assert tracker.state() == state


@pytest.fixture
def lost_steps(approved):
    plan, _, _ = approved
    return [("create",), ("branch",), *(("file", REPO, "release", f.path) for f in plan.files), ("label",), ("stage",)]


def test_lost_response_then_retry_creates_each_resource_once(approved, lost_steps):
    plan, manifest, approval = approved
    clean = FakeTracker()
    expected = apply_plan(plan, manifest, TRUSTED, REQUEST, approval, clean)
    for lose in lost_steps:
        tracker = FakeTracker(lose=lose)
        with pytest.raises(TimeoutError):
            apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
        assert apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker) == expected, lose
        assert tracker.state() == clean.state(), lose
        assert tracker.writes() == clean.writes(), lose


@pytest.mark.parametrize("marker, code", [
    (None, "repository-exists"),
    (ProvisionMarker(project_id("billing"), "digest"), "project-mismatch"),
    ("other-digest", "plan-mismatch"),
])
def test_existing_repo_without_matching_marker_halts(approved, marker, code):
    plan, manifest, approval = approved
    if marker == "other-digest":
        marker = ProvisionMarker(manifest.project_id, "0" * 64)
    tracker = FakeTracker()
    tracker.remote = RemoteRepo(REPO, "R1", "private", marker)
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == code
    assert [call[0] for call in tracker.calls] == ["get"]


def test_changed_plan_after_lost_response_halts(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker(lose=("create",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    tracker.calls.clear()

    changed = replace(manifest, name="Changed")
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, changed, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "stale-plan"
    assert tracker.calls == []

    fresh = preview(changed, TRUSTED, REQUEST, repo=REPO)
    assert fresh.ready and fresh.digest != plan.digest
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(fresh, changed, TRUSTED, REQUEST, ProvisionApproval("alice", fresh.digest), tracker)
    assert error.value.code == "plan-mismatch"
    assert tracker.writes() == []


@pytest.mark.parametrize("tamper", ["content", "executable"])
def test_unowned_file_halts_without_overwrite(approved, tamper):
    plan, manifest, approval = approved
    files = render_profile(manifest, REQUEST.profile, REPO)
    first, target, *_ = files
    tracker = FakeTracker(lose=("branch",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    tracker.files[first.path] = RemoteFile(first.text.encode(), first.executable)
    content, executable = target.text.encode(), target.executable
    if tamper == "content":
        content += b"# someone else's\n"
    else:
        executable = not executable
    tracker.files[target.path] = RemoteFile(content, executable)
    tracker.calls.clear()

    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "unowned-file"
    assert tracker.writes() == []
    assert tracker.files[target.path] == RemoteFile(content, executable)
    assert tracker.labels == set() and tracker.staged is None


@pytest.mark.parametrize("conflict", ["extra-path", "later-file"])
def test_unowned_branch_content_halts_before_any_write(approved, conflict):
    plan, manifest, approval = approved
    files = render_profile(manifest, REQUEST.profile, REPO)
    tracker = FakeTracker(lose=("branch",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    if conflict == "extra-path":
        tracker.files["owner-notes.md"] = RemoteFile(b"owner", False)
    else:
        tracker.files[files[-1].path] = RemoteFile(b"owner", files[-1].executable)
    owned = dict(tracker.files)
    tracker.calls.clear()

    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "unowned-file"
    assert tracker.writes() == []
    assert tracker.files == owned
    assert tracker.labels == set() and tracker.staged is None


@pytest.mark.parametrize("arrives", [b"owner data", "ours"])
def test_file_added_concurrently_is_never_overwritten(approved, arrives):
    plan, manifest, approval = approved
    files = render_profile(manifest, REQUEST.profile, REPO)
    target = files[0]
    planted = RemoteFile(target.text.encode(), target.executable) if arrives == "ours" else RemoteFile(arrives, False)

    class Racing(FakeTracker):
        def list_files(self, repo, branch):
            seen = super().list_files(repo, branch)
            self.files[target.path] = planted
            return seen

    tracker = Racing(lose=("branch",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    tracker.files.clear()
    tracker.calls.clear()

    if arrives == "ours":
        result = apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
        assert result.seeded == tuple(f.path for f in files)
    else:
        with pytest.raises(ProvisionHaltError) as error:
            apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
        assert error.value.code == "unowned-file"
        assert [call[0] for call in tracker.writes()] == ["file"]
        assert tracker.labels == set() and tracker.staged is None
    assert tracker.files[target.path] == planted


def test_unequal_staged_registration_halts(approved):
    plan, manifest, approval = approved
    tracker = FakeTracker(lose=("label",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    other = StagedRegistration(REPO, manifest.project_id, plan.digest, ())
    tracker.staged = other
    tracker.calls.clear()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, approval, tracker)
    assert error.value.code == "registration-mismatch"
    assert tracker.writes() == []
    assert tracker.staged == other


@pytest.mark.parametrize("withdraw", ["approval", "reviewer", "owners"])
def test_missing_authorization_on_retry_halts_before_any_tracker_call(approved, withdraw):
    plan, manifest, approval = approved
    trusted, request = TRUSTED, REQUEST
    tracker = FakeTracker(lose=("branch",))
    with pytest.raises(TimeoutError):
        apply_plan(plan, manifest, trusted, request, approval, tracker)
    tracker.calls.clear()
    if withdraw == "approval":
        approval = None
    elif withdraw == "reviewer":
        trusted = replace(TRUSTED, reviewers=frozenset({"bob"}))
    else:
        request = replace(REQUEST, create_owners=frozenset())
        plan = preview(manifest, trusted, request, repo=REPO)
        approval = ProvisionApproval("alice", plan.digest)
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, trusted, request, approval, tracker)
    assert error.value.code == ("blocked" if withdraw == "owners" else "unapproved")
    assert tracker.calls == []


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


@pytest.mark.parametrize("change", [{"digest": "different"}, {"approver": "bob"}, {"approver": ["alice"]}, None])
def test_unapproved_plan_writes_nothing(approved, change):
    plan, manifest, approval = approved
    tracker = FakeTracker()
    with pytest.raises(ProvisionHaltError) as error:
        apply_plan(plan, manifest, TRUSTED, REQUEST, change and replace(approval, **change), tracker)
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
        assert tracker.remote.repo_id == expected_id and tracker.remote.visibility == "public"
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


@pytest.mark.parametrize("registered", [False, True])
def test_known_assigned_id_mismatch_halts_before_create(approved, registered):
    _, manifest, _ = approved
    entry = replace(manifest.repos[1], repo_id=None if registered else "R2")
    manifest = replace(manifest, repos=(entry,))
    trusted = TRUSTED
    if registered:
        binding = RepoBinding(project_id("billing"), "acme/existing", repo_id="R1")
        trusted = replace(TRUSTED, registry=ProjectIdentityRegistry.from_bindings([binding]))
    plan = preview(manifest, trusted, REQUEST)
    tracker = FakeTracker(assigned_id="R1")
    with pytest.raises(ProvisionHaltError, match="identity-mismatch"):
        apply_plan(plan, manifest, trusted, REQUEST, ProvisionApproval("alice", plan.digest), tracker)
    assert tracker.writes() == []
