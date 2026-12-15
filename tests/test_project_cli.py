import json
import shutil
import socket
import stat
import subprocess
import threading
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from lib import cli
from lib.commands import common
from lib.commands import project as project_commands
from lib.commands.project import LocalTracker, _load_progress, _recorded_plan, _trusted
from lib.project_manifest import validate_manifest
from lib.project_profiles import render_profile
from lib.project_provision import ProvisionApproval, ProvisionHaltError, ProvisionMarker, apply_plan
from lib.project_provision_plan import CREATE, ProvisionRequest, preview

ORCH = """poll_seconds: 60
projects:
  - repo: acme/shop-web
    factory_ref: main
    intake: {label: factory:ready}
approver_logins: [alice]
"""
RECORD = """Q1: Who votes? 1. Members by invite (recommended: matches a closed club) 2. Anyone with a link
Vision: intent: members propose books and vote monthly.
Users: intent: club members; one organizer.
Exclusions: intent: no payments.
Proof journeys: intent: a member proposes a book and casts one vote.
Open decisions: create acme/book-vote and register it (owner).
"""
MANIFEST = """version: 1
project: {id: book-vote}
trusted_ref: main
repos: [{repo: acme/book-vote, base: main}]
product_source: {kind: doc, location: docs/vision.md}
tracker: {kind: github}
review: {owners: [alice]}
verification: {profile: none}
"""
REGISTERED = MANIFEST.replace("acme/book-vote", "acme/shop-web") + "intake: {label: factory:ready}\n"
ADOPT_MANIFEST = """version: 1
project: {id: "repo:acme:shop-web"}
trusted_ref: main
repos: [{repo: acme/shop-web, base: main}]
product_source: {kind: doc, location: docs/product.md}
tracker: {kind: github}
intake: {label: factory:ready}
review: {owners: [alice]}
verification: {profile: none, verify: verify-shop, journeys: [checkout]}
"""
BASE_INIT = [
    "project", "init", "--orch", "orch.yml", "--record", "record.md", "--manifest", "manifest.yml",
    "--state", "state",
]
INIT = [*BASE_INIT, "--features-dir", "features"]
PROGRESS = Path("state/progress.json")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("orch project attempted a network connection")

    popen = subprocess.Popen

    def git_only(args, *rest, **kwargs):
        if isinstance(args, str) or Path(args[0]).name != "git":
            pytest.fail(f"unexpected subprocess: {args}")
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(subprocess, "Popen", git_only)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("orch.yml").write_text(ORCH)
    Path("record.md").write_text(RECORD)
    Path("manifest.yml").write_text(MANIFEST)
    Path("features").mkdir()
    Path("features/vote.md").write_text("Cast a vote")
    return tmp_path


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git", "-C", str(root),
            "-c", "maintenance.auto=false", "-c", "gc.auto=0",
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            *args,
        ],
        text=True,
    ).strip()


def _checkout(
    root: Path,
    repo: str = "acme/shop-web",
    files: dict[str, str] | None = None,
    branch: str = "main",
) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", branch)
    _git(root, "remote", "add", "origin", f"https://github.com/{repo}.git")
    payload = files if files is not None else {
        "docs/product.md": "# Shop\nReview by: 2026-01-01\n\n- checkout: Receipt by email\n",
        "docs/architecture.md": "# Architecture\n- orders: Worker handles orders\n",
        "skills/verify-shop/SKILL.md": "# Verify shop\n",
        "skills/verify-shop/features/checkout.md": "# Checkout\n\n## Source paths\n- `src/orders.py`\n- `tests/test_checkout.py`\n",
        "src/orders.py": "ORDERS = []\n",
        "tests/test_checkout.py": "def test_checkout():\n    assert True\n",
    }
    for rel, content in payload.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return _git(root, "rev-parse", "HEAD")


def test_cli_dispatches_project_command(project):
    assert cli.main(INIT) == 0
    assert PROGRESS.is_file()
    assert cli.main(["project"]) == 2
    assert "project init" in cli.USAGE
    assert "project adopt" in cli.USAGE
    assert "project plan" in cli.USAGE
    assert "project doctor" in cli.USAGE
    assert "project activate" in cli.USAGE
    assert "project apply" in cli.USAGE


def test_init_validates_greenfield_record_read_only(project, capsys):
    before = snapshot(project)
    assert cli.main([*INIT, "--json"]) == 0
    assert snapshot(project) == {**before, PROGRESS: PROGRESS.read_bytes()}
    assert json.loads(PROGRESS.read_text()) == json.loads(capsys.readouterr().out) == {
        "version": 1,
        "manifest": {
            "data": yaml.safe_load(MANIFEST),
            "sha256": sha256(MANIFEST.encode()).hexdigest(),
            "project_id": "book-vote",
            "repos": ["acme/book-vote"],
        },
        "discovery": {
            "mode": "init",
            "record_path": str(project / "record.md"),
            "record_sha256": sha256(RECORD.encode()).hexdigest(),
        },
    }


@pytest.mark.parametrize(("record", "manifest", "finding"), [
    (RECORD.split("Open decisions")[0], MANIFEST, "missing section: Open decisions"),
    (RECORD.replace("intent: club members; one organizer.", " "), MANIFEST, "empty section: Users"),
    (RECORD.replace("Vision:", "~~~\nVision:").replace("Users:", "~~~\nUsers:"), MANIFEST, "missing section: Vision"),
    (RECORD, MANIFEST.replace("alice", "bob"), "review.owners[0] untrusted-owner"),
    (RECORD, MANIFEST.replace("profile: none", "profile: none, journeys: [buy]"), "absent-journey"),
    (RECORD, MANIFEST + "version: 2\n", "invalid YAML"),
    (RECORD, "repos: &loop [*loop]", "invalid YAML"),
    (RECORD, MANIFEST.replace("acme/book-vote", "bad"), "repos[0].repo invalid"),
])
def test_init_reports_findings_without_writes(project, capsys, record, manifest, finding):
    Path("record.md").write_text(record)
    Path("manifest.yml").write_text(manifest)
    assert cli.main(INIT) == 1
    assert finding in capsys.readouterr().err
    assert not PROGRESS.parent.exists()


def test_init_refuses_registered_repo(project, capsys):
    Path("manifest.yml").write_text(REGISTERED)
    before = snapshot(project)
    assert cli.main(INIT) == 1
    assert capsys.readouterr().err.strip() == "acme/shop-web is already registered in orch.yml; adopt it instead"
    assert snapshot(project) == before


def test_init_reports_registered_repo_alongside_other_findings(project, capsys):
    Path("record.md").write_text(RECORD.split("Proof journeys")[0])
    Path("manifest.yml").write_text(MANIFEST.replace("base: main}", "base: main}, null, {repo: Acme/Shop-Web}"))
    assert cli.main(INIT) == 1
    errors = capsys.readouterr().err
    assert "missing section: Proof journeys" in errors
    assert "repos[1] type" in errors
    assert "Acme/Shop-Web is already registered" in errors
    assert not PROGRESS.parent.exists()


def test_reinit_drops_stale_approval_only_after_validation(project):
    PROGRESS.parent.mkdir()
    PROGRESS.write_text('{"approval": "old"}')
    Path("manifest.yml").write_text(MANIFEST.replace("profile: none", "profile: none, journeys: [vote]"))
    Path("record.md").write_text(RECORD.replace("Users:", "## USERS\n"))
    assert cli.main(BASE_INIT) == 1
    assert json.loads(PROGRESS.read_text()) == {"approval": "old"}
    assert cli.main(INIT) == 0
    assert "approval" not in json.loads(PROGRESS.read_text())


@pytest.mark.parametrize("path", ["record.md", "manifest.yml", "orch.yml", "features"])
def test_unreadable_input(project, capsys, path):
    Path(path).rename("missing")
    assert cli.main(INIT) == 2
    assert path in capsys.readouterr().err
    assert not PROGRESS.parent.exists()


def test_invalid_trusted_config(project, capsys):
    Path("orch.yml").write_text(ORCH.replace("60", "45"))
    assert cli.main(INIT) == 2
    assert "poll_seconds" in capsys.readouterr().err
    assert not PROGRESS.parent.exists()


def test_progress_cannot_overwrite_an_input(project):
    PROGRESS.parent.mkdir()
    Path("record.md").rename(PROGRESS)
    Path("record.md").symlink_to(PROGRESS)
    before = snapshot(project)
    assert cli.main(INIT) == 2
    assert snapshot(project) == before


def test_progress_cannot_write_into_feature_map(project):
    PROGRESS.parent.symlink_to("features")
    before = snapshot(project)
    assert cli.main(INIT) == 2
    assert snapshot(project) == before


def test_failed_replace_preserves_progress_and_removes_temp_file(project, monkeypatch):
    PROGRESS.parent.mkdir()
    PROGRESS.write_text("old")

    def fail_replace(src, dst):
        assert Path(src).parent == PROGRESS.parent.resolve()
        assert json.loads(Path(src).read_text())["manifest"]["project_id"] == "book-vote"
        raise OSError("replace failed")

    monkeypatch.setattr("os.replace", fail_replace)
    assert cli.main(INIT) == 2
    assert list(PROGRESS.parent.iterdir()) == [PROGRESS]
    assert PROGRESS.read_text() == "old"


def test_adopt_reports_discovery_from_fixture_checkout_read_only(project, capsys):
    checkout = project / "shop-web"
    revision = _checkout(checkout)
    (checkout / "docs/product.md").write_text("- checkout: Uncommitted edit\n")
    (checkout / "skills/verify-shop/features/uncommitted.md").write_text("# Uncommitted\n")
    orch_before = Path("orch.yml").read_bytes()
    head_before = _git(checkout, "rev-parse", "HEAD")
    status_before = _git(checkout, "status", "--porcelain")

    assert cli.main([
        "project", "adopt", "--checkout", str(checkout), "--orch", "orch.yml",
        "--state", "state", "--as-of", "2026-12-14",
    ]) == 0
    out = capsys.readouterr().out
    assert "acme/shop-web" in out
    assert revision in out
    assert "missing-product" in out
    imported = json.loads(PROGRESS.read_text())
    assert imported["version"] == 1
    assert imported["manifest"]["project_id"] == "repo:acme:shop-web"
    assert imported["manifest"]["repos"] == ["acme/shop-web"]
    assert imported["manifest"]["sha256"] == sha256(
        json.dumps(imported["manifest"]["data"], sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert imported["discovery"] == {
        "mode": "adopt",
        "record_path": None,
        "record_sha256": None,
        "checkout": str(checkout.resolve()),
        "as_of": "2026-12-14",
        "revision": revision,
    }
    assert Path("orch.yml").read_bytes() == orch_before
    assert _git(checkout, "rev-parse", "HEAD") == head_before
    assert _git(checkout, "status", "--porcelain") == status_before

    Path("adopt.yml").write_text(ADOPT_MANIFEST)
    stale = {**imported, "approval": {"approver": "alice"}, "plan": {"digest": "old"}}
    PROGRESS.write_text(json.dumps(stale))
    assert cli.main([
        "project", "adopt", "--checkout", str(checkout), "--manifest", "adopt.yml",
        "--record", "record.md", "--orch", "orch.yml", "--state", "state",
        "--as-of", "2026-12-14", "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    saved = json.loads(PROGRESS.read_text())
    assert payload["progress"] == saved
    assert "approval" not in saved and "plan" not in saved
    assert saved["manifest"]["sha256"] == sha256(ADOPT_MANIFEST.encode()).hexdigest()
    assert saved["discovery"]["record_path"] == str((project / "record.md").resolve())
    assert saved["discovery"]["record_sha256"] == sha256(RECORD.encode()).hexdigest()
    report = payload["report"]
    assert report["revision"] == revision
    assert any(f["key"] == "checkout" and f["value"] == "Receipt by email" for f in report["product_map"])
    assert any(f["key"] == "orders" for f in report["architecture"])
    assert any(f["key"] == "checkout" and f["value"] == "journey" for f in report["verification"])
    assert any(q["code"] == "stale-document" for q in report["questions"])
    assert Path("orch.yml").read_bytes() == orch_before
    assert _git(checkout, "rev-parse", "HEAD") == head_before
    assert _git(checkout, "status", "--porcelain") == status_before

    Path("adopt-uncommitted.yml").write_text(ADOPT_MANIFEST.replace("[checkout]", "[uncommitted]"))
    assert cli.main([
        "project", "adopt", "--checkout", str(checkout), "--manifest", "adopt-uncommitted.yml",
        "--orch", "orch.yml", "--state", "state", "--as-of", "2026-12-14",
    ]) == 1
    assert "absent-journey" in capsys.readouterr().err
    assert json.loads(PROGRESS.read_text()) == saved


def test_plan_prints_dry_run_and_records_digest(project, capsys):
    orch_before = Path("orch.yml").read_bytes()
    assert cli.main(INIT) == 0
    capsys.readouterr()

    assert cli.main(["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python"]) == 0
    blocked_out = capsys.readouterr().out
    assert "# Dry run: create acme/book-vote" in blocked_out
    assert "missing-visibility:" in blocked_out
    assert "missing-authority:" in blocked_out
    blocked = json.loads(PROGRESS.read_text())
    assert blocked["plan"]["dry_run"] == blocked_out
    assert blocked["plan"]["digest"] == blocked["plan"]["plan"]["digest"]
    assert blocked["plan"]["manifest_sha256"] == blocked["manifest"]["sha256"]
    assert blocked["plan"]["request"] == {
        "mode": "create",
        "profile": "python",
        "visibility": None,
        "create_owners": [],
    }

    PROGRESS.write_text(json.dumps({**blocked, "approval": "old", "apply": "old", "activation": "old"}))
    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--visibility", "private", "--create-owner", " Acme ", "--json",
    ]) == 0
    ready_plan = json.loads(capsys.readouterr().out)
    saved = json.loads(PROGRESS.read_text())
    assert saved["plan"] == ready_plan
    assert not any(key in saved for key in ("approval", "apply", "activation"))
    assert ready_plan["request"] == {
        "mode": "create",
        "profile": "python",
        "visibility": "private",
        "create_owners": ["acme"],
    }
    assert ready_plan["plan"]["blockers"] == []
    assert ready_plan["digest"] != blocked["plan"]["digest"]
    assert len(ready_plan["plan"]) == 15
    assert Path("orch.yml").read_bytes() == orch_before

    checkout = project / "shop-web"
    revision = _checkout(checkout)
    head_before = _git(checkout, "rev-parse", "HEAD")
    status_before = _git(checkout, "status", "--porcelain")
    Path("adopt.yml").write_text(ADOPT_MANIFEST)
    assert cli.main([
        "project", "adopt", "--checkout", str(checkout), "--manifest", "adopt.yml",
        "--orch", "orch.yml", "--state", "state", "--as-of", "2026-12-14",
    ]) == 0
    capsys.readouterr()

    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml",
        "--profile", "python", "--visibility", "private",
    ]) == 0
    adopt_out = capsys.readouterr().out
    assert "# Dry run: adopt acme/shop-web" in adopt_out
    assert f"main at {revision}" in adopt_out
    adopted_progress = json.loads(PROGRESS.read_text())
    assert adopted_progress["plan"]["plan"]["mode"] == "adopt"
    assert adopted_progress["plan"]["plan"]["revision"] == revision
    assert adopted_progress["plan"]["plan"]["blockers"] == []
    assert adopted_progress["plan"]["dry_run"] == adopt_out
    assert Path("orch.yml").read_bytes() == orch_before
    assert _git(checkout, "rev-parse", "HEAD") == head_before
    assert _git(checkout, "status", "--porcelain") == status_before


def test_adopt_errors_and_findings_without_writes(project, capsys):
    unregistered = project / "unknown-repo"
    _checkout(unregistered, repo="acme/unknown")
    assert cli.main([
        "project", "adopt", "--checkout", str(unregistered), "--orch", "orch.yml", "--state", "state",
    ]) == 2
    assert "unregistered" in capsys.readouterr().err
    assert not PROGRESS.exists()

    shop = project / "shop-web"
    _checkout(shop)
    Path("orch-no-ref.yml").write_text(ORCH.replace("    factory_ref: main\n", ""))
    assert cli.main([
        "project", "adopt", "--checkout", str(shop), "--orch", "orch-no-ref.yml", "--state", "state",
    ]) == 1
    assert "trusted_ref required" in capsys.readouterr().err
    assert not PROGRESS.exists()

    before_status = _git(shop, "status", "--porcelain")
    assert cli.main([
        "project", "adopt", "--checkout", str(shop), "--orch", "orch.yml", "--state", str(shop / "state"),
    ]) == 2
    assert "checkout" in capsys.readouterr().err
    assert not (shop / "state").exists()
    assert _git(shop, "status", "--porcelain") == before_status

    other_branch = project / "missing-ref"
    _checkout(other_branch, branch="develop")
    assert cli.main([
        "project", "adopt", "--checkout", str(other_branch), "--orch", "orch.yml", "--state", "state",
    ]) == 2
    assert "factory_ref" in capsys.readouterr().err
    assert not PROGRESS.exists()

    Path("loop.yml").write_text("repos: &loop [*loop]\n")
    assert cli.main([
        "project", "adopt", "--checkout", str(shop), "--manifest", "loop.yml",
        "--orch", "orch.yml", "--state", "state",
    ]) == 1
    assert "invalid YAML" in capsys.readouterr().err
    assert not PROGRESS.exists()

    assert cli.main([
        "project", "adopt", "--checkout", str(shop), "--orch", "orch.yml",
        "--state", "state", "--as-of", "20261214",
    ]) == 2
    assert "--as-of" in capsys.readouterr().err
    assert not PROGRESS.exists()


def test_plan_errors_and_drift_preserve_progress(project, capsys):
    assert cli.main(["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python"]) == 2
    assert "progress.json" in capsys.readouterr().err

    assert cli.main(INIT) == 0
    capsys.readouterr()
    before = PROGRESS.read_bytes()

    assert cli.main(["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "web"]) == 2
    assert "verification.profile" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == before

    shop = project / "shop-web"
    _checkout(shop)
    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--checkout", str(shop),
    ]) == 2
    assert "creation" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == before

    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python", "--mode", "adopt",
    ]) == 2
    assert "adoption" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == before

    Path("orch.yml").write_text(ORCH.replace("alice", "bob"))
    assert cli.main(["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python"]) == 1
    assert "review.owners[0] untrusted-owner" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == before

    in_checkout = shop / "state"
    in_checkout.mkdir()
    (in_checkout / "progress.json").write_bytes(before)
    Path("orch.yml").write_text(ORCH)
    assert cli.main([
        "project", "plan", "--state", str(in_checkout), "--orch", "orch.yml",
        "--profile", "python", "--mode", "adopt", "--checkout", str(shop),
    ]) == 2
    assert "checkout" in capsys.readouterr().err
    assert (in_checkout / "progress.json").read_bytes() == before


def _ready_progress(manifest_text: str = MANIFEST):
    Path("manifest.yml").write_text(manifest_text)
    assert cli.main(INIT) == 0
    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--visibility", "private", "--create-owner", "acme", "--features-dir", "features",
    ]) == 0
    progress = _load_progress(Path("state"))
    config = common._runtime_config(Path("orch.yml"))
    trusted = _trusted(config, Path("features"))
    result = validate_manifest(progress["manifest"]["data"], trusted)
    assert result.manifest is not None, result.findings
    return progress, result.manifest, trusted


def _tree_snapshot(root: Path) -> dict[Path, tuple[bytes | None, int, int]]:
    return {
        p.relative_to(root): (p.read_bytes() if p.is_file() else None, p.stat().st_mode, p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }


def test_recorded_plan_reloads_equal_to_preview(project):
    assert cli.main(INIT) == 0
    unplanned = _load_progress(Path("state"))
    with pytest.raises(ValueError, match="run orch project plan first"):
        _recorded_plan(unplanned)

    progress, manifest, trusted = _ready_progress()
    plan, request = _recorded_plan(progress)

    assert request == ProvisionRequest(CREATE, "python", "private", frozenset({"acme"}))
    assert plan == preview(manifest, trusted, request)
    assert plan.ready

    result = apply_plan(
        plan, manifest, trusted, request, ProvisionApproval("alice", plan.digest), LocalTracker(project / "rehearsal"),
    )
    assert result.repo_id.startswith("local-")

    for malformed in (
        {"plan": "not-a-dict"},
        {"plan": {"request": {}, "plan": {}}},
        {"plan": {**progress["plan"], "request": {**progress["plan"]["request"], "create_owners": "acme"}}},
        {"plan": {**progress["plan"], "plan": {**progress["plan"]["plan"], "extra": 1}}},
    ):
        with pytest.raises(ValueError, match="run orch project plan first"):
            _recorded_plan(malformed)


def test_local_tracker_rehearses_create_idempotently(project):
    progress, manifest, trusted = _ready_progress(MANIFEST + "intake: {label: factory:ready}\n")
    plan, request = _recorded_plan(progress)
    approval = ProvisionApproval("alice", plan.digest)
    rehearsal = project / "rehearsal"

    first = apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))

    assert first.repo_id.startswith("local-")
    assert first.labels == ("factory:ready",)

    repo_root = rehearsal / "acme" / "book-vote"
    branch_root = repo_root / "branches" / "main"
    rendered = render_profile(manifest, request.profile, plan.repo)
    for item in rendered:
        disk = branch_root / item.path
        assert disk.is_file()
        assert disk.read_bytes() == item.text.encode()
        mode = stat.S_IMODE(disk.stat().st_mode)
        if item.executable:
            assert mode & 0o111
        else:
            assert not (mode & 0o111)
    assert stat.S_IMODE((branch_root / "scripts/setup.sh").stat().st_mode) & 0o111
    assert not (stat.S_IMODE((branch_root / "factory.md").stat().st_mode) & 0o111)

    repo_meta = json.loads((repo_root / "repo.json").read_text())
    assert repo_meta["repo_id"] == first.repo_id
    assert repo_meta["marker"] == {"project_id": manifest.project_id, "plan_digest": plan.digest}
    assert json.loads((repo_root / "labels.json").read_text()) == ["factory:ready"]
    assert json.loads((repo_root / "registration.json").read_text()) == json.loads(
        json.dumps(asdict(first.registration))
    )
    assert LocalTracker(rehearsal).get_staged_registration(plan.repo) == first.registration

    factory_md = branch_root / "factory.md"
    before_bytes = factory_md.read_bytes()
    before_mode = factory_md.stat().st_mode
    assert LocalTracker(rehearsal).create_file(plan.repo, plan.branch, "factory.md", b"tampered", True) is False
    assert factory_md.read_bytes() == before_bytes
    assert factory_md.stat().st_mode == before_mode

    before = _tree_snapshot(rehearsal)
    second = apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))
    assert second == first
    assert _tree_snapshot(rehearsal) == before


def test_local_tracker_halts_on_foreign_state(project):
    progress, manifest, trusted = _ready_progress(MANIFEST + "intake: {label: factory:ready}\n")
    plan, request = _recorded_plan(progress)
    approval = ProvisionApproval("alice", plan.digest)

    unmarked = project / "rehearsal-unmarked"
    repo_json = unmarked / "acme" / "book-vote" / "repo.json"
    repo_json.parent.mkdir(parents=True)
    seed = json.dumps({"repo": "acme/book-vote", "repo_id": "local-foreign", "visibility": "private", "marker": None})
    repo_json.write_text(seed)
    with pytest.raises(ProvisionHaltError) as exc:
        apply_plan(plan, manifest, trusted, request, approval, LocalTracker(unmarked))
    assert exc.value.code == "repository-exists"
    assert repo_json.read_text() == seed
    assert not (repo_json.parent / "branches").exists()

    rehearsal = project / "rehearsal-foreign"
    apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))
    foreign = rehearsal / "acme" / "book-vote" / "branches" / "main" / "owner-notes.md"
    foreign.write_bytes(b"foreign content")
    with pytest.raises(ProvisionHaltError) as exc:
        apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))
    assert exc.value.code == "unowned-file"
    assert foreign.read_bytes() == b"foreign content"

    escape_root = project / "rehearsal-escape"
    tracker = LocalTracker(escape_root)
    with pytest.raises(ValueError):
        tracker.create_file(plan.repo, "main", "../../escape", b"bad", False)
    with pytest.raises(ValueError):
        tracker.create_file(plan.repo, "main", "../../../../escape", b"bad", False)
    with pytest.raises(ValueError):
        tracker.get_repo("../x")
    assert not escape_root.exists()
    assert not (project / "escape").exists()

    outside = project / "outside"
    outside.mkdir()
    symlink_branch = rehearsal / "acme" / "book-vote" / "branches" / "main" / "escape-link"
    symlink_branch.symlink_to(outside)
    with pytest.raises(ValueError):
        LocalTracker(rehearsal).list_files(plan.repo, "main")
    with pytest.raises(ValueError):
        LocalTracker(rehearsal).create_file(plan.repo, "main", "escape-link/pwn.txt", b"x", False)
    assert not (outside / "pwn.txt").exists()


def test_local_tracker_refuses_existing_repo_without_metadata(project):
    progress, manifest, trusted = _ready_progress(MANIFEST + "intake: {label: factory:ready}\n")
    plan, request = _recorded_plan(progress)
    approval = ProvisionApproval("alice", plan.digest)

    rehearsal = project / "rehearsal-missing-meta"
    apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))
    repo_json = rehearsal / "acme" / "book-vote" / "repo.json"
    repo_json.unlink()
    before = _tree_snapshot(rehearsal)

    with pytest.raises(ProvisionHaltError) as exc:
        apply_plan(plan, manifest, trusted, request, approval, LocalTracker(rehearsal))
    assert exc.value.code == "repository-exists"
    assert not repo_json.exists()
    assert _tree_snapshot(rehearsal) == before

    public_request = ProvisionRequest(CREATE, "python", "public", frozenset({"acme"}))
    public_plan = preview(manifest, trusted, public_request)
    assert public_plan.ready
    with pytest.raises(ProvisionHaltError) as exc:
        apply_plan(
            public_plan,
            manifest,
            trusted,
            public_request,
            ProvisionApproval("alice", public_plan.digest),
            LocalTracker(rehearsal),
        )
    assert exc.value.code == "repository-exists"
    assert not repo_json.exists()
    assert _tree_snapshot(rehearsal) == before

    with pytest.raises(ProvisionHaltError) as exc:
        LocalTracker(rehearsal).create_repo(plan.repo, "private", ProvisionMarker(manifest.project_id, plan.digest))
    assert exc.value.code == "repository-exists"
    assert not repo_json.exists()
    assert _tree_snapshot(rehearsal) == before

    for label, setup in (
        (
            "populated",
            lambda d: (
                (d / "branches" / "main").mkdir(parents=True),
                (d / "branches" / "main" / "README.md").write_bytes(b"hi"),
            ),
        ),
        ("empty-dir", lambda d: d.mkdir(parents=True)),
        ("file-collision", lambda d: (d.parent.mkdir(parents=True, exist_ok=True), d.write_bytes(b"not a dir"))),
    ):
        root = project / f"rehearsal-{label}"
        repo_dir = root / "acme" / "book-vote"
        setup(repo_dir)
        snap = _tree_snapshot(root)
        with pytest.raises(ProvisionHaltError, match="repository-exists"):
            apply_plan(plan, manifest, trusted, request, approval, LocalTracker(root))
        assert _tree_snapshot(root) == snap
        with pytest.raises(ProvisionHaltError, match="repository-exists"):
            LocalTracker(root).create_repo(plan.repo, "private", ProvisionMarker(manifest.project_id, plan.digest))
        assert _tree_snapshot(root) == snap

    sibling = project / "rehearsal-sibling"
    (sibling / "acme" / "other-repo").mkdir(parents=True)
    result = apply_plan(plan, manifest, trusted, request, approval, LocalTracker(sibling))
    assert result.repo_id.startswith("local-")


INTAKE_MANIFEST = MANIFEST + "intake: {label: factory:ready}\n"


def _apply_args(digest: str, *extra: str) -> list[str]:
    return [
        "project", "apply", "--state", "state", "--orch", "orch.yml", "--features-dir", "features",
        "--approver", "alice", "--digest", digest, *extra,
    ]


def test_apply_without_rehearse_refuses_live_provisioning(project, capsys):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    capsys.readouterr()
    before = snapshot(project)
    assert cli.main(_apply_args(progress["plan"]["digest"])) == 2
    assert "--rehearse" in capsys.readouterr().err
    assert snapshot(project) == before

    assert cli.main([
        "project", "apply", "--state", "missing-state", "--orch", "missing.yml",
        "--approver", "alice", "--digest", "x",
    ]) == 2
    assert "live provisioning is not available" in capsys.readouterr().err
    assert snapshot(project) == before


def test_apply_refuses_without_matching_approved_plan(project, capsys):
    rehearsal = project / "rehearsal"
    assert cli.main(INIT) == 0
    capsys.readouterr()
    assert cli.main(_apply_args("x", "--rehearse", "rehearsal")) == 2
    assert "run orch project plan first" in capsys.readouterr().err
    assert not rehearsal.exists()

    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    digest = progress["plan"]["digest"]
    saved = PROGRESS.read_bytes()
    capsys.readouterr()

    def refused(args, code, message, *, progress_bytes=saved):
        assert cli.main(args) == code
        assert message in capsys.readouterr().err
        assert PROGRESS.read_bytes() == progress_bytes
        assert not rehearsal.exists()

    refused(_apply_args("0" * 64, "--rehearse", "rehearsal"), 1, "halted: unapproved")
    bob = _apply_args(digest, "--rehearse", "rehearsal")
    bob[bob.index("alice")] = "bob"
    refused(bob, 1, "halted: unapproved")
    refused(_apply_args(digest, "--rehearse", "state/.."), 2, "rehearsal directory")

    Path("orch.yml").write_text(ORCH.replace("[alice]", "[alice, bob]"))
    refused(_apply_args(digest, "--rehearse", "rehearsal"), 1, "halted: stale-plan")
    Path("orch.yml").write_text(ORCH.replace("alice", "bob"))
    refused(_apply_args(digest, "--rehearse", "rehearsal"), 1, "review.owners[0] untrusted-owner")
    Path("orch.yml").write_text(ORCH)

    for tampered in (
        {**progress, "plan": {**progress["plan"], "digest": "0" * 64}},
        {**progress, "plan": {**progress["plan"], "manifest_sha256": "0" * 64}},
    ):
        PROGRESS.write_text(json.dumps(tampered))
        refused(_apply_args(digest, "--rehearse", "rehearsal"), 1, "halted: stale-plan",
                progress_bytes=PROGRESS.read_bytes())
    for mode, halt in (("adopt", "stale-plan"), ("unknown", "unsupported-mode")):
        progress["plan"]["plan"]["mode"] = mode
        PROGRESS.write_text(json.dumps(progress))
        refused(_apply_args(digest, "--rehearse", "rehearsal"), 1, f"halted: {halt}",
                progress_bytes=PROGRESS.read_bytes())

    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--features-dir", "features",
    ]) == 0
    blocked = json.loads(PROGRESS.read_text())["plan"]["digest"]
    capsys.readouterr()
    refused(_apply_args(blocked, "--rehearse", "rehearsal"), 1, "halted: blocked",
            progress_bytes=PROGRESS.read_bytes())


ADOPT = [
    "project", "adopt", "--checkout", "shop-web", "--manifest", "manifest.yml", "--orch", "orch.yml",
    "--state", "state", "--as-of", "2026-12-14",
]
BASE_ADOPT_PLAN = [
    "project", "plan", "--mode", "adopt", "--state", "state", "--orch", "orch.yml",
    "--profile", "python",
]
ADOPT_PLAN = [*BASE_ADOPT_PLAN, "--visibility", "private"]


def _adopt_apply(digest, approver="ALICE", state="state"):
    return [
        "project", "apply", "--state", state, "--orch", "orch.yml", "--rehearse", "rehearsal",
        "--approver", approver, "--digest", digest,
    ]


def test_adopt_apply_names_remaining_operator_steps(project, capsys):
    checkout = project / "shop-web"
    revision = _checkout(checkout)
    settings = Path("orch.yml").read_bytes()
    Path("manifest.yml").write_text(ADOPT_MANIFEST)
    assert cli.main(ADOPT) == 0
    assert cli.main(ADOPT_PLAN) == 0
    progress = json.loads(PROGRESS.read_text())
    plan, _ = _recorded_plan(progress)
    assert [op.kind for op in plan.operations] == ["open-pull-request", "ensure-label"]
    remaining = [f"{op.kind}: {op.target}" for op in plan.operations]
    args = _adopt_apply(plan.digest)
    capsys.readouterr()

    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("Adopt apply for acme/shop-web (main)")
    assert output.out.splitlines()[1:] == [
        "Host-only tasks:", *(f"- {task}" for task in plan.host_tasks),
        "remaining:", *(f"- {step}" for step in remaining),
    ]
    saved = PROGRESS.read_bytes()
    state = _tree_snapshot(PROGRESS.parent)
    assert cli.main([*args, "--json"]) == 1
    record = json.loads(capsys.readouterr().out)
    assert _tree_snapshot(PROGRESS.parent) == state
    assert json.loads(saved) == {**progress, "approval": {"approver": "ALICE", "digest": plan.digest}, "apply": record}
    assert record["mode"] == "adopt" and record["revision"] == revision
    assert record["halt"] is None and record["remaining"] == remaining
    assert record["host_tasks"] == list(plan.host_tasks)

    assert cli.main(ADOPT) == 0
    assert capsys.readouterr().err == "Reusing recorded plan, approval, apply\n"
    assert PROGRESS.read_bytes() == saved
    assert cli.main(ADOPT_PLAN) == 0
    assert capsys.readouterr().err == f"Reusing recorded plan {plan.digest[:12]}, approval, apply\n"
    assert PROGRESS.read_bytes() == saved
    assert Path("orch.yml").read_bytes() == settings
    assert _git(checkout, "rev-parse", "HEAD") == revision
    assert _git(checkout, "status", "--porcelain") == ""
    assert not Path("rehearsal").exists()


def _check_planned_checkout(capsys, discovery, target, repo, *select):
    revision = _git(target, "rev-parse", "HEAD")
    settings = Path("orch.yml").read_bytes()
    assert cli.main(discovery) == 0
    assert cli.main([*ADOPT_PLAN, *select, "--checkout", f"{target.name}/docs"]) == 0
    plan, _ = _recorded_plan(_load_progress(PROGRESS.parent))
    assert plan.ready
    capsys.readouterr()

    assert cli.main(_adopt_apply(plan.digest)) == 1
    assert capsys.readouterr().err == ""
    saved = PROGRESS.read_bytes()
    progress = json.loads(saved)
    assert progress["plan"]["checkout"] == str(target.resolve())
    assert progress["apply"]["repo"] == repo
    assert progress["apply"]["revision"] == revision
    assert progress["apply"]["remaining"] == [f"{op.kind}: {op.target}" for op in plan.operations]
    assert cli.main(discovery) == 0
    assert PROGRESS.read_bytes() == saved
    assert Path("orch.yml").read_bytes() == settings
    assert not Path("rehearsal").exists()
    return plan


def test_adopt_apply_uses_planned_checkout_for_second_repo(project, capsys):
    repo = "acme/shop-api"
    config = yaml.safe_load(ORCH)
    config["projects"].append({**config["projects"][0], "repo": repo})
    Path("orch.yml").write_text(yaml.safe_dump(config))
    manifest = yaml.safe_load(ADOPT_MANIFEST)
    manifest["repos"].append({"repo": repo, "base": "main"})
    Path("manifest.yml").write_text(yaml.safe_dump(manifest))
    _checkout(project / "shop-web")
    target = project / "shop-api"
    _checkout(target, repo)
    (target / "skills/verify-shop/features/api.md").write_text("# API\n")
    _git(target, "add", ".")
    _git(target, "commit", "-qm", "API journey")

    _check_planned_checkout(capsys, ADOPT, target, repo, "--repo", repo)


def test_adopt_apply_uses_planned_checkout_after_init(project, capsys):
    Path("manifest.yml").write_text(INTAKE_MANIFEST)
    target = project / "book-vote"
    _checkout(target, "acme/book-vote")

    plan = _check_planned_checkout(capsys, BASE_INIT, target, "acme/book-vote")
    assert plan.operations[-1].kind == "register-project"


@pytest.mark.parametrize("command", ["apply", "adopt"])
def test_adopt_rejects_drift_in_planned_checkout(project, capsys, command):
    _checkout(project / "shop-web")
    alternate = shutil.copytree(project / "shop-web", project / "alternate")
    Path("manifest.yml").write_text(ADOPT_MANIFEST)
    assert cli.main(ADOPT) == 0
    assert cli.main([*ADOPT_PLAN, "--checkout", "alternate"]) == 0
    saved = PROGRESS.read_bytes()
    _git(alternate, "commit", "--allow-empty", "-qm", "advance alternate only")
    capsys.readouterr()

    if command == "apply":
        assert cli.main(_adopt_apply(json.loads(saved)["plan"]["digest"])) == 1
        assert "halted: stale-plan" in capsys.readouterr().err
        assert PROGRESS.read_bytes() == saved
    else:
        assert cli.main(ADOPT) == 0
        assert "plan" not in _load_progress(PROGRESS.parent)


def test_adopt_apply_refuses_changed_or_unapproved_plan(project, capsys):
    checkout = project / "shop-web"
    _checkout(checkout)
    Path("manifest.yml").write_text(ADOPT_MANIFEST)
    assert cli.main(ADOPT) == 0

    def refused(args, message, code=1, path=PROGRESS):
        before = path.read_bytes()
        capsys.readouterr()
        assert cli.main(args) == code
        assert message in capsys.readouterr().err
        assert path.read_bytes() == before
        assert not Path("rehearsal").exists()

    assert cli.main(BASE_ADOPT_PLAN) == 0
    refused(_adopt_apply(json.loads(PROGRESS.read_text())["plan"]["digest"]), "halted: blocked")
    assert cli.main(ADOPT_PLAN) == 0
    saved = PROGRESS.read_bytes()
    progress = json.loads(saved)
    digest = progress["plan"]["digest"]
    refused(_adopt_apply("0" * 64), "halted: unapproved")
    refused(_adopt_apply(digest, "bob"), "halted: unapproved")
    inside = checkout / "progress.json"
    inside.write_bytes(saved)
    refused(_adopt_apply(digest, state="shop-web"), "would write into the checkout", 2, inside)

    legacy = json.loads(saved)
    del legacy["plan"]["checkout"]
    for original, stage in ((progress, "plan"), (legacy, "discovery")):
        for checkout_path, message, code in (
            ("", "halted: stale-plan", 1), ("missing", "checkout directory not found", 2),
        ):
            changed = {**original, stage: {**original[stage], "checkout": checkout_path}}
            PROGRESS.write_text(json.dumps(changed))
            refused(_adopt_apply(digest), message, code)

    PROGRESS.write_text(json.dumps(legacy))
    assert cli.main(_adopt_apply(digest)) == 1
    assert _load_progress(PROGRESS.parent)["apply"]["revision"] == progress["discovery"]["revision"]

    progress["plan"]["plan"]["operations"].clear()
    PROGRESS.write_text(json.dumps(progress))
    refused(_adopt_apply(digest), "halted: plan-mismatch")
    PROGRESS.write_bytes(saved)
    _git(checkout, "commit", "--allow-empty", "-qm", "advance main")
    refused(_adopt_apply(digest), "halted: stale-plan")


def test_adopt_apply_with_no_operations(project, capsys):
    checkout = project / "shop-web"
    _checkout(checkout)
    Path("manifest.yml").write_text(ADOPT_MANIFEST.replace("intake: {label: factory:ready}\n", ""))
    assert cli.main(ADOPT) == 0
    assert cli.main(ADOPT_PLAN) == 0
    plan, _ = _recorded_plan(json.loads(PROGRESS.read_text()))
    for item in plan.files:
        target = checkout / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("existing project content\n")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-qm", "existing profile files")
    assert cli.main(ADOPT_PLAN) == 0
    plan, _ = _recorded_plan(json.loads(PROGRESS.read_text()))
    assert not plan.operations
    capsys.readouterr()
    assert cli.main(_adopt_apply(plan.digest)) == 0
    assert capsys.readouterr().out.endswith("remaining: none\n")
    assert json.loads(PROGRESS.read_text())["apply"]["remaining"] == []
    assert not Path("rehearsal").exists()


def test_apply_rehearses_create_into_local_directory(project, capsys):
    progress, manifest, _ = _ready_progress(INTAKE_MANIFEST)
    digest = progress["plan"]["digest"]
    capsys.readouterr()
    inputs = {name: Path(name).read_bytes() for name in ("orch.yml", "manifest.yml")}
    args = _apply_args(digest, "--rehearse", "rehearsal", "--json")
    args[args.index("alice")] = "ALICE"

    assert cli.main(args) == 0
    record = json.loads(capsys.readouterr().out)
    saved = json.loads(PROGRESS.read_text())
    assert saved == {**progress, "approval": {"approver": "ALICE", "digest": digest}, "apply": record}
    repo_root = project / "rehearsal" / "acme" / "book-vote"
    branch_root = repo_root / "branches" / "main"
    rendered = render_profile(manifest, "python", "acme/book-vote")
    assert record["seeded"] == [item.path for item in rendered]
    assert record["rehearse"] == str(project / "rehearsal")
    assert record["labels"] == ["factory:ready"]
    for item in rendered:
        assert (branch_root / item.path).read_bytes() == item.text.encode()
    assert stat.S_IMODE((branch_root / "scripts/setup.sh").stat().st_mode) & 0o111
    repo_meta = json.loads((repo_root / "repo.json").read_text())
    assert repo_meta["repo_id"] == record["repo_id"]
    assert repo_meta["marker"]["plan_digest"] == digest
    assert json.loads((repo_root / "labels.json").read_text()) == ["factory:ready"]
    assert {name: Path(name).read_bytes() for name in inputs} == inputs

    tree = _tree_snapshot(project / "rehearsal")
    assert cli.main(_apply_args(digest, "--rehearse", "rehearsal")) == 0
    assert "Rehearsed acme/book-vote" in capsys.readouterr().out
    assert _tree_snapshot(project / "rehearsal") == tree

    applied = PROGRESS.read_bytes()
    (branch_root / "owner-notes.md").write_bytes(b"foreign")
    assert cli.main(_apply_args(digest, "--rehearse", "rehearsal")) == 1
    assert "halted: unowned-file" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == applied

    assert cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--visibility", "private", "--create-owner", "acme", "--features-dir", "features",
    ]) == 0
    assert PROGRESS.read_bytes() == applied


def test_partial_create_apply_names_remaining_and_resumes(project, capsys, monkeypatch):
    progress, manifest, _ = _ready_progress(INTAKE_MANIFEST)
    plan, request = _recorded_plan(progress)
    files = render_profile(manifest, request.profile, plan.repo)
    args = _apply_args(plan.digest, "--rehearse", "rehearsal")
    root = project / "rehearsal" / plan.repo
    branch = root / "branches" / plan.branch
    first = branch / files[0].path
    settings = Path("orch.yml").read_bytes()
    capsys.readouterr()

    class Interrupted(LocalTracker):
        def create_file(self, repo, branch, path, content, executable):
            if path == files[1].path:
                raise OSError("quota exceeded")
            return super().create_file(repo, branch, path, content, executable)

    def saved_apply():
        saved = json.loads(PROGRESS.read_text())
        assert Path("orch.yml").read_bytes() == settings
        assert saved.pop("approval") == {"approver": "alice", "digest": plan.digest}
        record = saved.pop("apply")
        assert saved == progress
        assert record["digest"] == plan.digest
        assert record["host_tasks"] == list(plan.host_tasks)
        return record

    with monkeypatch.context() as patch:
        patch.setattr(project_commands, "LocalTracker", Interrupted)
        assert cli.main(args) == 1
    output = capsys.readouterr()
    assert "halted: tracker-error: quota exceeded" in output.err
    remaining = [
        *(f"seed-file {item.path}" for item in files[1:]),
        "ensure-label factory:ready",
        "stage-registration acme/book-vote",
    ]
    assert output.out.splitlines()[1:] == [
        "Host-only tasks:", *(f"- {task}" for task in plan.host_tasks),
        "remaining:", *(f"- {step}" for step in remaining),
    ]
    partial = saved_apply()
    assert partial["halt"] == "tracker-error"
    assert partial["remaining"] == remaining
    assert first.read_bytes() == files[0].text.encode()
    seeded_at = first.stat().st_mtime_ns

    registration = root / "registration.json"
    registration.write_text(json.dumps({
        "repo": plan.repo, "project_id": manifest.project_id, "plan_digest": plan.digest, "changes": [],
    }))
    assert cli.main([*args, "--json"]) == 1
    output = capsys.readouterr()
    assert "halted: registration-mismatch" in output.err
    assert json.loads(output.out) == saved_apply() == {
        **partial, "halt": "registration-mismatch", "remaining": ["stage-registration acme/book-vote"],
    }
    registration.unlink()

    assert cli.main(args) == 0
    assert capsys.readouterr().out.endswith("remaining: none\n")
    complete = saved_apply()
    assert complete["remaining"] == [] and complete["halt"] is None
    assert json.loads(registration.read_text()) == complete["registration"]
    assert json.loads((root / "labels.json").read_text()) == ["factory:ready"]
    assert snapshot(branch) == {Path(item.path): item.text.encode() for item in files}
    assert first.stat().st_mtime_ns == seeded_at

    before = _tree_snapshot(project)
    trackers = []
    counting = project_commands._CountingTracker

    def capture(inner):
        trackers.append(counting(inner))
        return trackers[-1]

    monkeypatch.setattr(project_commands, "_CountingTracker", capture)
    assert cli.main(args) == 0
    assert capsys.readouterr().out.endswith("remaining: none\n")
    assert [tracker.writes for tracker in trackers] == [0]
    assert _tree_snapshot(project) == before


@pytest.mark.parametrize("executable", [True, False])
def test_apply_checks_disk_after_first_write_raises(project, capsys, monkeypatch, executable):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    args = _apply_args(progress["plan"]["digest"], "--rehearse", "rehearsal", "--json")
    assert cli.main(args) == 0
    (project / "rehearsal/acme/book-vote/branches/main/scripts/setup.sh").unlink()
    capsys.readouterr()

    class Interrupted(LocalTracker):
        def create_file(self, repo, branch, path, content, mode):
            super().create_file(repo, branch, path, content, executable)
            raise ValueError("interrupted")

    monkeypatch.setattr(project_commands, "LocalTracker", Interrupted)
    assert cli.main(args) == 1
    record = json.loads(capsys.readouterr().out)
    assert record == json.loads(PROGRESS.read_text())["apply"]
    assert record["halt"] == "tracker-error"
    assert record["remaining"] == ([] if executable else ["seed-file scripts/setup.sh"])


@pytest.mark.parametrize("missing_file", [False, True])
def test_apply_does_not_record_unreadable_remainder(project, capsys, missing_file):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    args = _apply_args(progress["plan"]["digest"], "--rehearse", "rehearsal")
    assert cli.main(args) == 0
    before = PROGRESS.read_bytes()
    root = project / "rehearsal/acme/book-vote"
    (root / "labels.json").write_text("null")
    capsys.readouterr()
    if missing_file:
        (root / "branches/main/scripts/setup.sh").unlink()
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert "expected a JSON list of labels" in output.err
    assert not output.out
    assert PROGRESS.read_bytes() == before


def test_apply_serializes_rehearsal_against_replanning(project, capsys, monkeypatch):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    digest = progress["plan"]["digest"]
    real_apply = project_commands.apply_plan
    replan_codes: list[int] = []
    replan = threading.Thread(target=lambda: replan_codes.append(cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--visibility", "public", "--create-owner", "acme", "--features-dir", "features",
    ])))
    blocked: list[bool] = []

    def replan_midway(*args):
        replan.start()
        replan.join(timeout=0.5)
        blocked.append(replan.is_alive())
        return real_apply(*args)

    monkeypatch.setattr(project_commands, "apply_plan", replan_midway)
    capsys.readouterr()
    code = cli.main(_apply_args(digest, "--rehearse", "rehearsal"))
    replan.join(timeout=10)
    assert blocked == [True]
    assert code == 0
    assert replan_codes == [2]
    assert "changed while planning" in capsys.readouterr().err
    saved = json.loads(PROGRESS.read_text())
    assert saved["plan"]["digest"] == digest
    assert saved["apply"]["digest"] == digest
    marker = json.loads((project / "rehearsal" / "acme" / "book-vote" / "repo.json").read_text())["marker"]
    assert marker["plan_digest"] == digest


def test_concurrent_plan_fails_only_when_apply_changed_progress(project, capsys, monkeypatch):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    digest = progress["plan"]["digest"]
    assert cli.main(_apply_args(digest, "--rehearse", "rehearsal")) == 0
    real_apply = project_commands.apply_plan
    replan_codes: list[int] = []
    replan = threading.Thread(target=lambda: replan_codes.append(cli.main([
        "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
        "--visibility", "public", "--create-owner", "acme", "--features-dir", "features",
    ])))
    blocked: list[bool] = []

    def replan_midway(*args):
        replan.start()
        replan.join(timeout=0.5)
        blocked.append(replan.is_alive())
        return real_apply(*args)

    monkeypatch.setattr(project_commands, "apply_plan", replan_midway)
    capsys.readouterr()
    assert cli.main(_apply_args(digest, "--rehearse", "rehearsal")) == 0
    replan.join(timeout=10)
    assert blocked == [True]
    assert replan_codes == [0]
    saved = json.loads(PROGRESS.read_text())
    assert saved["plan"]["digest"] != digest
    assert "approval" not in saved and "apply" not in saved
    usage = " ".join(cli.USAGE.split())
    assert "a concurrent plan waits for it and then fails if apply changed DIR/progress.json" in usage
    assert "After a partial failure, apply records the halt, host-only tasks and exact remaining steps" in usage
    assert "repeating an unchanged apply makes no writes" in usage


def test_apply_halts_on_pinned_id_before_creating_rehearsal_repo(project, capsys):
    pinned = INTAKE_MANIFEST.replace("base: main}", "base: main, repo_id: '12345'}")
    progress, _, _ = _ready_progress(pinned)
    saved = PROGRESS.read_bytes()
    capsys.readouterr()
    assert cli.main(_apply_args(progress["plan"]["digest"], "--rehearse", "rehearsal")) == 1
    assert "halted: identity-mismatch" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == saved
    assert not (project / "rehearsal" / "acme").exists()

    unpinned, _, _ = _ready_progress(INTAKE_MANIFEST)
    capsys.readouterr()
    assert cli.main(_apply_args(unpinned["plan"]["digest"], "--rehearse", "rehearsal")) == 0
    assert "approval" in json.loads(PROGRESS.read_text())


HEAD = "a" * 40
QA_RUN = {
    "link": "https://github.com/acme/book-vote/pull/1#qa",
    "source": "dispatched",
    "result": "PASS",
    "configured_lane": True,
    "live_scenarios": True,
    "evidence_stored": True,
}
PROOFS = [
    {"check": check, "ok": True, "link": f"https://ci.example/{check}"}
    for check in ("config", "installation", "build", "checks", "evidence", "isolation")
]
PILOT_RUN = {
    "repo": "acme/book-vote",
    "ticket": {"issue": "acme/book-vote#1", "pr": "acme/book-vote#2"},
    "head": HEAD,
    "ci": {"head": HEAD, "conclusion": "success", "link": "https://ci.example/run"},
    "qa": [{"head": HEAD, "run": QA_RUN}],
    "evidence": [{"head": HEAD, "link": "https://evidence.example/1"}],
    "merge": {"head": HEAD, "merged": True, "link": "https://github.com/acme/book-vote/pull/2"},
    "files": ["lib/dashboard.py"],
}
COMPLETE = {
    "proofs": PROOFS,
    "qa_runs": [QA_RUN],
    "pilot": {
        "approval": {"approver": "alice", "project_id": "book-vote", "repo": "acme/book-vote"},
        "run": PILOT_RUN,
    },
}
ASSESSMENT = ["--state", "state", "--orch", "orch.yml", "--evidence", "evidence.yml"]
DOCTOR = ["project", "doctor", *ASSESSMENT]
ACTIVATE = ["project", "activate", *ASSESSMENT]


def _doctor(capsys, evidence, *extra):
    Path("evidence.yml").write_text(evidence if isinstance(evidence, str) else yaml.safe_dump(evidence))
    before = _tree_snapshot(Path("."))
    code = cli.main([*DOCTOR, *extra])
    assert _tree_snapshot(Path(".")) == before
    out, err = capsys.readouterr()
    return code, out, err


def test_doctor_reports_readiness_remedies_and_pilot_repairs(project, capsys):
    assert cli.main(INIT) == 0
    Path("factory.md").write_bytes((common.ROOT / "factory.md").read_bytes())
    capsys.readouterr()

    incomplete = {
        **COMPLETE,
        "proofs": [p for p in PROOFS if p["check"] != "build"],
        "pilot": {**COMPLETE["pilot"], "run": {**PILOT_RUN, "ci": {**PILOT_RUN["ci"], "conclusion": "failure"}}},
    }
    code, out, _ = _doctor(capsys, incomplete, "--factory", "factory.md")
    assert code == 1
    assert "build: missing" in out
    assert "remedy: build the project in a fresh lane checkout" in out
    assert f"ci: failed - CI failed at {HEAD}" in out
    assert f"[pilot:book-vote:acme/book-vote:ci:{HEAD}]" in out
    assert "resume from ci" in out
    assert "recommend activation: no" in out
    assert out.rstrip().endswith("operator approval required")

    code, out, _ = _doctor(capsys, incomplete, "--factory", "factory.md", "--json")
    payload = json.loads(out)
    assert code == 1
    assert payload["ready"] is False
    assert payload["delivered"] is False
    assert payload["recommend_activation"] is False
    assert payload["operator_approval_required"] is True
    assert payload["remediation"][0][0] == "build"
    assert payload["repairs"][0]["key"] == f"pilot:book-vote:acme/book-vote:ci:{HEAD}"
    assert payload["resume_from"] == "ci"
    assert payload["factory_sha256"] == sha256(Path("factory.md").read_bytes()).hexdigest()
    assert payload["evidence_sha256"] == sha256(Path("evidence.yml").read_bytes()).hexdigest()

    code, out, _ = _doctor(capsys, COMPLETE, "--factory", "factory.md")
    assert code == 0
    assert "recommend activation: yes" in out
    assert "operator approval required" in out
    code, out, _ = _doctor(capsys, COMPLETE, "--factory", "factory.md", "--json")
    payload = json.loads(out)
    assert code == 0
    assert payload["recommend_activation"] is True
    assert payload["operator_approval_required"] is True
    assert {"name": "qa", "status": "verified"}.items() <= next(
        step for step in payload["pilot"]["steps"] if step["name"] == "qa"
    ).items()

    code, out, _ = _doctor(capsys, COMPLETE, "--json")
    qa_step = next(step for step in json.loads(out)["pilot"]["steps"] if step["name"] == "qa")
    assert code == 0
    assert (qa_step["status"], qa_step["detail"]) == ("inapplicable", "factory.md enables no QA for this repo")
    assert json.loads(out)["factory_sha256"] is None

    Path("bad.md").write_text("---\nnot_a_key: 1\n---\n")
    code, out, err = _doctor(capsys, COMPLETE, "--factory", "bad.md")
    assert (code, out) == (1, "")
    assert "bad.md: " in err
    code, _, err = _doctor(capsys, COMPLETE, "--factory", "absent.md")
    assert code == 2
    assert "absent.md" in err
    Path("evidence.yml").unlink()
    assert cli.main([*DOCTOR[:-1], "absent.yml"]) == 2


@pytest.mark.parametrize(
    ("evidence", "where"),
    [
        ({**COMPLETE, "qa_runs": [{**QA_RUN, "configured_lane": "true"}]}, "qa_runs[0].configured_lane"),
        ({**COMPLETE, "extra": 1}, "unknown key 'extra'"),
        ("proofs: []\nproofs: []\n", "duplicate key"),
        (
            {**COMPLETE, "pilot": {"approval": {**COMPLETE["pilot"]["approval"], "project_id": 7}}},
            "pilot.approval.project_id",
        ),
        (
            {**COMPLETE, "pilot": {"run": {**PILOT_RUN, "ci": {**PILOT_RUN["ci"], "conclusion": "ok"}}}},
            "pilot.run.ci.conclusion",
        ),
        (
            {**COMPLETE, "qa_runs": [{k: v for k, v in QA_RUN.items() if k != "source"}]},
            "qa_runs[0]: missing key 'source'",
        ),
        ({**COMPLETE, "proofs": "build"}, "proofs: expected a list"),
        ({**COMPLETE, "proofs": [{**PROOFS[0], "link": " "}]}, "proofs[0]: config proof needs a link"),
        ("- proofs\n", "evidence: expected a mapping"),
    ],
)
def test_doctor_rejects_malformed_evidence(project, capsys, evidence, where):
    assert cli.main(INIT) == 0
    capsys.readouterr()
    code, out, err = _doctor(capsys, evidence)
    assert (code, out) == (2, "")
    assert where in err


def test_activate_requires_authority_and_pilot_evidence(project, capsys):
    command = [*ACTIVATE, "--factory", "factory.md"]
    authorized = [*command, "--authorize", "--actor", "ALICE"]
    evidence = Path("evidence.yml")

    def refused(args, reason):
        before = _tree_snapshot(project)
        assert cli.main(args) == 1
        out, err = capsys.readouterr()
        assert err.strip() == reason
        assert _tree_snapshot(project) == before
        return out

    refused(command, "activation needs explicit --authorize")
    refused([*command, "--authorize"], "activation needs --actor LOGIN")
    assert cli.main(INIT) == 0
    capsys.readouterr()
    Path("factory.md").write_bytes((common.ROOT / "factory.md").read_bytes())
    evidence.write_text(yaml.safe_dump(COMPLETE))
    refused([*command, "--actor", "alice"], "activation needs explicit --authorize")
    refused([*command, "--authorize", "--actor", "mallory"], "mallory is not a trusted reviewer in orch.yml")

    def pilot_with(**changes):
        return {**COMPLETE["pilot"], "run": {**PILOT_RUN, **changes}}

    failed_build = [{**p, "ok": False} if p["check"] == "build" else p for p in PROOFS]
    for changes, detail in (
        ({"pilot": pilot_with(simulated=True)}, "a simulated run proves no delivered change"),
        ({"pilot": pilot_with(merge={**PILOT_RUN["merge"], "merged": False})}, "closed without merging"),
        ({"proofs": failed_build}, "build: failed"),
        ({"qa_runs": []}, "no QA run has been recorded"),
    ):
        evidence.write_text(yaml.safe_dump({**COMPLETE, **changes}))
        reason = "activation refused: readiness or pilot evidence incomplete"
        out = refused(authorized, reason)
        assert detail in out
        assert "recommend activation: no" in out
        assert cli.main([*DOCTOR, "--factory", "factory.md", "--json"]) == 1
        report = json.loads(capsys.readouterr().out)
        assert json.loads(refused([*authorized, "--json"], reason)) == report

    evidence.write_text(yaml.safe_dump(COMPLETE))
    before = snapshot(project)
    assert cli.main(authorized) == 0
    out, err = capsys.readouterr()
    assert not err
    assert "Activated book-vote by ALICE" in out
    assert f"Saved progress to {PROGRESS}" in out
    assert snapshot(project) == {**before, PROGRESS: PROGRESS.read_bytes()}
    progress = json.loads(PROGRESS.read_text())
    activation = progress.pop("activation")
    assert progress == json.loads(before[PROGRESS])
    assert activation == {
        "actor": "ALICE",
        "manifest_sha256": sha256(MANIFEST.encode()).hexdigest(),
        "plan_digest": None,
        "evidence_sha256": sha256(evidence.read_bytes()).hexdigest(),
        "factory_sha256": sha256(before[Path("factory.md")]).hexdigest(),
        "pilot_head": HEAD,
        "host_tasks": [
            "Register acme/book-vote in orch.yml on the factory host and reload the poller",
            "Promote qa.gate only through a reviewed factory.md change once the promotion bar is met "
            "(0/3 clean dispatched runs)",
        ],
    }
    assert all(task in out for task in activation["host_tasks"])


def test_activate_json_includes_recorded_plan(project, capsys):
    progress, _, _ = _ready_progress()
    capsys.readouterr()
    Path("evidence.yml").write_text(yaml.safe_dump(COMPLETE))
    assert cli.main([*ACTIVATE, "--authorize", "--actor", "alice", "--json"]) == 0
    activation = json.loads(capsys.readouterr().out)
    assert activation == json.loads(PROGRESS.read_text())["activation"]
    assert activation["factory_sha256"] is None
    assert activation["plan_digest"] == progress["plan"]["digest"]
    tasks = progress["plan"]["plan"]["host_tasks"]
    assert activation["host_tasks"][:len(tasks)] == tasks


def test_activate_preserves_concurrent_progress(project, capsys, monkeypatch):
    assert cli.main(INIT) == 0
    Path("evidence.yml").write_text(yaml.safe_dump(COMPLETE))
    concurrent = PROGRESS.read_text() + "\n"
    load_evidence = project_commands._load_evidence

    def update_during_assessment(path):
        PROGRESS.write_text(concurrent)
        return load_evidence(path)

    monkeypatch.setattr(project_commands, "_load_evidence", update_during_assessment)
    assert cli.main([*ACTIVATE, "--authorize", "--actor", "alice"]) == 2
    assert "changed while activating" in capsys.readouterr().err
    assert PROGRESS.read_text() == concurrent


PRIVATE_PLAN = [
    "project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python",
    "--visibility", "private", "--create-owner", "acme", "--features-dir", "features",
]


def test_repeated_init_and_plan_reuse_recorded_progress(project, capsys, monkeypatch):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    digest = progress["plan"]["digest"]
    assert cli.main(_apply_args(digest, "--rehearse", "rehearsal")) == 0
    applied = PROGRESS.read_bytes()
    inputs = {name: Path(name).read_bytes() for name in ("orch.yml", "manifest.yml")}
    tree = _tree_snapshot(project / "rehearsal")
    capsys.readouterr()

    assert cli.main(INIT) == 0
    assert capsys.readouterr().err == "Reusing recorded plan, approval, apply\n"
    assert PROGRESS.read_bytes() == applied
    assert cli.main(PRIVATE_PLAN) == 0
    assert capsys.readouterr().err == f"Reusing recorded plan {digest[:12]}, approval, apply\n"
    assert PROGRESS.read_bytes() == applied
    assert {name: Path(name).read_bytes() for name in inputs} == inputs
    assert _tree_snapshot(project / "rehearsal") == tree

    checkout = project / "shop-web"
    _checkout(checkout)
    Path("adopt.yml").write_text(ADOPT_MANIFEST)
    adopt = [
        "project", "adopt", "--checkout", str(checkout), "--manifest", "adopt.yml",
        "--orch", "orch.yml", "--state", "state", "--as-of", "2026-12-14",
    ]
    plan = ["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python", "--visibility", "private"]
    assert cli.main(adopt) == 0
    assert capsys.readouterr().err == "Dropped stale plan, approval, apply (re-run orch project plan, apply)\n"
    assert cli.main(plan) == 0
    adopted = json.loads(PROGRESS.read_text())
    adopt_digest = adopted["plan"]["digest"]
    seeded = {
        **adopted,
        "approval": {"approver": "alice", "digest": adopt_digest},
        "activation": {
            "actor": "alice", "plan_digest": adopt_digest, "manifest_sha256": adopted["manifest"]["sha256"],
        },
    }
    PROGRESS.write_text(json.dumps(seeded, indent=2, sort_keys=True) + "\n")
    seeded_bytes = PROGRESS.read_bytes()
    head_before = _git(checkout, "rev-parse", "HEAD")
    status_before = _git(checkout, "status", "--porcelain")
    capsys.readouterr()

    assert cli.main(adopt) == 0
    assert capsys.readouterr().err == "Reusing recorded plan, approval, activation\n"
    assert cli.main(plan) == 0
    assert capsys.readouterr().err == f"Reusing recorded plan {adopt_digest[:12]}, approval, activation\n"
    assert PROGRESS.read_bytes() == seeded_bytes
    assert _git(checkout, "rev-parse", "HEAD") == head_before
    assert _git(checkout, "status", "--porcelain") == status_before
    assert {name: Path(name).read_bytes() for name in inputs} == inputs

    (checkout / "src/orders.py").write_text("ORDERS = [1]\n")
    _git(checkout, "commit", "-qam", "move head")
    assert cli.main(adopt) == 0
    assert capsys.readouterr().err == (
        "Dropped stale plan, approval, activation (re-run orch project plan, apply, activate)\n"
    )
    moved = json.loads(PROGRESS.read_text())
    assert not any(key in moved for key in ("plan", "approval", "activation"))

    real_reconcile = project_commands._reconcile

    def race(*args, **kwargs):
        PROGRESS.write_text("concurrent")
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(project_commands, "_reconcile", race)
    assert cli.main(INIT) == 2
    assert "changed while initializing; run orch project init again" in capsys.readouterr().err
    assert PROGRESS.read_text() == "concurrent"

    usage = " ".join(cli.USAGE.split())
    assert "carrying forward a recorded plan whose request still plans to the same digest" in usage
    assert "keeps approval, apply and activation entries when the digest is unchanged" in usage


def test_adopt_reuses_plan_while_its_base_branch_holds(project, capsys):
    checkout = project / "shop-web"
    _checkout(checkout)
    _git(checkout, "branch", "release")
    (checkout / "src/orders.py").write_text("ORDERS = [1]\n")
    _git(checkout, "commit", "-qam", "advance main past release")
    Path("orch.yml").write_text("linear: {api_key_env: LINEAR_API_KEY}\n" + ORCH.replace(
        "intake: {label: factory:ready}",
        "linear_project_ids: [lin-1]\n    intake: {linear_state: Ready, base_branches: {lin-1: release}}",
    ))
    adopt = [
        "project", "adopt", "--checkout", str(checkout), "--orch", "orch.yml", "--state", "state",
        "--as-of", "2026-12-14",
    ]
    plan = ["project", "plan", "--state", "state", "--orch", "orch.yml", "--profile", "python", "--visibility", "private"]
    assert cli.main(adopt) == 0
    assert cli.main(plan) == 0
    progress = json.loads(PROGRESS.read_text())
    digest = progress["plan"]["digest"]
    assert progress["plan"]["plan"]["revision"] != progress["discovery"]["revision"]
    PROGRESS.write_text(json.dumps({**progress, "approval": {"approver": "alice", "digest": digest}}))
    capsys.readouterr()

    assert cli.main(adopt) == 0
    assert capsys.readouterr().err == "Reusing recorded plan, approval\n"
    assert json.loads(PROGRESS.read_text())["plan"]["digest"] == digest

    _git(checkout, "checkout", "-q", "release")
    (checkout / "src/orders.py").write_text("ORDERS = [2]\n")
    _git(checkout, "commit", "-qam", "advance release")
    _git(checkout, "checkout", "-q", "main")
    assert cli.main(adopt) == 0
    assert capsys.readouterr().err == "Dropped stale plan, approval (re-run orch project plan, apply)\n"
    assert not {"plan", "approval"} & json.loads(PROGRESS.read_text()).keys()


def test_init_refuses_progress_created_concurrently(project, capsys, monkeypatch):
    real_reconcile = project_commands._reconcile

    def race(*args, **kwargs):
        PROGRESS.parent.mkdir(exist_ok=True)
        PROGRESS.write_text("concurrent")
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(project_commands, "_reconcile", race)
    assert cli.main(INIT) == 2
    assert "changed while initializing; run orch project init again" in capsys.readouterr().err
    assert PROGRESS.read_text() == "concurrent"


def test_init_refuses_progress_removed_concurrently(project, capsys, monkeypatch):
    assert cli.main(INIT) == 0
    real_reconcile = project_commands._reconcile

    def race(*args, **kwargs):
        PROGRESS.unlink()
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(project_commands, "_reconcile", race)
    assert cli.main(INIT) == 2
    assert "changed while initializing; run orch project init again" in capsys.readouterr().err
    assert not PROGRESS.exists()


def test_changed_manifest_drops_recorded_plan_and_approval(project, capsys):
    progress, _, _ = _ready_progress(INTAKE_MANIFEST)
    assert cli.main(_apply_args(progress["plan"]["digest"], "--rehearse", "rehearsal")) == 0
    applied = PROGRESS.read_bytes()
    changed = INTAKE_MANIFEST.replace("profile: none", "profile: none, journeys: [vote]")
    Path("manifest.yml").write_text(changed)
    Path("record.md").write_text(RECORD.split("Open decisions")[0])
    capsys.readouterr()
    assert cli.main(INIT) == 1
    assert "missing section: Open decisions" in capsys.readouterr().err
    assert PROGRESS.read_bytes() == applied

    Path("record.md").write_text(RECORD)
    assert cli.main(INIT) == 0
    assert capsys.readouterr().err == "Dropped stale plan, approval, apply (re-run orch project plan, apply)\n"
    saved = json.loads(PROGRESS.read_text())
    assert not any(key in saved for key in ("plan", "approval", "apply"))
    assert saved["manifest"]["sha256"] == sha256(changed.encode()).hexdigest()
    assert saved["discovery"] == progress["discovery"]

    assert cli.main(PRIVATE_PLAN) == 0
    assert capsys.readouterr().err == ""
    replanned = json.loads(PROGRESS.read_text())
    digest = replanned["plan"]["digest"]
    PROGRESS.write_text(json.dumps({
        **replanned, "approval": {"approver": "alice", "digest": digest}, "apply": {"digest": digest},
    }))
    public = [*PRIVATE_PLAN]
    public[public.index("private")] = "public"
    assert cli.main(public) == 0
    assert capsys.readouterr().err == "Dropped stale approval, apply (re-run orch project apply)\n"
    final = json.loads(PROGRESS.read_text())
    assert not any(key in final for key in ("approval", "apply"))
    assert final["plan"]["digest"] != digest
    assert final["plan"]["request"]["visibility"] == "public"
