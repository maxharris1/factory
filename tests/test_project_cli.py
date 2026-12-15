import json
import socket
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from lib import cli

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
