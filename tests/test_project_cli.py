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
BASE_INIT = [
    "project", "init", "--orch", "orch.yml", "--record", "record.md", "--manifest", "manifest.yml",
    "--state", "state",
]
INIT = [*BASE_INIT, "--features-dir", "features"]
PROGRESS = Path("state/progress.json")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("project init attempted a network connection")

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


def test_cli_dispatches_project_command(project):
    assert cli.main(INIT) == 0
    assert PROGRESS.is_file()
    assert cli.main(["project"]) == 2
    assert "project init" in cli.USAGE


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
