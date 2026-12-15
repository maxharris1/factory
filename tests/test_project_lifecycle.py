"""Rehearse greenfield initialization and adoption end to end on disposable repositories.

The pilot checklist in docs/architecture/project-lifecycle.md is the command sequence these tests run.
"""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import subprocess
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
import yaml

from lib import cli, knowledge_store
from lib.commands import common
from lib.commands import project as project_commands
from lib.commands.project import LocalTracker, _load_progress, _recorded_plan
from lib.knowledge_claims import ClaimResolutionQuery
from lib.knowledge_retrieval import rebuild_index
from lib.project_identity import ProjectIdentityRegistry
from lib.project_manifest import TrustedSettings, validate_manifest
from lib.project_profiles import render_profile
from lib.project_seed import OnboardingApproval, OnboardingRecord, SourceRevision, onboarding_digest, seed_project
from lib.project_verification_check import (
    DEMONSTRATED,
    NO_NEGATIVE_CONTROL,
    VerificationPath,
    demonstrated_for,
    rehearse,
)
from lib.role_context import render_knowledge, select_knowledge

CHECKLIST = Path(__file__).resolve().parents[1] / "docs/architecture/project-lifecycle.md"
ORCH = """poll_seconds: 60
projects:
  - repo: acme/shop-web
    factory_ref: main
    intake: {label: factory:ready}
approver_logins: [alice]
"""
GREENFIELD_RECORD = """Vision: intent: Members propose books and vote monthly.
Users: intent: Club members and one organizer.
Exclusions: intent: No payments.
Proof journeys: intent: A member proposes a book and casts one vote.
Open decisions: Who breaks a tied vote?
"""
GREENFIELD_MANIFEST = """version: 1
project: {id: book-vote}
trusted_ref: main
repos: [{repo: acme/book-vote, base: main}]
product_source: {kind: doc, location: docs/vision.md}
tracker: {kind: github}
intake: {label: factory:ready}
review: {owners: [alice]}
verification: {profile: none}
"""
ADOPTION_RECORD = """Vision: intent: Shoppers check out and get a receipt by email.
Users: intent: Returning shoppers and one store operator.
Exclusions: intent: No marketplace sellers.
Proof journeys: intent: A shopper checks out one item and receives a receipt.
Open decisions: Should guests check out without an account?
"""
ADOPTION_MANIFEST = """version: 1
project: {id: "repo:acme:shop-web"}
trusted_ref: main
repos: [{repo: acme/shop-web, base: main}]
product_source: {kind: doc, location: docs/product.md}
tracker: {kind: github}
intake: {label: factory:ready}
review: {owners: [alice]}
verification: {profile: none, verify: verify-shop, journeys: [checkout]}
"""
ORDERS = "ORDERS = []\n"
ADOPTION_FILES = {
    "docs/product.md": "# Shop\n\n- checkout: Receipt by email\n",
    "skills/verify-shop/SKILL.md": "# Verify shop\n",
    "skills/verify-shop/features/checkout.md": "# Checkout\n\n## Source paths\n- `src/orders.py`\n",
    "src/orders.py": ORDERS,
}
GREENFIELD = ("book-vote", "acme/book-vote")
ADOPTION = ("repo:acme:shop-web", "acme/shop-web")
TICKET = 1
REGISTERED_GREENFIELD = """  - repo: acme/book-vote
    factory_ref: main
    intake: {label: factory:ready}
"""


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("the rehearsal attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


@pytest.fixture
def orch(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("orch.yml").write_text(ORCH)
    Path("features").mkdir()
    Path("features/checkout.md").write_text("# Checkout\n")
    for name, text in {
        "greenfield-record.md": GREENFIELD_RECORD,
        "greenfield-manifest.yml": GREENFIELD_MANIFEST,
        "adoption-record.md": ADOPTION_RECORD,
        "adoption-manifest.yml": ADOPTION_MANIFEST,
    }.items():
        Path(name).write_text(text)

    def run(*args: str) -> tuple[int, str, str]:
        code = cli.main(["project", *args, "--orch", "orch.yml"])
        return code, *capsys.readouterr()

    return run


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        text=True,
    ).strip()


def commit(root: Path, files: dict[str, str | None]) -> str:
    for rel, text in files.items():
        if text is None:
            git(root, "rm", "-q", rel)
            continue
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        git(root, "add", rel)
    git(root, "commit", "-qm", "change")
    return git(root, "rev-parse", "HEAD")


def disposable_repo(root: Path, repo: str, files: dict[str, str]) -> str:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", f"https://github.com/{repo}.git")
    return commit(root, files)


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def evidence(project: tuple[str, str], revision: str | None = None) -> dict:
    project_id, repo = project
    head = "f" * 40
    run = {
        "link": f"https://github.com/{repo}/pull/{TICKET + 1}#qa",
        "source": "dispatched", "result": "PASS",
        "configured_lane": True, "live_scenarios": True, "evidence_stored": True,
    }
    return {
        "proofs": [
            {"check": check, "ok": True, "link": f"https://ci.example/{project_id}/{check}"}
            for check in ("config", "installation", "build", "checks", "evidence", "isolation")
        ],
        "qa_runs": [run],
        "pilot": {
            "approval": {"approver": "alice", "project_id": project_id, "repo": repo},
            "run": {
                "repo": repo,
                "ticket": {"issue": f"{repo}#{TICKET}", "pr": f"{repo}#{TICKET + 1}"},
                "head": head,
                "ci": {"head": head, "conclusion": "success", "link": "https://ci.example/run"},
                "qa": [{"head": head, "run": run}],
                "evidence": [{"head": head, "link": "https://evidence.example/1"}],
                "merge": {"head": head, "merged": True, "link": f"https://github.com/{repo}/pull/{TICKET + 1}"},
                "files": ["src/app.py"],
            },
        },
        "recorded": date(2026, 12, 14),
        **({"revision": revision} if revision else {}),
    }


def doctor(orch, state: str, data: dict, *extra: str) -> tuple[int, dict]:
    path = Path(f"{state}-evidence.yml")
    path.write_text(yaml.safe_dump(data))
    code, out, err = orch("doctor", "--state", state, "--evidence", str(path), "--as-of", "2026-12-15",
                         "--features-dir", "features", "--json", *extra)
    assert out, err
    return code, json.loads(out)


def initialize_greenfield(orch, monkeypatch) -> Path:
    code, _, err = orch(
        "init", "--record", "greenfield-record.md", "--manifest", "greenfield-manifest.yml",
        "--state", "greenfield", "--features-dir", "features",
    )
    assert code == 0, err
    code, _, err = orch(
        "plan", "--state", "greenfield", "--profile", "python", "--visibility", "private",
        "--create-owner", "acme", "--features-dir", "features",
    )
    assert code == 0, err
    progress = _load_progress(Path("greenfield"))
    plan, request = _recorded_plan(progress)
    manifest = validate_manifest(progress["manifest"]["data"], trusted()).manifest
    files = render_profile(manifest, request.profile, plan.repo)
    apply = (
        "apply", "--state", "greenfield", "--features-dir", "features", "--approver", "alice",
        "--digest", plan.digest, "--rehearse", "rehearsal",
    )

    class Interrupted(LocalTracker):
        def create_file(self, repo, branch, path, content, executable):
            if path == files[2].path:
                raise OSError("connection reset")
            return super().create_file(repo, branch, path, content, executable)

    with monkeypatch.context() as patch:
        patch.setattr(project_commands, "LocalTracker", Interrupted)
        code, out, err = orch(*apply)
    assert code == 1
    assert "halted: tracker-error: connection reset" in err
    assert f"- seed-file {files[2].path}" in out
    branch = Path("rehearsal", plan.repo, "branches", plan.branch)
    written = {path: branch.joinpath(path).stat().st_mtime_ns for path in tree(branch)}
    assert set(written) == {item.path for item in files[:2]}

    code, out, err = orch(*apply)
    assert code == 0, err
    assert out.endswith("remaining: none\n")
    assert tree(branch) == {item.path: item.text.encode() for item in files}
    assert {path: branch.joinpath(path).stat().st_mtime_ns for path in written} == written
    return branch


def initialize_adoption(orch) -> tuple[Path, str]:
    checkout = Path("shop-web").resolve()
    revision = disposable_repo(checkout, ADOPTION[1], ADOPTION_FILES)
    code, out, err = orch(
        "adopt", "--checkout", str(checkout), "--manifest", "adoption-manifest.yml",
        "--record", "adoption-record.md", "--state", "adoption", "--as-of", "2026-12-14",
    )
    assert code == 0, err
    assert revision in out
    code, _, err = orch("plan", "--mode", "adopt", "--state", "adoption", "--profile", "python",
                        "--visibility", "private")
    assert code == 0, err
    plan, _ = _recorded_plan(_load_progress(Path("adoption")))
    apply = ("apply", "--state", "adoption", "--approver", "alice", "--digest", plan.digest,
             "--rehearse", "rehearsal")
    code, first, err = orch(*apply)
    assert code == 1, err
    assert first.splitlines()[-3:] == [
        "remaining:", "- open-pull-request: 9 new files against main", "- ensure-label: factory:ready in acme/shop-web",
    ]
    saved = Path("adoption/progress.json").read_bytes()
    assert orch(*apply) == (1, first, "")
    assert Path("adoption/progress.json").read_bytes() == saved
    assert git(checkout, "rev-parse", "HEAD") == revision
    assert git(checkout, "status", "--porcelain") == ""
    return checkout, revision


def trusted(orch_yml: str = "orch.yml", *registered: tuple[str, str]) -> TrustedSettings:
    registry = ProjectIdentityRegistry.empty()
    for pid, repo in registered:
        registry = registry.register_project(pid).bind_repo(pid, repo, trusted_ref="main")
    config = common._runtime_config(Path(orch_yml))
    return TrustedSettings.from_orch_config(config, journeys=("checkout",), registry=registry)


def statements(record: str) -> list[str]:
    return [re.sub(r"^[^:]+:\s*(intent:\s*)?", "", line) for line in record.splitlines()]


def test_greenfield_and_adoption_reach_a_pilot_without_sharing_knowledge(orch, monkeypatch, tmp_path):
    settings = Path("orch.yml").read_bytes()
    branch = initialize_greenfield(orch, monkeypatch)
    _, adoption_revision = initialize_adoption(orch)
    assert Path("orch.yml").read_bytes() == settings

    for state, project in (("greenfield", GREENFIELD), ("adoption", ADOPTION)):
        code, report = doctor(orch, state, evidence(project))
        assert (code, report["project_id"], report["ready"], report["delivered"]) == (0, project[0], True, True)
        assert report["recommend_activation"] and report["operator_approval_required"]
        assert "activation" not in _load_progress(Path(state))
    assert Path("orch.yml").read_bytes() == settings

    greenfield_revision = disposable_repo(
        tmp_path / "book-vote", GREENFIELD[1], {path: data.decode() for path, data in tree(branch).items()},
    )
    records = {
        GREENFIELD: (greenfield_revision, GREENFIELD_RECORD, "greenfield"),
        ADOPTION: (adoption_revision, ADOPTION_RECORD, "adoption"),
    }
    Path("registered.yml").write_text(ORCH.replace("approver_logins", REGISTERED_GREENFIELD + "approver_logins"))
    registered = trusted("registered.yml", GREENFIELD, ADOPTION)
    with closing(sqlite3.connect(tmp_path / "knowledge.db")) as conn:
        knowledge_store.upgrade(conn)
    store = knowledge_store.KnowledgeStore(tmp_path / "knowledge.db")
    for (pid, repo), (revision, text, state) in records.items():
        validated = validate_manifest(_load_progress(Path(state))["manifest"]["data"], registered)
        manifest = validated.manifest
        assert manifest is not None, validated.findings
        record = OnboardingRecord(1, manifest, text, (SourceRevision(repo, "main", revision),))
        approval = OnboardingApproval("alice", datetime(2026, 12, 14, tzinfo=timezone.utc), onboarding_digest(record))
        assert seed_project(store, record, approval, registered).recorded
    rebuild_index(tmp_path / "index.db", store=store)
    revisions = {repo: revision for (_, repo), (revision, _, _) in records.items()}

    ticket = f"#{TICKET}: " + " ".join(statements(GREENFIELD_RECORD + ADOPTION_RECORD))
    for (pid, repo), (_, text, _) in records.items():
        (other_pid, other_repo), (_, other_text, _) = next(item for item in records.items() if item[0][0] != pid)
        briefs = {
            render_knowledge(select_knowledge(
                "build", query=query, text=ticket, index_path=tmp_path / "index.db",
                store=store, registry=registered.registry, trusted_revisions=revisions,
            ))
            for query in (
                ClaimResolutionQuery(project_id=pid, include_global=False),
                ClaimResolutionQuery(requester_repo=repo, include_global=False),
            )
        }
        brief, = briefs
        assert "fell back" not in brief
        assert all(statement in brief for statement in statements(text)), brief
        assert not any(statement in brief for statement in statements(other_text))
        assert other_pid not in brief and other_repo not in brief


def receipt(checkout: Path, revision: str, control: dict[str, str] | None):
    return rehearse(VerificationPath(
        project_id=ADOPTION[0],
        revision=revision,
        feature="checkout",
        upkeep_owner="alice",
        launch=("true",),
        act=("true",),
        read=("git", "-C", str(checkout), "show", f"{revision}:src/orders.py"),
        expect=ORDERS.rstrip("\n"),
        exercises=frozenset({"cli"}),
        inapplicable=frozenset({"browser", "database", "http"}),
        negative_control=control,
    ))


def test_unverified_journey_blocks_ready_and_a_source_change_invalidates_it(orch):
    checkout, first = initialize_adoption(orch)
    at = ("--checkout", str(checkout))
    broken = {"GIT_DIR": "/nonexistent"}

    unverified = receipt(checkout, first, None)
    assert unverified.status == NO_NEGATIVE_CONTROL
    assert not demonstrated_for([unverified], ADOPTION[0], first)

    missing = commit(checkout, {"src/orders.py": None})
    code, report = doctor(orch, "adoption", evidence(ADOPTION, missing), *at)
    assert (code, [(d["kind"], d["subject"]) for d in report["drift"]]) == (1, [("journey", "checkout")])
    assert report["recommend_activation"]

    restored = commit(checkout, {"src/orders.py": ORDERS})
    receipts = [unverified, receipt(checkout, restored, broken)]
    assert receipts[-1].status == DEMONSTRATED
    assert demonstrated_for(receipts, ADOPTION[0], restored)
    code, report = doctor(orch, "adoption", evidence(ADOPTION, restored), *at)
    assert (code, report["drift"]) == (0, [])

    changed = commit(checkout, {"src/orders.py": "ORDERS = ['gift card']\n"})
    code, report = doctor(orch, "adoption", evidence(ADOPTION, restored), *at)
    assert code == 1
    assert [(d["kind"], d["detail"]) for d in report["drift"]] == [
        ("trusted-ref", f"main moved to {changed} since readiness was tested at {restored}"),
    ]
    assert not demonstrated_for(receipts, ADOPTION[0], changed)
    assert receipt(checkout, changed, broken).status != DEMONSTRATED

    code, report = doctor(orch, "adoption", evidence(ADOPTION, changed), *at)
    assert (code, report["drift"]) == (0, [])


def test_pilot_checklist_matches_the_rehearsal_and_never_enrolls():
    checklist = CHECKLIST.read_text().split("## Pilot checklist for existing projects", 1)[1].split("\n## ", 1)[0]
    assert re.findall(r"`orch project (\w+)", checklist) == ["adopt", "plan", "apply", "doctor", "doctor"]
    assert "--rehearse" in checklist and "activate" not in checklist
