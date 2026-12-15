import json
import subprocess
from datetime import date
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from lib import cli
from lib.project_drift import (
    EVIDENCE, JOURNEY, TRUSTED_REF, UNREACHABLE, Target, current, empty_ledger, observe, record,
)

AS_OF = date(2026, 12, 15)
FILES = {
    "skills/verify-shop/SKILL.md": "# Verify shop\n",
    "skills/verify-shop/features/checkout.md": "# Checkout\n\n## Source paths\n- `src/orders.py`\n",
    "src/orders.py": "ORDERS = []\n",
}


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        text=True,
    ).strip()


def _repo(root: Path, files: dict[str, str] = FILES) -> str:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    return _commit(root, files)


def _commit(root: Path, files: dict[str, str | None]) -> str:
    for rel, content in files.items():
        if content is None:
            (root / rel).unlink()
        else:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(content)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "change")
    return _git(root, "rev-parse", "HEAD")


def _target(project: str, checkout: Path, revision: str | None, **extra) -> Target:
    return Target(**{
        "project": project,
        "checkout": checkout,
        "trusted_ref": "main",
        "verify": "verify-shop",
        "journeys": ("checkout",),
        "registered_refs": ((f"acme/{project}", "main"),),
        "tested_revision": revision,
        "evidence_recorded": date(2026, 12, 1),
        **extra,
    })


def _kinds(observation):
    return {(f.kind, f.subject) for f in observation.findings}


@pytest.fixture
def fleet(tmp_path):
    tested = {name: _repo(tmp_path / name) for name in ("moved", "broken", "stale", "healthy")}
    _commit(tmp_path / "moved", {"README.md": "guidance changed\n"})
    broken = _commit(tmp_path / "broken", {"src/orders.py": None})
    targets = [
        _target("moved", tmp_path / "moved", tested["moved"]),
        _target("broken", tmp_path / "broken", broken),
        _target("stale", tmp_path / "stale", tested["stale"], evidence_recorded=date(2026, 10, 1)),
        _target("healthy", tmp_path / "healthy", tested["healthy"]),
    ]
    return tmp_path, targets


def test_scan_finds_each_drift_kind_only_in_its_own_project(fleet):
    _, targets = fleet
    observed = {t.project: _kinds(observe(t, AS_OF)) for t in targets}
    assert observed == {
        "moved": {(TRUSTED_REF, "main")},
        "broken": {(JOURNEY, "checkout")},
        "stale": {(EVIDENCE, "recorded")},
        "healthy": set(),
    }


def test_registration_ref_and_missing_journey_file_are_drift(tmp_path):
    head = _repo(tmp_path / "repo")
    target = _target(
        "shop", tmp_path / "repo", head,
        registered_refs=(("acme/shop", "release"),), journeys=("checkout", "refund"),
    )
    found = observe(target, AS_OF)
    assert _kinds(found) == {(TRUSTED_REF, "acme/shop"), (JOURNEY, "refund")}
    assert "registers acme/shop at release" in next(f.detail for f in found.findings if f.kind == TRUSTED_REF)


def test_unchanged_scans_keep_one_incident_per_problem(fleet):
    _, targets = fleet
    first = record(empty_ledger(), [observe(t, AS_OF) for t in targets], at="2026-12-15")
    second = record(first, [observe(t, AS_OF) for t in targets], at="2026-12-16")
    assert [i["id"] for i in second["incidents"]] == [i["id"] for i in first["incidents"]]
    assert len(current(second)) == 3
    assert {i["last_seen"]["at"] for i in current(second)} == {"2026-12-16"}
    assert {i["opened"]["at"] for i in current(second)} == {"2026-12-15"}


def test_unreachable_repo_does_not_block_others_or_resolve_its_incidents(fleet):
    root, targets = fleet
    ledger = record(empty_ledger(), [observe(t, AS_OF) for t in targets], at="2026-12-15")
    (root / "moved").rename(root / "gone")
    observations = [observe(t, AS_OF) for t in targets]
    assert _kinds(observations[0]) == {(UNREACHABLE, "checkout")}
    assert [_kinds(o) for o in observations[1:]] == [{(JOURNEY, "checkout")}, {(EVIDENCE, "recorded")}, set()]

    ledger = record(ledger, observations, at="2026-12-16")
    moved = {(i["kind"], i["subject"]) for i in current(ledger, "moved")}
    assert moved == {(TRUSTED_REF, "main"), (UNREACHABLE, "checkout")}

    (root / "gone").rename(root / "moved")
    ledger = record(ledger, [observe(t, AS_OF) for t in targets], at="2026-12-17")
    assert {(i["kind"], i["subject"]) for i in current(ledger, "moved")} == {(TRUSTED_REF, "main")}


def test_resolved_problem_leaves_current_findings_and_keeps_provenance(fleet):
    root, targets = fleet
    ledger = record(empty_ledger(), [observe(t, AS_OF) for t in targets], at="2026-12-15")
    fixed = _commit(root / "broken", {"src/orders.py": "ORDERS = []\n"})
    fixed_target = _target("broken", root / "broken", fixed)
    ledger = record(ledger, [observe(fixed_target, AS_OF)], at="2026-12-16")

    assert current(ledger, "broken") == []
    (incident,) = [i for i in ledger["incidents"] if i["project"] == "broken"]
    assert incident["id"] == "broken:journey:checkout#1"
    assert incident["opened"]["at"] == "2026-12-15"
    assert incident["resolved"] == {"at": "2026-12-16", "revision": fixed}
    assert "src/orders.py" in incident["detail"]

    _commit(root / "broken", {"src/orders.py": None})
    ledger = record(ledger, [observe(_target("broken", root / "broken", None), AS_OF)], at="2026-12-17")
    assert [i["id"] for i in current(ledger, "broken") if i["kind"] == JOURNEY] == ["broken:journey:checkout#2"]


ORCH = """poll_seconds: 60
projects:
  - repo: acme/shop
    factory_ref: main
approver_logins: [alice]
"""
MANIFEST = {
    "version": 1,
    "project": {"id": "shop"},
    "trusted_ref": "main",
    "repos": [{"repo": "acme/shop", "base": "main"}],
    "product_source": {"kind": "doc", "location": "docs/product.md"},
    "tracker": {"kind": "github"},
    "review": {"owners": ["alice"]},
    "verification": {"profile": "none", "verify": "verify-shop", "journeys": ["checkout"]},
}


def _state(root: Path, name: str, project: str = "shop") -> None:
    data = {**MANIFEST, "project": {"id": project}}
    state = root / name
    state.mkdir()
    digest = sha256(yaml.safe_dump(data).encode()).hexdigest()
    progress = {"version": 1, "manifest": {"data": data, "sha256": digest}}
    (state / "progress.json").write_text(json.dumps(progress))


@pytest.fixture
def cli_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("orch.yml").write_text(ORCH)
    Path("features").mkdir()
    Path("features/checkout.md").write_text("# Checkout\n")
    head = _repo(tmp_path / "checkout")
    _commit(tmp_path / "checkout", {"src/orders.py": None})
    _state(tmp_path, "state")
    Path("evidence.yml").write_text(f"revision: {head}\nrecorded: 2026-12-10\n")
    return tmp_path


def test_doctor_reports_drift_for_its_project(cli_project, capsys):
    base = ["project", "doctor", "--state", "state", "--evidence", "evidence.yml", "--orch", "orch.yml",
            "--features-dir", "features", "--checkout", "checkout", "--as-of", "2026-12-15"]
    assert cli.main(base) == 1
    out = capsys.readouterr().out
    assert "Drift: 2 current finding(s)" in out
    assert "shop journey checkout: skills/verify-shop/features/checkout.md names missing source paths: src/orders.py" \
        in out
    assert "shop trusted-ref main: main moved to" in out
    assert not Path("ledger.json").exists()

    assert cli.main([*base, "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert {(i["kind"], i["subject"]) for i in payload["drift"]} == {(JOURNEY, "checkout"), (TRUSTED_REF, "main")}


def test_drift_command_scans_targets_into_a_ledger(cli_project, capsys):
    _state(cli_project, "idle", "idle")
    Path("idle.yml").write_text("revision: abc\n")
    Path("targets.yml").write_text(yaml.safe_dump({"projects": [
        {"state": "missing", "evidence": "evidence.yml", "checkout": "checkout"},
        {"state": "state", "evidence": "evidence.yml", "checkout": "nowhere"},
        {"state": "idle", "evidence": "idle.yml", "checkout": "checkout"},
    ]}))
    command = ["project", "drift", "--targets", "targets.yml", "--orch", "orch.yml", "--ledger", "ledger.json",
               "--as-of", "2026-12-15", "--json"]
    assert cli.main(command) == 1
    incidents = json.loads(capsys.readouterr().out)["current"]
    found = {(Path(i["project"]).name, i["kind"], i["subject"]) for i in incidents}
    assert found == {
        ("missing", UNREACHABLE, "checkout"),
        ("shop", UNREACHABLE, "checkout"),
        ("idle", EVIDENCE, "recorded"),
        ("idle", TRUSTED_REF, "main"),
        ("idle", JOURNEY, "checkout"),
    }
    first = Path("ledger.json").read_bytes()
    assert cli.main(command) == 1
    assert Path("ledger.json").read_bytes() == first
