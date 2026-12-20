import base64
import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import random
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from lib import intent_snapshot, journey_assessment, journey_case, journey_challenge, journey_run
from lib.brief import journey_verifier
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.project_identity import ProjectIdentityRegistry, RepoBinding
from lib.qa_charter import Budget, Intent
from lib.qa_trial_readiness import _GROUPED_SHA1, _GROUPED_SHA256, _UNGROUPED_HEX
from scripts import journey_exchange, journey_verify
from scripts.parent_verification_report import Refused, check_output

EXPORTED = "2026-12-19T00:00:00Z"
OUTCOME = "A shopper opens the cart, selects an item and sees its details."
REPO = "Acme/Shop"
PROJECT = "shop"


@pytest.fixture
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(sqlite3, "connect", blocked)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-12-19T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-12-19T00:00:00Z",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _make_git_checkout(tmp_path: Path) -> tuple[Path, str, str, str, Path]:
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init")
    (repo / "app.py").write_text("VERSION = 'base'\n", encoding="utf-8")
    skill = repo / "skills" / "verify-shop" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Private verify skill\nSECRET_SKILL_SENTINEL_MARKER\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("VERSION = 'v1'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "v1")
    v1 = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("VERSION = 'v2'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "v2")
    v2 = _git(repo, "rev-parse", "HEAD")
    return repo, base, v1, v2, skill


def _archive_sha256(repo: Path, rev: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", rev], capture_output=True, check=True)
    return journey_verify._group_hex(hashlib.sha256(proc.stdout).hexdigest())


def _make_challenge(kind: str, reset: str = "reset-cart") -> journey_challenge.Plan:
    scenario = Scenario("qa-1", "ac-1", "", "The selected details appear.", None, ())
    if kind == "write":
        transition = journey_challenge.Transition("save", "save cart item", "duplicate-write", 1)
        intent = Intent(scenario, "", frozenset({"duplicate-write"}), frozenset({"network-fault"}), "local", "write")
        budget = Budget(3)
    elif kind == "bounds":
        transition = journey_challenge.Transition("view", "open cart item", "hidden-content")
        intent = Intent(scenario, "", frozenset({"hidden-content"}), frozenset({"long-text"}), "local", "read")
        budget = Budget(2)
    else:
        transition = journey_challenge.Transition("select", "select an item", "stale-view")
        intent = Intent(scenario, "", frozenset({"stale-view"}), frozenset({"network-fault"}), "local", "read")
        budget = Budget(2)
    plan = journey_challenge.plan(journey_challenge.Request(intent, (transition,), reset, 1200), budget)
    assert isinstance(plan, journey_challenge.Plan)
    return plan


def _verified_candidate(
    *,
    parent: str,
    journey: str,
    base: str,
    head: str,
    challenge_kind: str = "stale",
    builder: str = "build-1",
    required_qa: str = "pass",
    dependencies: tuple[str, ...] = ("db",),
    exclusions: tuple[str, ...] = ("Payment",),
    outcome: str = OUTCOME,
    journey_steps: tuple[str, str, str] = ("opens the cart", "selects an item", "sees its details"),
    reset: str = "reset-cart",
) -> dict:
    projects = ProjectIdentityRegistry.from_bindings((RepoBinding(PROJECT, REPO),))
    criteria = (Criterion("ac-1", outcome), Criterion("ac-2", "A receipt is stored."))
    evidence = CriteriaEvidence(parent, None, "issue", None, "", criteria, None, ("ac-1",))
    intent = intent_snapshot.freeze(evidence, exclusions=exclusions, decisions=(), authorities={"owner"})
    subject = journey_case.Subject(REPO, base, head)
    case = journey_case.freeze_case(
        [journey_case.Node(PROJECT, intent)],
        journey_case.Journey(
            intent.requirements[0].id, "a shopper", *journey_steps, dependencies,
        ),
        subject,
        projects,
    )
    plan = _make_challenge(challenge_kind, reset=reset)
    return {
        "parent": intent.issue_key,
        "journey": journey,
        "project": PROJECT,
        "repo": REPO,
        "intent_revision": intent.revision,
        "implementation": "approved",
        "scenarios": 1,
        "required_qa": required_qa,
        "base": base,
        "head": head,
        "builder": builder,
        "intent": intent_snapshot.to_record(intent),
        "case": journey_case.to_record(case),
        "challenge": json.loads(journey_challenge.serialize(plan)),
    }


def _held_candidate(parent: str = "7099", journey: str = "cart.pending") -> dict:
    return {
        "parent": parent,
        "journey": journey,
        "project": PROJECT,
        "repo": REPO,
        "intent_revision": "rev-pending",
        "implementation": "pending",
        "scenarios": 1,
        "required_qa": "pending",
    }


def _batch(*candidates: dict) -> dict:
    return {
        "schema_version": 1,
        "provenance": {
            "source_kind": "synthetic-fixture",
            "project_id": PROJECT,
            "repo": REPO,
            "exported_at": EXPORTED,
        },
        "candidates": list(candidates),
    }


def test_export_one_private_task_per_eligible_subject(tmp_path, offline, capsys):
    checkout, base, v1, v2, skill = _make_git_checkout(tmp_path)
    first = _verified_candidate(
        parent="7101", journey="cart.v1", base=base, head=v1, challenge_kind="stale", required_qa="pass",
    )
    second = _verified_candidate(
        parent="7102", journey="cart.v2", base=base, head=v2, challenge_kind="write", required_qa="never-ran",
    )
    raw = _batch(first, second, _held_candidate(), dict(first))
    batch_file = tmp_path / "batch.json"
    batch_text = json.dumps(raw, sort_keys=True)
    batch_file.write_text(batch_text, encoding="utf-8")
    batch = journey_verify.load_batch(batch_text)

    out_dir = tmp_path / "exchange-out"
    rc = journey_exchange.main([
        "export",
        "--batch", str(batch_file),
        "--checkout", str(checkout),
        "--out", str(out_dir),
        "--verifier", "ver-1",
        "--rehearsal",
        "--permitted", "db",
        "--simulated", "mail",
        "--verify-skill", "skills/verify-shop/SKILL.md",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    assert not _UNGROUPED_HEX.search(captured.out)
    summary = json.loads(captured.out)
    assert summary["counts"] == {"total": 4, "eligible": 2, "held": 1, "duplicate": 1, "exported": 2}
    assert summary["counts"]["eligible"] + summary["counts"]["held"] + summary["counts"]["duplicate"] == summary["counts"]["total"]
    assert len(summary["tasks"]) == 2
    assert summary["sealed_record"] == "sealed/assignments.json"

    tasks_dir = out_dir / "tasks"
    sealed_dir = out_dir / "sealed"
    sealed_path = sealed_dir / "assignments.json"
    task_files = sorted(tasks_dir.iterdir())
    assert len(task_files) == 2
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(tasks_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(sealed_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(sealed_path.stat().st_mode) == 0o600

    sealed_text = sealed_path.read_text(encoding="utf-8")
    check_output(sealed_text)
    sealed = json.loads(sealed_text)
    assert sealed["version"] == 1
    assert sealed["project"] == PROJECT
    assert sealed["repo"] == "acme/shop"
    assert sealed["batch_digest"] == batch.input_digest
    assert sealed["as_of"] == batch.as_of
    assert sealed["as_of_excluded"] == batch.as_of_excluded
    assert sealed["protocol_version"] == journey_verify.PROTOCOL_VERSION
    assert len(sealed["assignments"]) == 2

    expected_skill_digest = journey_verify._group_hex(hashlib.sha256(skill.read_bytes()).hexdigest())
    base_digest = _archive_sha256(checkout, base)
    head_digests = {v1: _archive_sha256(checkout, v1), v2: _archive_sha256(checkout, v2)}
    selection = journey_verify.select(batch)
    eligible = [e for e in selection.entries if e.status == "eligible"]

    for entry, record in zip(eligible, sealed["assignments"], strict=True):
        cand = entry.candidate
        assert cand.case is not None and cand.challenge is not None
        assert re.fullmatch(r"asg-[0-9a-f]{24}", record["assignment_id"])
        task_path = tasks_dir / f"{record['assignment_id']}.md"
        assert task_path.is_file()
        assert stat.S_IMODE(task_path.stat().st_mode) == 0o600
        task_bytes = task_path.read_bytes()
        task_text = task_bytes.decode("utf-8")
        assert "SECRET_SKILL_SENTINEL_MARKER" not in task_text
        assert "verify-shop" not in task_text

        env = journey_case.Environment(
            permitted=("db",), simulated=("mail",), fixtures=tuple(sorted(cand.challenge.challenge.fixtures)),
        )
        _, prov = journey_case.blind(cand.case, env, journey_case.Claims())

        assert record["project"] == PROJECT
        assert record["repo"] == "acme/shop"
        assert record["parent"] == cand.parent
        assert record["journey"] == cand.journey
        assert record["event_id"] == entry.event_id
        assert record["protocol"] == entry.protocol
        assert record["intent_revision"] == cand.intent_revision
        assert record["case_id"] == cand.case.case_id
        assert record["verifier"] == "ver-1"
        assert record["builder"] == cand.builder
        assert record["base"] == journey_verify._group_hex(str(cand.base))
        assert record["head"] == journey_verify._group_hex(str(cand.head))
        assert record["required_qa"] == entry.required_qa
        assert record["plan_digest"] == journey_verify._group_hex(journey_verify._plan_digest(cand.challenge))
        assert record["view_digest"] == journey_verify._group_hex(prov.view_digest)
        assert record["packet_sha256"] == journey_verify._group_hex(hashlib.sha256(task_bytes).hexdigest())
        assert record["verify_skill_digest"] == expected_skill_digest
        assert record["environment"] == {
            "permitted": ["db"],
            "simulated": ["mail"],
            "fixtures": sorted(cand.challenge.challenge.fixtures),
        }

        targets = record["targets"]
        assert set(targets) == {"target-a", "target-b"}
        by_role = {t["role"]: t for t in targets.values()}
        assert set(by_role) == {"base", "head"}
        assert by_role["base"] == {
            "role": "base",
            "revision": journey_verify._group_hex(base),
            "source_digest": base_digest,
        }
        assert by_role["head"] == {
            "role": "head",
            "revision": journey_verify._group_hex(str(cand.head)),
            "source_digest": head_digests[str(cand.head)],
        }

        arms = record["arms"]
        expected_arm_refs = [f"arm-{i}" for i in range(1, len(cand.challenge.challenge.arms) + 1)]
        assert list(arms.keys()) == expected_arm_refs
        assert {(a["id"], a["role"]) for a in arms.values()} == {
            (a.id, a.role) for a in cand.challenge.challenge.arms
        }

    seen_target_orders = set()
    seen_arm_orders = set()
    for seed in range(12):
        seeded_out = tmp_path / f"seeded-{seed}"
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=seeded_out, verifier="ver-1", rehearsal=True,
            permitted=("db",), rng=random.Random(seed),
        )
        data = json.loads((seeded_out / "sealed" / "assignments.json").read_text(encoding="utf-8"))
        seen_target_orders.add(data["assignments"][1]["targets"]["target-a"]["role"])
        seen_arm_orders.add(tuple(a["id"] for a in data["assignments"][1]["arms"].values()))
    assert seen_target_orders == {"base", "head"}
    assert len(seen_arm_orders) > 1

    with pytest.raises(Refused, match="^rehearsal-required$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=tmp_path / "no-rehearsal", verifier="ver-1", rehearsal=False,
            permitted=("db",),
        )

    control_batch = journey_verify.load_batch(json.dumps(journey_verify.build_control_batch()))
    with pytest.raises(Refused, match="^synthetic-control$"):
        journey_exchange.export_assignments(
            control_batch, checkout=checkout, out_dir=tmp_path / "control-out", verifier="ver-1", rehearsal=True,
            permitted=("chromium",),
        )

    with pytest.raises(Refused, match="^unsafe-output-dir$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=journey_verify.ROOT / "tmp-refused-out", verifier="ver-1",
            rehearsal=True, permitted=("db",),
        )

    missing_rev_batch = journey_verify.load_batch(
        json.dumps(_batch(_verified_candidate(parent="7105", journey="cart.missing", base=base, head="f" * 40)))
    )
    with pytest.raises(Refused, match="^unknown-revision$"):
        journey_exchange.export_assignments(
            missing_rev_batch, checkout=checkout, out_dir=tmp_path / "missing-rev", verifier="ver-1",
            rehearsal=True, permitted=("db",),
        )

    with pytest.raises(Refused, match="^assignments-exist$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=out_dir, verifier="ver-1", rehearsal=True, permitted=("db",),
        )

    with pytest.raises(Refused, match="^self-report$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=tmp_path / "self-out", verifier="BUILD-1", rehearsal=True,
            permitted=("db",),
        )

    assert journey_exchange.main([
        "export", "--batch", str(batch_file), "--checkout", str(checkout),
        "--out", str(tmp_path / "cli-no-rehearsal"), "--verifier", "ver-1", "--permitted", "db",
    ]) == 2
    assert capsys.readouterr().err.strip() == "refused: rehearsal-required"


def test_packet_omits_base_proof_and_arm_metadata(tmp_path, offline):
    checkout, base, v1, v2, skill = _make_git_checkout(tmp_path)
    write_cand = _verified_candidate(
        parent="7201", journey="cart.write", base=base, head=v1, challenge_kind="write", required_qa="pass",
    )
    bounds_cand = _verified_candidate(
        parent="7202", journey="cart.bounds", base=base, head=v2, challenge_kind="bounds", required_qa="fail",
    )
    batch = journey_verify.load_batch(json.dumps(_batch(write_cand, bounds_cand)))
    out_dir = tmp_path / "blind-out"
    journey_exchange.export_assignments(
        batch, checkout=checkout, out_dir=out_dir, verifier="ver-2", rehearsal=True,
        permitted=("db",), verify_skill=skill, rng=random.Random(7),
    )

    sealed = json.loads((out_dir / "sealed" / "assignments.json").read_text(encoding="utf-8"))
    packets = []
    for record in sealed["assignments"]:
        packet = (out_dir / "tasks" / f"{record['assignment_id']}.md").read_text(encoding="utf-8")
        packets.append((record, packet))
        assert len(packet) <= journey_verifier.MAX_PACKET_CHARS
        check_output(packet)
        journey_exchange.check_packet_leaks(
            packet,
            base=record["base"].replace(":", ""),
            head=record["head"].replace(":", ""),
            original_arm_ids=tuple(a["id"] for a in record["arms"].values()),
        )

        assert record["assignment_id"] in packet
        assert "target-a" in packet and "target-b" in packet
        assert str(journey_run.ATTEMPTS_PER_ARM) in packet
        assert str(journey_assessment.REPEATS) in packet
        for arm_ref in record["arms"]:
            assert f"arm:{arm_ref}" in packet

        lowered = packet.lower()
        for sha in (base, v1, v2):
            assert sha not in lowered
            assert journey_verify._group_hex(sha) not in lowered
            assert sha[:7] not in lowered
        assert not _UNGROUPED_HEX.search(packet)
        assert not _GROUPED_SHA1.search(lowered)
        assert not _GROUPED_SHA256.search(lowered)

        for original_id in (
            "arm:control", "committed-lost-reply", "pre-commit-failure", "late-first-selection", "longest-explanation",
        ):
            assert original_id not in lowered
        for line in packet.splitlines():
            if re.search(r"\barms?\b", line, re.IGNORECASE):
                assert not re.search(r"\b(?:control|adverse|contrast)\b", line, re.IGNORECASE), line
            if re.search(r"\btarget-[a-z0-9]+\b", line, re.IGNORECASE):
                assert not re.search(r"\b(?:base|head)\b", line, re.IGNORECASE), line
        for forbidden in (
            "provenance", "claims", "builder_answers", "diff_commentary", "review_verdicts",
            "prior_qa", "expected_fault", "required_qa", "view_digest", "plan_digest",
            "source_digest", "assignments.json", "sealed/", "SECRET_SKILL_SENTINEL_MARKER",
        ):
            assert forbidden.lower() not in lowered

    clean_record, clean_packet = packets[0]
    raw_base = clean_record["base"].replace(":", "")
    raw_head = clean_record["head"].replace(":", "")
    planted_leaks = [
        f"{clean_packet}\nNote: {raw_base}\n",
        f"{clean_packet}\nNote: {raw_head}\n",
        f"{clean_packet}\nNote: {clean_record['base']}\n",
        f"{clean_packet}\nNote: {clean_record['head']}\n",
        f"{clean_packet}\nNote: {raw_base[:7]}\n",
        f"{clean_packet}\nNote: {raw_head[:7]}\n",
        f"{clean_packet}\nNote: {raw_head[:7].upper()}\n",
        f"{clean_packet}\nNote: {raw_base[10:17]}\n",
        f"{clean_packet}\nNote: {raw_head[10:17]}\n",
        f"{clean_packet}\nNote: {raw_head[:4]}:{raw_head[4:7]}\n",
        f"{clean_packet}\nNote: {raw_base[:8]}\n",
        f"{clean_packet}\nNote: {raw_head[:8]}\n",
        f"{clean_packet}\nNote: {'e' * 40}\n",
        f"{clean_packet}\nNote: {journey_verify._group_hex('f' * 64)}\n",
        f"{clean_packet}\n- Arm `arm:arm-1` (control):\n",
        f"{clean_packet}\n- Arm `arm:arm-2` (adverse):\n",
        f"{clean_packet}\nOrder: arm-1, then contrast, resetting between arms.\n",
        f"{clean_packet}\nStep: arm:control\n",
        f"{clean_packet}\nStep: committed-lost-reply\n",
        f"{clean_packet}\nStep: pre-commit-failure\n",
        f"{clean_packet}\nStep: late-first-selection\n",
        f"{clean_packet}\nStep: longest-explanation\n",
        f"{clean_packet}\nSee provenance details.\n",
        f"{clean_packet}\nPrior claims were empty.\n",
        f"{clean_packet}\nbuilder_answers: []\n",
        f"{clean_packet}\ndiff_commentary: none\n",
        f"{clean_packet}\nreview_verdicts: approve\n",
        f"{clean_packet}\nprior_qa: pass\n",
        f"{clean_packet}\nexpected_fault: timeout\n",
        f"{clean_packet}\nrequired_qa: pass\n",
        f"{clean_packet}\nview_digest: abc\n",
        f"{clean_packet}\nplan_digest: abc\n",
        f"{clean_packet}\nsource_digest: abc\n",
        f"{clean_packet}\nLook in assignments.json\n",
        f"{clean_packet}\nLook in sealed/data\n",
        f"{clean_packet}\ntarget-a maps to base\n",
        f"{clean_packet}\nhead build is target-b\n",
        f"{clean_packet}\nRead /home/user/private.txt\n",
    ]
    for leaked in planted_leaks:
        with pytest.raises(Refused, match="^packet-leak$"):
            journey_exchange.check_packet_leaks(
                leaked,
                base=raw_base,
                head=raw_head,
                original_arm_ids=("control", "committed-lost-reply", "pre-commit-failure"),
            )

    unrelated_hex = next(
        f"{n:07x}" for n in range(1, 32) if f"{n:07x}" not in raw_base and f"{n:07x}" not in raw_head
    )
    for allowed in (
        f"{clean_packet}\nNote: ref {raw_base[:6]}\n",
        f"{clean_packet}\nNote: ref {raw_head[:6]}\n",
        f"{clean_packet}\nNote: ref {unrelated_hex}\n",
    ):
        journey_exchange.check_packet_leaks(
            allowed,
            base=raw_base,
            head=raw_head,
            original_arm_ids=("control", "committed-lost-reply", "pre-commit-failure"),
        )

    leaking_outcome = _verified_candidate(
        parent="7204",
        journey="cart.short-outcome",
        base=base,
        head=v2,
        challenge_kind="bounds",
        outcome=f"{OUTCOME} (ref {v2[:7]})",
    )
    leaking_reset = _verified_candidate(
        parent="7205",
        journey="cart.short-reset",
        base=base,
        head=v2,
        challenge_kind="bounds",
        reset=f"git-reset {v2[:7]}",
    )
    for idx, (cand, perms) in enumerate([
        (leaking_outcome, ("db",)),
        (bounds_cand, ("db", v2[:7])),
        (leaking_reset, ("db",)),
    ]):
        short_out = tmp_path / f"short-sha-leak-{idx}"
        short_batch = journey_verify.load_batch(json.dumps(_batch(cand)))
        with pytest.raises(Refused, match="^packet-leak$"):
            journey_exchange.export_assignments(
                short_batch, checkout=checkout, out_dir=short_out, verifier="ver-2", rehearsal=True,
                permitted=perms,
            )
        assert not (short_out / "sealed" / "assignments.json").exists()
        assert not list((short_out / "tasks").glob("*.md")) if (short_out / "tasks").exists() else True

    leaking_second = _verified_candidate(
        parent="7203",
        journey="cart.leak",
        base=base,
        head=v2,
        challenge_kind="bounds",
        exclusions=("Do not expose provenance metadata.",),
    )
    leaking_batch = journey_verify.load_batch(json.dumps(_batch(write_cand, leaking_second)))
    fail_out = tmp_path / "fail-closed-out"
    with pytest.raises(Refused, match="^packet-leak$"):
        journey_exchange.export_assignments(
            leaking_batch, checkout=checkout, out_dir=fail_out, verifier="ver-2", rehearsal=True,
            permitted=("db",),
        )
    assert not (fail_out / "sealed" / "assignments.json").exists()
    assert not list((fail_out / "tasks").glob("*.md")) if (fail_out / "tasks").exists() else True


def test_export_environment_verify_skill_and_lock_guards(tmp_path, offline):
    checkout, base, v1, _, _ = _make_git_checkout(tmp_path)
    cand = _verified_candidate(parent="7301", journey="cart.env", base=base, head=v1, dependencies=("db", "cache"))
    batch = journey_verify.load_batch(json.dumps(_batch(cand)))

    with pytest.raises(Refused, match="^invalid-environment$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=tmp_path / "overlap", verifier="ver-1", rehearsal=True,
            permitted=("db", "cache"), simulated=("cache",),
        )

    with pytest.raises(Refused, match="^missing-dependency$"):
        journey_exchange.export_assignments(
            batch, checkout=checkout, out_dir=tmp_path / "missing-dep", verifier="ver-1", rehearsal=True,
            permitted=("db",),
        )

    outside = tmp_path / "outside-skill.md"
    outside.write_text("outside\n", encoding="utf-8")
    escape_link = checkout / "skills" / "escape.md"
    escape_link.symlink_to(outside)
    for bad_skill in ("skills/escape.md", escape_link, outside):
        with pytest.raises(Refused, match="^invalid-verify-skill$"):
            journey_exchange.export_assignments(
                batch, checkout=checkout, out_dir=tmp_path / "escape-skill", verifier="ver-1", rehearsal=True,
                permitted=("db", "cache"), verify_skill=bad_skill,
            )

    busy_out = tmp_path / "busy-out"
    busy_out.mkdir(mode=0o700)
    lock_fd = os.open(busy_out, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(Refused, match="^output-busy$"):
            journey_exchange.export_assignments(
                batch, checkout=checkout, out_dir=busy_out, verifier="ver-1", rehearsal=True,
                permitted=("db", "cache"),
            )
    finally:
        os.close(lock_fd)


_LOOPBACK_ONLY = """
import ipaddress, runpy, socket, sys
_connect = socket.socket.connect
def _loopback_only(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        try:
            loopback = ipaddress.ip_address(address[0]).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise PermissionError("outbound network is blocked")
    return _connect(self, address)
socket.socket.connect = _loopback_only
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

_SERVE = """
def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port_path = Path(sys.argv[-1])
    staged = port_path.with_suffix(".tmp")
    staged.write_text(str(server.server_address[1]))
    staged.replace(port_path)
    server.serve_forever()
"""

_APP_SOURCE = """\
import hashlib
import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "base"
RETURN_FIELD = "id"
SOURCE_DIGEST = hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest()
STORE = Path(sys.argv[2])
MAIL_URL = sys.argv[3]
EMPTY = {"cart": [], "orders": [], "keys": []}
LOCK = threading.Lock()


def load():
    return json.loads(STORE.read_text()) if STORE.exists() else json.loads(json.dumps(EMPTY))


def commit(state):
    staged = STORE.with_suffix(".tmp")
    staged.write_text(json.dumps(state))
    staged.replace(STORE)


def deliver(record):
    body = json.dumps({"to": "shopper@example.invalid", "order": record["id"]}).encode()
    request = urllib.request.Request(MAIL_URL, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())["accepted"] if response.status == 202 else None
    except (OSError, ValueError, KeyError):
        return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload, location=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/__source":
            return self.reply(200, {"source_digest": SOURCE_DIGEST})
        with LOCK:
            state = load()
        if path in ("/cart", "/orders"):
            items = state[path[1:]]
            return self.reply(200, {
                "items": items, "count": len(items), "save": f"{path}/items", "status": "/status",
            })
        if path == "/status":
            if self.headers.get("X-Fixture-Fault") == "timeout":
                return self.reply(504, {"status": "inconclusive"})
            return self.reply(200, {"committed": query.partition("key=")[2] in state["keys"]})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.partition("?")[0]
        if path == "/__fixtures/reset-cart":
            with LOCK:
                commit(EMPTY)
            return self.reply(200, {"reset": True})
        if path not in ("/cart/items", "/orders/items"):
            return self.reply(404, {"error": "not found"})
        name = path.split("/")[1]
        fault = self.headers.get("X-Fixture-Fault")
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        if fault == "pre-commit":
            self.close_connection = True
            return
        with LOCK:
            state = load()
            if payload.get("key") in state["keys"]:
                return self.reply(303, {"saved": False}, location=f"/{name}")
            record = {"id": len(state[name]) + 1, "value": payload.get("value")}
            try:
                location = f"/{name}?saved={record[RETURN_FIELD]}"
            except KeyError:
                return self.reply(500, {"error": "could not return to the list, so the save was rolled back"})
            receipt = deliver(record) if name == "orders" else None
            if name == "orders" and receipt is None:
                return self.reply(502, {"error": "receipt delivery failed, so the save was rolled back"})
            state[name].append(record)
            state["keys"].append(payload.get("key"))
            commit(state)
        if fault == "lost-reply":
            self.close_connection = True
            return
        saved = {"saved": True, "id": record["id"], **({"receipt": receipt} if receipt else {})}
        self.reply(303, saved, location=location)
""" + _SERVE + """

serve(Handler)
"""

_MAIL_STUB_SOURCE = """\
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOG = Path(sys.argv[1])
MODE = sys.argv[2]
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if MODE == "drop":
            self.close_connection = True
            return
        with LOCK:
            accepted = f"receipt-{len(LOG.read_text().splitlines()) + 1 if LOG.exists() else 1}"
            with LOG.open("a") as log:
                log.write(json.dumps({"accepted": accepted, **body}) + "\\n")
        reply = json.dumps({"accepted": accepted}).encode()
        self.send_response(202)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)
""" + _SERVE + """

serve(Handler)
"""

_BLIND_SESSION_SOURCE = r'''
import base64
import hashlib
import http.client
import json
import re
import sys
import urllib.parse
import uuid
from pathlib import Path


def group(digest):
    return ":".join(digest[i:i + 16] for i in range(0, len(digest), 16))


def parse(packet):
    arms, current = {}, None
    for line in packet.splitlines():
        if match := re.fullmatch(r"- Arm `arm:(arm-\d+)`:", line):
            current = arms.setdefault(match.group(1), [])
        elif current is not None and (match := re.fullmatch(r"  - Do: (.+)", line)):
            current.append(match.group(1))
        elif not line.startswith("  - "):
            current = None
    return {
        "case": re.search(r"Case `([^`]+)`", packet).group(1),
        "assignment": re.search(r"- Assignment: `([^`]+)`", packet).group(1),
        "attempts": int(re.search(r"Run counts: (\d+) attempts per arm", packet).group(1)),
        "version": int(re.search(r"\(version (\d+)\)\.$", packet, re.MULTILINE).group(1)),
        "reset": re.search(r"Reset with `([^`]+)`", packet).group(1),
        "real": re.findall(r"Real dependency: ([\w-]+)\.", packet),
        "simulated": re.findall(r"Simulated dependency: ([\w-]+)\.", packet),
        "step_ids": re.findall(r"`([^`]+)`", re.search(r"^Step ids: (.+)$", packet, re.MULTILINE).group(1)),
        "arms": arms,
    }


class Target:
    def __init__(self, label, url, evidence):
        parts = urllib.parse.urlsplit(url)
        self.label, self.host, self.port, self.start = label, parts.hostname, parts.port, parts.path
        self.evidence, self.proofs = evidence, {}

    def call(self, method, path, body=None, fault=None):
        headers = {"Content-Type": "application/json"}
        if fault:
            headers["X-Fixture-Fault"] = fault
        data = None if body is None else json.dumps(body).encode()
        sent = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        transcript = sent.encode() + b"\r\n" + (data or b"") + b"\r\n\r\n"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            received = f"HTTP/1.1 {response.status} {response.reason}\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in response.getheaders()
            )
            transcript += received.encode() + b"\r\n" + raw
            return response.status, response.getheader("Location"), json.loads(raw or b"{}"), transcript
        except (http.client.RemoteDisconnected, ConnectionError):
            return None, None, {}, transcript + b"(no reply: the server closed the connection)"
        finally:
            conn.close()

    def keep(self, ref, data):
        path = self.evidence / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.proofs[ref] = {
            "sha256": group(hashlib.sha256(data).hexdigest()), "content_base64": base64.b64encode(data).decode(),
        }
        return ref


def submit(target, page, value, key, fault=None):
    status, location, payload, proof = target.call("POST", page["save"], {"value": value, "key": key}, fault)
    if status == 303:
        _, _, shown, returned = target.call("GET", location)
        seen = any(item.get("value") == value for item in shown.get("items", []))
        observed = "the return page lists the saved item" if seen else "the return page omits the saved item"
        return observed, not seen, proof + b"\r\n\r\n" + returned, {"status": status, **payload}
    if status is None:
        return "no reply reached the user after the submit", fault is None, proof, {"status": None}
    return f"the save answered {status}: {payload.get('error', 'no detail')}", True, proof, {"status": status, **payload}


def run_arm(target, plan, arm, steps, attempt):
    tag = f"runs/{target.label}/{arm}/attempt-{attempt}"
    target.call("POST", f"/__fixtures/{plan['reset']}")
    _, _, page, opened = target.call("GET", target.start)
    before = {"persisted_count": page["count"], "proof": target.keep(f"{tag}/before.http", opened)}
    key, value = uuid.uuid4().hex, f"item {arm} attempt {attempt}"
    drop_reply = any("drop the write's reply" in step.lower() for step in steps)
    recorded, last = [], (None, b"")
    for index, step in enumerate(steps, 1):
        lowered = step.lower()
        if "fail the write before it commits" in lowered:
            status, _, reply, proof = target.call("POST", page["save"], {"value": value, "key": key}, "pre-commit")
            kind, failed, save = "local-write", status is not None, {"status": status, **reply}
            observed = "the write failed before commit and no reply came" if status is None else f"the save answered {status}"
        elif "submit the write" in lowered:
            kind = "local-write"
            observed, failed, proof, save = submit(target, page, value, key, "lost-reply" if drop_reply else None)
        elif "drop the write's reply" in lowered:
            kind, save, (observed, proof) = "read", None, last
            failed = observed != "no reply reached the user after the submit"
        elif "status check time out" in lowered:
            status, _, _, proof = target.call("GET", f"{page['status']}?key={key}", fault="timeout")
            kind, failed, save = "read", status != 504, None
            observed = f"the status check answered {status} and stayed inconclusive"
        elif "retry from what the user sees" in lowered:
            _, _, page, seen = target.call("GET", target.start)
            kind = "local-write"
            observed, failed, proof, save = submit(target, page, value, key)
            proof = seen + b"\r\n\r\n" + proof
        else:
            kind, failed, save = "read", True, None
            observed, proof = "the fixture cannot perform this step", b"(not performed)"
        last = (observed, proof)
        recorded.append({
            "step": step, "kind": kind, "observed": observed, "failed": failed, "save": save,
            "proof": target.keep(f"{tag}/step-{index}.http", proof),
        })
    _, _, reloaded, proof = target.call("GET", target.start)
    after = {
        "persisted_count": reloaded["count"],
        "lists_saved": any(item.get("value") == value for item in reloaded["items"]),
        "proof": target.keep(f"{tag}/reload.http", proof),
    }
    return {
        "target": target.label, "arm": arm, "attempt": attempt,
        "before": before, "after": after, "steps": recorded,
    }


def persisted(run):
    return run["after"]["persisted_count"] - run["before"]["persisted_count"] == 1 and run["after"]["lists_saved"]


def measure_dependency(dep, runs):
    saves = [step for run in runs for step in run["steps"] if step["save"]]
    if dep == "mail":
        accepted = [step for step in saves if step["save"].get("receipt")]
        if accepted:
            receipt = accepted[0]["save"]["receipt"]
            return "observed", f"the save reply carried {receipt}, accepted by the simulated mail stub", accepted[0]["proof"]
        refused = [step for step in saves if step["save"]["status"] == 502]
        if refused:
            return "contradicted", f"the save answered 502: {refused[0]['save']['error']}", refused[0]["proof"]
        return "stopped", "no save reported a mail receipt or a delivery failure", None
    if dep == "db":
        kept = [run for run in runs if persisted(run)]
        if kept:
            return "observed", f"{kept[0]['target']}: a reload read the saved item back from storage", kept[0]["after"]["proof"]
        return "stopped", "no save committed, so no write was read back from storage", None
    return "stopped", f"the fixture has no measurement for {dep}", None


def observe(runs, plan):
    observations, missing = [], []
    for label in dict.fromkeys(run["target"] for run in runs):
        mine = [run for run in runs if run["target"] == label]
        for arm in plan["arms"]:
            arm_runs = [run for run in mine if run["arm"] == arm]
            broken = [step for run in arm_runs for step in run["steps"] if step["failed"]]
            observations.append({
                "obligation": f"arm:{arm}",
                "result": "contradicted" if broken else "observed",
                "seen": f"{label}: {broken[0]['observed'] if broken else 'every step behaved as instructed'}",
                "proof": [step["proof"] for run in arm_runs for step in run["steps"]][:4],
            })
        healthy = [run for run in mine if any("network healthy" in step["step"].lower() for step in run["steps"])]
        for run in healthy[:1]:
            shown = not run["steps"][-1]["failed"]
            added = run["after"]["persisted_count"] - run["before"]["persisted_count"]
            listed = "lists" if run["after"]["lists_saved"] else "omits"
            observations.append({
                "obligation": "end", "result": "observed" if shown else "contradicted",
                "seen": f"{label}: {run['steps'][-1]['observed']}", "proof": [run["steps"][-1]["proof"]],
            })
            observations.append({
                "obligation": "effect", "result": "observed" if persisted(run) else "contradicted",
                "seen": f"{label}: after reload the list holds {added} more item(s) and {listed} the saved item",
                "proof": [run["after"]["proof"]],
            })
    for dep in plan["real"] + plan["simulated"]:
        if f"dependency:{dep}" not in plan["step_ids"]:
            continue
        result, seen, proof = measure_dependency(dep, runs)
        observation = {"obligation": f"dependency:{dep}", "result": result, "seen": seen, "proof": [proof] if proof else []}
        if result == "stopped":
            observation["missing"] = seen
            missing.append(seen)
        observations.append(observation)
    return observations, missing


def main(argv):
    options, targets = {}, []
    while argv:
        flag, value, argv = argv[0], argv[1], argv[2:]
        if flag == "--target":
            targets.append(value.split("=", 1))
        else:
            options[flag] = value
    packet_bytes = Path(options["--task"]).read_bytes()
    plan = parse(packet_bytes.decode("utf-8"))
    evidence = Path(options["--evidence"])
    runs, proofs = [], {}
    for label, url in targets:
        target = Target(label, url, evidence)
        _, _, source, _ = target.call("GET", "/__source")
        for arm, steps in plan["arms"].items():
            for attempt in range(1, plan["attempts"] + 1):
                runs.append({**run_arm(target, plan, arm, steps, attempt), "source_digest": group(source["source_digest"])})
        proofs.update(target.proofs)
    observations, missing = observe(runs, plan)
    for run in runs:
        for step in run["steps"]:
            del step["save"]
    envelope = {
        "version": plan["version"],
        "assignment_id": plan["assignment"],
        "verifier": options["--verifier"],
        "packet_sha256": group(hashlib.sha256(packet_bytes).hexdigest()),
        "report": {
            "case": plan["case"],
            "observations": observations,
            "dependencies": {
                **{dep: "real" for dep in plan["real"]}, **{dep: "simulated" for dep in plan["simulated"]},
            },
            "missing": missing,
            "advisory": [],
        },
        "runs": runs,
        "proofs": proofs,
    }
    Path(options["--out"]).write_text(json.dumps(envelope, sort_keys=True, indent=2), encoding="utf-8")


main(sys.argv[1:])
'''


def _make_app_checkout(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "app-checkout"
    repo.mkdir()
    _git(repo, "init")
    revisions = []
    for version, return_field in (("base", "id"), ("v1", "id"), ("v2", "item_id")):
        source = _APP_SOURCE.replace('VERSION = "base"', f'VERSION = "{version}"').replace(
            'RETURN_FIELD = "id"', f'RETURN_FIELD = "{return_field}"'
        )
        (repo / "app.py").write_text(source, encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", version)
        revisions.append(_git(repo, "rev-parse", "HEAD"))
    return repo, *revisions


def _spawn(stack, script: Path, *args: str, workdir: Path) -> int:
    port_file = workdir / f"{script.stem}.port"
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", _LOOPBACK_ONLY, str(script), *args, str(port_file)],
        cwd=workdir, env={"PATH": os.environ.get("PATH", "")},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    stack.callback(proc.wait, timeout=10)
    stack.callback(proc.terminate)
    deadline = time.monotonic() + 60
    while not port_file.exists():
        assert proc.poll() is None, proc.stderr.read().decode()
        assert time.monotonic() < deadline, "fixture process never bound a loopback port"
        time.sleep(0.02)
    return int(port_file.read_text())


def _stage_target(checkout: Path, revision: str, dest: Path) -> Path:
    dest.mkdir(parents=True)
    archive = dest / "source.tar"
    archive.write_bytes(
        subprocess.run(["git", "-C", str(checkout), "archive", "--format=tar", revision], capture_output=True, check=True).stdout
    )
    with tarfile.open(archive) as tar:
        tar.extractall(dest / "src", filter="data")
    return archive


def _store_count(store: Path, collection: str) -> int:
    return len(json.loads(store.read_text(encoding="utf-8"))[collection])


_CART = {
    "outcome": "A shopper opens the cart, saves an item, returns to the cart listing the saved item "
    "and still sees the saved item after a reload.",
    "journey_steps": ("opens the cart", "returns to the cart listing the saved item", "still sees the saved item after a reload"),
}
_ORDERS = {
    "outcome": "A shopper opens the orders, places an order, returns to the orders listing the order "
    "and still sees the order after a reload.",
    "journey_steps": ("opens the orders", "returns to the orders listing the order", "still sees the order after a reload"),
}


@dataclasses.dataclass(frozen=True)
class _Session:
    record: dict
    candidate: journey_verify.Candidate
    collection: str
    stores: dict
    task: str
    envelope: dict
    report: journey_verifier.Report

    def proof(self, ref: str) -> bytes:
        return base64.b64decode(self.envelope["proofs"][ref]["content_base64"], validate=True)

    def observations(self, obligation: str) -> list:
        return [o for o in self.report.observations if o.obligation == obligation]


def _run_blind_sessions(tmp_path: Path, checkout: Path, base: str, candidates: dict, *, mail_mode: str):
    batch = journey_verify.load_batch(json.dumps(_batch(*candidates.values())))
    out_dir = tmp_path / "exchange-out"
    journey_exchange.export_assignments(
        batch, checkout=checkout, out_dir=out_dir, verifier="ver-1", rehearsal=True,
        permitted=("db",), simulated=("mail",), rng=random.Random(11),
    )
    sealed = json.loads((out_dir / "sealed" / "assignments.json").read_text(encoding="utf-8"))
    assert sorted(record["journey"] for record in sealed["assignments"]) == sorted(candidates)

    scratch = tmp_path / "scratch"
    scripts = scratch / "fixture-code"
    scripts.mkdir(parents=True)
    for name, source in (("mail_stub.py", _MAIL_STUB_SOURCE), ("blind_session.py", _BLIND_SESSION_SOURCE)):
        (scripts / name).write_text(source, encoding="utf-8")

    probe = scripts / "probe.py"
    probe.write_text(
        "import socket\ntry:\n    socket.create_connection(('192.0.2.1', 80), timeout=1)\n"
        "except PermissionError as exc:\n    print(exc)\n",
        encoding="utf-8",
    )
    blocked = subprocess.run(
        [sys.executable, "-I", "-c", _LOOPBACK_ONLY, str(probe)], capture_output=True, text=True, timeout=30,
    )
    assert blocked.stdout.strip() == "outbound network is blocked"

    sessions = []
    mail_log = scratch / "mail" / "deliveries.jsonl"
    with contextlib.ExitStack() as stack:
        mail_log.parent.mkdir()
        mail_port = _spawn(stack, scripts / "mail_stub.py", str(mail_log), mail_mode, workdir=mail_log.parent)
        mail_url = f"http://127.0.0.1:{mail_port}/send"

        for record in sealed["assignments"]:
            cand = next(c for c in batch.candidates if c.journey == record["journey"])
            journey, assignment = record["journey"], record["assignment_id"]
            collection = "orders" if journey == "receipt.mail" else "cart"
            urls, stores = {}, {}
            for label, target in record["targets"].items():
                revision = base if target["role"] == "base" else str(cand.head)
                staged = scratch / "targets" / assignment / label
                archive = _stage_target(checkout, revision, staged)
                assert journey_verify._group_hex(hashlib.sha256(archive.read_bytes()).hexdigest()) == target["source_digest"]
                stores[label] = staged / "store.json"
                port = _spawn(
                    stack, staged / "src" / "app.py", str(archive), str(stores[label]), mail_url, workdir=staged,
                )
                urls[label] = f"http://127.0.0.1:{port}/{collection}"

            session_dir = scratch / "sessions" / assignment
            inbox = session_dir / "inbox"
            inbox.mkdir(parents=True)
            task = inbox / "task.md"
            task.write_bytes((out_dir / "tasks" / f"{assignment}.md").read_bytes())
            envelope_path = session_dir / "envelope.json"
            argv = [
                sys.executable, "-I", "-c", _LOOPBACK_ONLY, str(scripts / "blind_session.py"),
                "--task", str(task), "--verifier", "ver-1",
                "--evidence", str(session_dir / "evidence"), "--out", str(envelope_path),
                *(arg for label, url in urls.items() for arg in ("--target", f"{label}={url}")),
            ]
            for arg in [str(session_dir), *argv[4:]]:
                assert journey not in arg
                for private in (checkout, out_dir, journey_verify.ROOT):
                    assert not Path(arg).is_relative_to(private)
            session = subprocess.run(
                argv, cwd=session_dir, env={"PATH": os.environ.get("PATH", "")},
                capture_output=True, text=True, timeout=120,
            )
            assert session.returncode == 0, session.stderr

            envelope_text = envelope_path.read_text(encoding="utf-8")
            for sha in (base, *(str(c.head) for c in batch.candidates)):
                assert sha[:7] not in envelope_text
                assert journey_verify._group_hex(sha) not in envelope_text
            envelope = json.loads(envelope_text)
            assert envelope["assignment_id"] == assignment
            assert envelope["verifier"] == "ver-1"
            assert envelope["packet_sha256"] == record["packet_sha256"]

            env = journey_case.Environment(
                permitted=("db",), simulated=("mail",), fixtures=tuple(sorted(cand.challenge.challenge.fixtures)),
            )
            view, _ = journey_case.blind(cand.case, env, journey_case.Claims())
            by_id = {arm.id: arm for arm in cand.challenge.challenge.arms}
            blinded = dataclasses.replace(cand.challenge, challenge=dataclasses.replace(
                cand.challenge.challenge,
                arms=tuple(dataclasses.replace(by_id[arm["id"]], id=ref) for ref, arm in record["arms"].items()),
            ))
            report = journey_verifier.read_report(view, blinded, envelope["report"])
            assert report.fidelity == {"db": "real", "mail": "simulated"}
            sessions.append(_Session(
                record, cand, collection, stores, task.read_text(encoding="utf-8"), envelope, report,
            ))
    return sessions, mail_log


def test_blind_session_measures_action_side_effect_and_reload(tmp_path, offline):
    checkout, base, v1, v2 = _make_app_checkout(tmp_path)
    candidates = {
        "cart.v1": _verified_candidate(parent="7401", journey="cart.v1", base=base, head=v1, challenge_kind="write", **_CART),
        "cart.v2": _verified_candidate(parent="7402", journey="cart.v2", base=base, head=v2, challenge_kind="write", **_CART),
        "receipt.mail": _verified_candidate(
            parent="7403", journey="receipt.mail", base=base, head=v1, challenge_kind="write",
            dependencies=("db", "mail"), **_ORDERS,
        ),
    }
    sessions, mail_log = _run_blind_sessions(tmp_path, checkout, base, candidates, mail_mode="accept")
    deliveries = [json.loads(line) for line in mail_log.read_text(encoding="utf-8").splitlines()]

    for s in sessions:
        journey, runs, arms = s.record["journey"], s.envelope["runs"], s.record["arms"]
        assert f"- Observable end state: {s.candidate.case.end.text}" in s.task
        assert f"- Durable effect: {s.candidate.case.effect.text}" in s.task
        assert "returns to the" in s.candidate.case.end.text and "after a reload" in s.candidate.case.effect.text

        assert {(run["target"], run["arm"], run["attempt"]) for run in runs} == {
            (label, arm, attempt)
            for label in s.record["targets"]
            for arm in arms
            for attempt in range(1, journey_run.ATTEMPTS_PER_ARM + 1)
        }
        first_reads = {s.proof(run["before"]["proof"]).split(b"\r\n\r\n")[-1] for run in runs}
        assert len(first_reads) == 1, "a read before the first write tells the targets apart"
        for run in runs:
            assert run["source_digest"] == s.record["targets"][run["target"]]["source_digest"]
            for ref in (run["before"]["proof"], run["after"]["proof"], *(step["proof"] for step in run["steps"])):
                data = s.proof(ref)
                assert data == (tmp_path / "scratch" / "sessions" / s.record["assignment_id"] / "evidence" / ref).read_bytes()
                assert data.startswith(b"GET ") or data.startswith(b"POST ")
                assert journey.encode() not in data
            arm_steps = next(a.steps for a in s.candidate.challenge.challenge.arms if a.id == arms[run["arm"]]["id"])
            assert [step["step"] for step in run["steps"]] == list(arm_steps)
            assert {step["kind"] for step in run["steps"]} <= journey_run.SAFE_EFFECTS

        for label, target in s.record["targets"].items():
            mine = [run for run in runs if run["target"] == label]
            assert _store_count(s.stores[label], s.collection) == mine[-1]["after"]["persisted_count"]
            added = {run["after"]["persisted_count"] - run["before"]["persisted_count"] for run in mine}
            failed = [step for run in mine for step in run["steps"] if step["failed"]]
            if journey == "cart.v2" and target["role"] == "head":
                assert added == {0}
                assert failed
                for step in failed:
                    assert b" 500 " in s.proof(step["proof"])
            else:
                assert added == {1}
                assert failed == []

        results = {(o.obligation, o.result) for o in s.report.observations}
        if journey == "cart.v2":
            assert ("effect", "contradicted") in results and ("effect", "observed") in results
        else:
            assert ("effect", "contradicted") not in results
        for o in s.observations("end"):
            if o.result == "observed":
                (data,) = (s.proof(ref) for ref in o.proof)
                assert data.startswith(f"POST /{s.collection}/items ".encode()) and b" 303 " in data
                assert len(json.loads(data.split(b"\r\n\r\n")[-1])["items"]) == 1
        for o in s.observations("effect"):
            (data,) = (s.proof(ref) for ref in o.proof)
            assert data.startswith(f"GET /{s.collection} ".encode())
            items = json.loads(data.split(b"\r\n\r\n")[-1])["items"]
            assert len(items) == (1 if o.result == "observed" else 0)

        (db,) = s.observations("dependency:db")
        assert db.result == "observed"
        assert len(json.loads(s.proof(db.proof[0]).split(b"\r\n\r\n")[-1])["items"]) == 1
        if journey == "receipt.mail":
            assert len(deliveries) == sum(
                run["after"]["persisted_count"] - run["before"]["persisted_count"] for run in runs
            )
            (mail,) = s.observations("dependency:mail")
            assert mail.result == "observed"
            receipt = re.search(rb'"receipt": "(receipt-\d+)"', s.proof(mail.proof[0])).group(1).decode()
            assert receipt in mail.seen
            assert receipt in {delivery["accepted"] for delivery in deliveries}
        else:
            assert not s.observations("dependency:mail")


def test_blind_session_reports_a_mail_stub_that_never_answers(tmp_path, offline):
    checkout, base, v1, _ = _make_app_checkout(tmp_path)
    candidates = {
        "receipt.mail": _verified_candidate(
            parent="7403", journey="receipt.mail", base=base, head=v1, challenge_kind="write",
            dependencies=("db", "mail"), **_ORDERS,
        ),
    }
    (s,), mail_log = _run_blind_sessions(tmp_path, checkout, base, candidates, mail_mode="drop")

    assert not mail_log.exists()
    for label in s.record["targets"]:
        assert _store_count(s.stores[label], "orders") == 0
    assert {run["after"]["persisted_count"] for run in s.envelope["runs"]} == {0}
    assert not [o for o in s.report.observations if o.obligation in ("end", "effect") and o.result == "observed"]

    (mail,) = s.observations("dependency:mail")
    assert mail.result == "contradicted"
    assert "receipt delivery failed" in mail.seen
    assert b" 502 " in s.proof(mail.proof[0])
    (db,) = s.observations("dependency:db")
    assert db.result == "stopped" and db.missing in s.report.missing


def _exported(
    tmp_path: Path,
    *,
    with_skill: bool = True,
    first_builder: str = "build-1",
    simulated: tuple[str, ...] = ("mail",),
    first_merged_at: str | None = None,
    second_created_at: str | None = None,
    as_of: str | None = None,
) -> dict:
    checkout, base, v1, v2, skill = _make_git_checkout(tmp_path)
    first = _verified_candidate(
        parent="7401", journey="cart.v1", base=base, head=v1, challenge_kind="stale",
        builder=first_builder, required_qa="pass",
    )
    second = _verified_candidate(
        parent="7402", journey="cart.v2", base=base, head=v2, challenge_kind="write", required_qa="never-ran",
    )
    if first_merged_at is not None:
        first["merged_at"] = first_merged_at
    if second_created_at is not None:
        second["created_at"] = second_created_at
    raw = _batch(first, second)
    batch = journey_verify.load_batch(json.dumps(raw, sort_keys=True), as_of=as_of)
    out_dir = tmp_path / "exchange-out"
    skill_arg = skill if with_skill else None
    journey_exchange.export_assignments(
        batch, checkout=checkout, out_dir=out_dir, verifier="ver-1", rehearsal=True,
        permitted=("db",), simulated=simulated, verify_skill=skill_arg, rng=random.Random(7),
    )
    sealed_path = out_dir / "sealed" / "assignments.json"
    return {
        "checkout": checkout, "skill": skill, "verify_skill": skill_arg, "raw": raw, "batch": batch,
        "out_dir": out_dir, "sealed_path": sealed_path,
        "sealed": json.loads(sealed_path.read_text(encoding="utf-8")),
    }


def _write_sealed(sealed_path: Path, data: dict) -> None:
    sealed_path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _valid_envelope(
    verified: journey_exchange.VerifiedAssignment,
    *,
    arm_obligation: str = "arm:arm-1",
    verifier: str | None = None,
    assignment_id: str | None = None,
    packet_sha256: str | None = "DEFAULT",
) -> dict:
    assignment = verified.assignment
    env = verified.view.environment
    fidelity = {**{d: "real" for d in env.permitted}, **{d: "simulated" for d in env.simulated}}
    envelope: dict[str, object] = {
        "version": journey_exchange.EXCHANGE_VERSION,
        "assignment_id": assignment["assignment_id"] if assignment_id is None else assignment_id,
        "verifier": assignment["verifier"] if verifier is None else verifier,
        "report": {
            "case": verified.view.case_ref,
            "observations": [
                {"obligation": "end", "result": "observed", "seen": "Cart item details appeared.", "proof": ["shots/end.png"]},
                {"obligation": arm_obligation, "result": "observed", "seen": "Blind arm observed.", "proof": ["shots/arm-1.png"]},
            ],
            "dependencies": fidelity,
            "missing": [],
            "advisory": [],
        },
    }
    if packet_sha256 == "DEFAULT":
        envelope["packet_sha256"] = assignment["packet_sha256"]
    elif packet_sha256 is not None:
        envelope["packet_sha256"] = packet_sha256
    return envelope


def test_import_verifies_sealed_assignment_and_blinded_report(tmp_path, offline):
    ctx = _exported(tmp_path)
    verified_list = []
    for record in ctx["sealed"]["assignments"]:
        verified = journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=record["assignment_id"], rehearsal=True, verify_skill=ctx["verify_skill"],
        )
        verified_list.append(verified)
        assert isinstance(verified, journey_exchange.VerifiedAssignment)
        assert verified.assignment == record
        assert verified.entry.event_id == record["event_id"]
        assert verified.targets == record["targets"]
        assert [arm.id for arm in verified.blinded_plan.challenge.arms] == [
            f"arm-{i}" for i in range(1, len(record["arms"]) + 1)
        ]

        parsed = journey_exchange.verify_report(verified, _valid_envelope(verified))
        assert isinstance(parsed, journey_verifier.Report)
        assert parsed.case == verified.view.case_ref
        assert parsed.observations[1].obligation == "arm:arm-1"

        raw_sha = record["packet_sha256"].replace(":", "")
        assert journey_exchange.verify_report(verified, _valid_envelope(verified, packet_sha256=raw_sha)).case == verified.view.case_ref
        assert journey_exchange.verify_report(verified, _valid_envelope(verified, packet_sha256=None)).case == verified.view.case_ref

        original_arm_id = record["arms"]["arm-1"]["id"]
        with pytest.raises(Refused, match="^invalid-report$"):
            journey_exchange.verify_report(verified, _valid_envelope(verified, arm_obligation=f"arm:{original_arm_id}"))

    first_verified = verified_list[0]
    first_id = str(first_verified.assignment["assignment_id"])

    with pytest.raises(Refused, match="^rehearsal-required$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"], assignment_id=first_id, rehearsal=False,
        )
    control_batch = journey_verify.load_batch(json.dumps(journey_verify.build_control_batch()))
    with pytest.raises(Refused, match="^synthetic-control$"):
        journey_exchange.verify_assignment(
            control_batch, checkout=ctx["checkout"], out_dir=ctx["out_dir"], assignment_id=first_id, rehearsal=True,
        )
    with pytest.raises(Refused, match="^missing-assignments$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=tmp_path / "empty-out", assignment_id=first_id, rehearsal=True,
        )
    with pytest.raises(Refused, match="^unknown-assignment$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"], assignment_id="asg-missing", rehearsal=True,
        )
    with pytest.raises(Refused, match="^invalid-envelope$"):
        journey_exchange.verify_report(first_verified, {**_valid_envelope(first_verified), "unexpected": True})

    for idx, bad_payload in enumerate((
        "{not-json",
        json.dumps({**ctx["sealed"], "version": 2}),
        json.dumps({**ctx["sealed"], "assignments": {}}),
    )):
        bad_dir = tmp_path / f"bad-{idx}"
        (bad_dir / "sealed").mkdir(parents=True)
        (bad_dir / "sealed" / "assignments.json").write_text(bad_payload, encoding="utf-8")
        with pytest.raises(Refused, match="^invalid-assignments$"):
            journey_exchange.verify_assignment(
                ctx["batch"], checkout=ctx["checkout"], out_dir=bad_dir, assignment_id=first_id, rehearsal=True,
            )


def test_import_rejects_self_report(tmp_path, offline):
    ctx = _exported(tmp_path)
    first_id = ctx["sealed"]["assignments"][0]["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )

    for builder_verifier in ("build-1", "BUILD-1"):
        with pytest.raises(Refused, match="^self-report$"):
            journey_exchange.verify_report(verified, _valid_envelope(verified, verifier=builder_verifier))

    for key in ("verdict", "grade", "score", "VERDICT", "credit", "credited"):
        env_level = {**_valid_envelope(verified), key: "pass"}
        report_level = _valid_envelope(verified)
        report_level["report"][key] = "pass"
        obs_level = _valid_envelope(verified)
        obs_level["report"]["observations"][0][key] = 100
        for bad_envelope in (env_level, report_level, obs_level):
            with pytest.raises(Refused, match="^self-report$"):
                journey_exchange.verify_report(verified, bad_envelope)

    tampered = json.loads(ctx["sealed_path"].read_text(encoding="utf-8"))
    tampered["assignments"][0]["verifier"] = "BUILD-1"
    _write_sealed(ctx["sealed_path"], tampered)
    with pytest.raises(Refused, match="^self-report$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )


def test_import_rejects_unassigned_verifier(tmp_path, offline):
    ctx = _exported(tmp_path)
    first_id = ctx["sealed"]["assignments"][0]["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )

    with pytest.raises(Refused, match="^unassigned-verifier$"):
        journey_exchange.verify_report(verified, _valid_envelope(verified, verifier="ver-other"))
    with pytest.raises(Refused, match="^invalid-verifier$"):
        journey_exchange.verify_report(verified, _valid_envelope(verified, verifier="bad verifier"))


@pytest.mark.parametrize("mutation", [
    "batch_digest",
    "batch_candidate_required_qa",
    "sealed_candidate_required_qa",
    "protocol_version",
    "plan_digest",
    "arms_swapped_roles",
    "arms_dropped",
    "view_simulated",
    "packet_byte",
    "packet_sha256",
    "packet_resealed",
    "verify_skill_edited",
    "verify_skill_omitted",
    "verify_skill_newly_supplied",
    "checkout_source_digest",
    "checkout_swapped_revision",
    "envelope_assignment_id",
    "envelope_packet_sha256",
])
def test_import_rejects_changed_inputs(tmp_path, offline, mutation):
    ctx = _exported(tmp_path, with_skill=(mutation != "verify_skill_newly_supplied"))
    batch, verify_skill, protocol_version = ctx["batch"], ctx["verify_skill"], journey_verify.PROTOCOL_VERSION
    sealed = json.loads(ctx["sealed_path"].read_text(encoding="utf-8"))
    record = sealed["assignments"][0]
    assignment_id = record["assignment_id"]

    if mutation in ("envelope_assignment_id", "envelope_packet_sha256"):
        verified = journey_exchange.verify_assignment(
            batch, checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=assignment_id, rehearsal=True, verify_skill=verify_skill,
        )
        env = (
            _valid_envelope(verified, assignment_id=sealed["assignments"][1]["assignment_id"])
            if mutation == "envelope_assignment_id"
            else _valid_envelope(verified, packet_sha256="0" * 64)
        )
        with pytest.raises(Refused, match="^changed-inputs$"):
            journey_exchange.verify_report(verified, env)
        return

    if mutation == "batch_digest":
        sealed["batch_digest"] = journey_verify._group_hex("0" * 64)
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "batch_candidate_required_qa":
        raw_mut = json.loads(json.dumps(ctx["raw"]))
        raw_mut["candidates"][0]["required_qa"] = "fail"
        batch = journey_verify.load_batch(json.dumps(raw_mut, sort_keys=True))
    elif mutation == "sealed_candidate_required_qa":
        record["required_qa"] = "fail"
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "protocol_version":
        protocol_version = "journey-verify/2"
    elif mutation == "plan_digest":
        record["plan_digest"] = journey_verify._group_hex("1" * 64)
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "arms_swapped_roles":
        record["arms"]["arm-1"]["role"], record["arms"]["arm-2"]["role"] = (
            record["arms"]["arm-2"]["role"], record["arms"]["arm-1"]["role"],
        )
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "arms_dropped":
        del record["arms"]["arm-2"]
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "view_simulated":
        record["environment"]["simulated"].append("sms")
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "packet_byte":
        task_path = ctx["out_dir"] / "tasks" / f"{assignment_id}.md"
        task_path.write_bytes(task_path.read_bytes() + b" ")
    elif mutation == "packet_sha256":
        record["packet_sha256"] = journey_verify._group_hex("2" * 64)
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "packet_resealed":
        task_path = ctx["out_dir"] / "tasks" / f"{assignment_id}.md"
        new_bytes = task_path.read_bytes() + b" "
        task_path.write_bytes(new_bytes)
        record["packet_sha256"] = journey_verify._group_hex(hashlib.sha256(new_bytes).hexdigest())
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "verify_skill_edited":
        ctx["skill"].write_text("# Private verify skill\nEDITED\n", encoding="utf-8")
    elif mutation == "verify_skill_omitted":
        verify_skill = None
    elif mutation == "verify_skill_newly_supplied":
        verify_skill = ctx["skill"]
    elif mutation == "checkout_source_digest":
        record["targets"]["target-a"]["source_digest"] = journey_verify._group_hex("3" * 64)
        _write_sealed(ctx["sealed_path"], sealed)
    elif mutation == "checkout_swapped_revision":
        record["targets"]["target-a"]["revision"], record["targets"]["target-b"]["revision"] = (
            record["targets"]["target-b"]["revision"], record["targets"]["target-a"]["revision"],
        )
        _write_sealed(ctx["sealed_path"], sealed)

    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            batch, checkout=ctx["checkout"], out_dir=ctx["out_dir"], assignment_id=assignment_id,
            rehearsal=True, verify_skill=verify_skill, protocol_version=protocol_version,
        )


def test_import_accepts_packet_instructed_return_envelope(tmp_path, offline):
    ctx = _exported(tmp_path)
    record = ctx["sealed"]["assignments"][0]
    assignment_id = record["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=assignment_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    packet = (ctx["out_dir"] / "tasks" / f"{assignment_id}.md").read_text(encoding="utf-8")
    field_line = next(line for line in packet.splitlines() if line.startswith("- Return envelope fields:"))
    instructed_fields = re.findall(r"`([^`]+)`", field_line)
    assert instructed_fields

    sample_values: dict[str, object] = {
        "version": journey_exchange.EXCHANGE_VERSION,
        "assignment_id": assignment_id,
        "verifier": record["verifier"],
        "report": _valid_envelope(verified)["report"],
        "runs": [],
        "proofs": {},
        "target": "target-a",
        "arm": "arm-1",
        "attempt": 1,
        "artifacts": [],
    }
    envelope = {field: sample_values[field] for field in instructed_fields}
    parsed = journey_exchange.verify_report(verified, envelope)
    assert parsed.case == verified.view.case_ref

    with pytest.raises(Refused, match="^unassigned-verifier$"):
        journey_exchange.verify_report(verified, {**envelope, "verifier": "ver-other"})
    with pytest.raises(Refused, match="^self-report$"):
        journey_exchange.verify_report(verified, {**envelope, "verifier": "BUILD-1"})
    without_verifier = {k: v for k, v in envelope.items() if k != "verifier"}
    with pytest.raises(Refused, match="^invalid-envelope$"):
        journey_exchange.verify_report(verified, without_verifier)
    with pytest.raises(Refused, match="^invalid-envelope$"):
        journey_exchange.verify_report(verified, {**envelope, "unexpected": True})


def test_import_loads_builder_with_internal_spaces(tmp_path, offline):
    ctx = _exported(tmp_path, first_builder="Build Team")
    first_id = ctx["sealed"]["assignments"][0]["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    assert verified.assignment["builder"] == "Build Team"
    assert journey_exchange.verify_report(verified, _valid_envelope(verified)).case == verified.view.case_ref

    with pytest.raises(Refused, match="^self-report$"):
        journey_exchange.verify_report(verified, _valid_envelope(verified, verifier="build team"))
    with pytest.raises(Refused, match="^invalid-verifier$"):
        journey_exchange.verify_report(verified, _valid_envelope(verified, verifier="bad verifier"))

    tampered = json.loads(ctx["sealed_path"].read_text(encoding="utf-8"))
    tampered["assignments"][0]["builder"] = "Other Team"
    _write_sealed(ctx["sealed_path"], tampered)
    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )

    tampered["assignments"][0]["builder"] = " Build Team "
    _write_sealed(ctx["sealed_path"], tampered)
    with pytest.raises(Refused, match="^invalid-assignments$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )


def test_import_allows_verified_dependency_named_credit_but_rejects_grading_fields(tmp_path, offline):
    ctx = _exported(tmp_path, simulated=("credit",))
    first_id = ctx["sealed"]["assignments"][0]["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    parsed = journey_exchange.verify_report(verified, _valid_envelope(verified))
    assert parsed.fidelity == {"db": "real", "credit": "simulated"}

    for bad_envelope in (
        {**_valid_envelope(verified), "credit": "pass"},
        {**_valid_envelope(verified), "report": {**_valid_envelope(verified)["report"], "credit": "pass"}},
        {
            **_valid_envelope(verified),
            "report": {
                **_valid_envelope(verified)["report"],
                "dependencies": {"db": "real", "credit": "simulated", "verdict": "pass"},
            },
        },
        {
            **_valid_envelope(verified),
            "report": {
                **_valid_envelope(verified)["report"],
                "dependencies": {"db": "real", "credit": {"verdict": "pass"}},
            },
        },
    ):
        with pytest.raises(Refused, match="^self-report$"):
            journey_exchange.verify_report(verified, bad_envelope)


def test_import_rejects_changed_batch_as_of_cutoff(tmp_path, offline):
    full_dir = tmp_path / "full"
    full_dir.mkdir()
    ctx = _exported(
        full_dir,
        first_merged_at="2026-12-18T00:00:00Z",
        second_created_at="2026-12-18T00:00:00Z",
    )
    first_id = ctx["sealed"]["assignments"][0]["assignment_id"]

    unchanged = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    assert unchanged.entry.candidate.merged_at == "2026-12-18T00:00:00Z"

    same_instant = journey_verify.apply_batch_as_of(ctx["batch"], "2026-12-19T00:00:00+00:00")
    assert journey_exchange.verify_assignment(
        same_instant, checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    ).entry.candidate.merged_at == "2026-12-18T00:00:00Z"

    earlier = journey_verify.apply_batch_as_of(ctx["batch"], "2026-12-17T00:00:00Z")
    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            earlier, checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )

    different_same_count = journey_verify.apply_batch_as_of(ctx["batch"], "2026-12-18T12:00:00Z")
    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            different_same_count, checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )

    cut_dir = tmp_path / "cut"
    cut_dir.mkdir()
    cut_ctx = _exported(
        cut_dir,
        first_merged_at="2026-12-18T00:00:00Z",
        second_created_at="2026-12-18T00:00:00Z",
        as_of="2026-12-17T00:00:00Z",
    )
    cut_first_id = cut_ctx["sealed"]["assignments"][0]["assignment_id"]
    verified_cut = journey_exchange.verify_assignment(
        cut_ctx["batch"], checkout=cut_ctx["checkout"], out_dir=cut_ctx["out_dir"],
        assignment_id=cut_first_id, rehearsal=True, verify_skill=cut_ctx["verify_skill"],
    )
    assert verified_cut.entry.candidate.merged_at is None
    full_batch_for_cut = journey_verify.load_batch(json.dumps(cut_ctx["raw"], sort_keys=True))
    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            full_batch_for_cut, checkout=cut_ctx["checkout"], out_dir=cut_ctx["out_dir"],
            assignment_id=cut_first_id, rehearsal=True, verify_skill=cut_ctx["verify_skill"],
        )

    tampered = json.loads(ctx["sealed_path"].read_text(encoding="utf-8"))
    tampered["as_of"] = "2026-12-17T00:00:00Z"
    _write_sealed(ctx["sealed_path"], tampered)
    with pytest.raises(Refused, match="^changed-inputs$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )

    tampered["as_of"] = "not-a-timestamp"
    _write_sealed(ctx["sealed_path"], tampered)
    with pytest.raises(Refused, match="^invalid-assignments$"):
        journey_exchange.verify_assignment(
            ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
            assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
        )


def _proof_entry(data: bytes, *, grouped: bool = True) -> dict[str, str]:
    raw_hex = hashlib.sha256(data).hexdigest()
    return {
        "sha256": journey_verify._group_hex(raw_hex) if grouped else raw_hex,
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


def _valid_runs_and_proofs(
    verified: journey_exchange.VerifiedAssignment,
    *,
    attempts: tuple[int, ...] = (1,),
    step_limit: int | None = None,
    grouped_digests: bool = True,
) -> tuple[list[dict[str, object]], dict[str, dict[str, str]], list[str]]:
    is_write = verified.blinded_plan.challenge.writes
    step_kind = "local-write" if is_write else "read"
    runs: list[dict[str, object]] = []
    proofs: dict[str, dict[str, str]] = {}
    required_refs: list[str] = []

    for target_label in journey_exchange.TARGET_LABELS:
        digest = verified.targets[target_label]["source_digest"]
        if not grouped_digests:
            digest = digest.replace(":", "").upper()
        for arm in verified.blinded_plan.challenge.arms:
            chosen_steps = arm.steps if step_limit is None else arm.steps[:step_limit]
            for attempt in attempts:
                step_rows: list[dict[str, object]] = []
                for idx, step_text in enumerate(chosen_steps, start=1):
                    ref = f"shots/{target_label}/{arm.id}/a{attempt}-s{idx}.png"
                    payload = f"proof:{target_label}:{arm.id}:{attempt}:{idx}".encode("utf-8")
                    proofs[ref] = _proof_entry(payload, grouped=grouped_digests)
                    required_refs.append(ref)
                    step_rows.append({
                        "step": step_text,
                        "kind": step_kind,
                        "observed": f"  Observed step {idx} cleanly.  ",
                        "failed": False,
                        "proof": ref,
                    })
                before: dict[str, object] = {"screen": "cart", "items": [{"id": 1}]}
                after: dict[str, object] = {"screen": "details", "items": [{"id": 1}]}
                if is_write:
                    before["persisted_count"] = 1
                    after["persisted_count"] = 2
                runs.append({
                    "target": target_label,
                    "source_digest": digest,
                    "arm": arm.id,
                    "attempt": attempt,
                    "before": before,
                    "after": after,
                    "steps": step_rows,
                })
    return runs, proofs, required_refs


def _export_three_challenges(tmp_path: Path) -> tuple[dict, list[journey_exchange.VerifiedAssignment]]:
    checkout, base, v1, v2, skill = _make_git_checkout(tmp_path)
    (checkout / "app.py").write_text("VERSION = 'v3'\n", encoding="utf-8")
    _git(checkout, "add", "app.py")
    _git(checkout, "commit", "-m", "v3")
    v3 = _git(checkout, "rev-parse", "HEAD")

    candidates = (
        _verified_candidate(parent="7501", journey="cart.stale", base=base, head=v1, challenge_kind="stale"),
        _verified_candidate(parent="7502", journey="cart.write", base=base, head=v2, challenge_kind="write"),
        _verified_candidate(parent="7503", journey="cart.bounds", base=base, head=v3, challenge_kind="bounds"),
    )
    batch = journey_verify.load_batch(json.dumps(_batch(*candidates), sort_keys=True))
    out_dir = tmp_path / "exchange-three"
    journey_exchange.export_assignments(
        batch, checkout=checkout, out_dir=out_dir, verifier="ver-1", rehearsal=True,
        permitted=("db",), verify_skill=skill, rng=random.Random(11),
    )
    sealed = json.loads((out_dir / "sealed" / "assignments.json").read_text(encoding="utf-8"))
    verified_list = [
        journey_exchange.verify_assignment(
            batch, checkout=checkout, out_dir=out_dir, assignment_id=row["assignment_id"],
            rehearsal=True, verify_skill=skill,
        )
        for row in sealed["assignments"]
    ]
    return {"checkout": checkout, "base": base, "heads": (v1, v2, v3), "sealed": sealed}, verified_list


def test_validate_runs_and_proofs(tmp_path, offline):
    _, verified_list = _export_three_challenges(tmp_path)
    all_target_digests = [
        spec["source_digest"] for verified in verified_list for spec in verified.targets.values()
    ]

    for idx, verified in enumerate(verified_list):
        sibling_digests = [
            spec["source_digest"]
            for other_idx, other in enumerate(verified_list)
            if other_idx != idx
            for spec in other.targets.values()
        ]
        raw_runs, raw_proofs, required_refs = _valid_runs_and_proofs(
            verified, attempts=(1, 2), grouped_digests=(idx % 2 == 0),
        )
        bound = journey_exchange._validate_runs(verified, raw_runs, other_source_digests=sibling_digests)
        assert isinstance(bound, tuple)
        assert len(bound) == len(raw_runs)

        raw_revisions = {"base": verified.entry.candidate.base, "head": verified.entry.candidate.head}
        for run in bound:
            assert isinstance(run, journey_exchange.BoundRun)
            target_spec = verified.targets[run.target]
            assert run.role == target_spec["role"]
            assert run.revision == raw_revisions[run.role]
            assert run.source_digest == target_spec["source_digest"]
            assert run.arm_id == verified.assignment["arms"][run.arm_ref]["id"]
            assert run.arm_role == verified.assignment["arms"][run.arm_ref]["role"]
            assert isinstance(run.before, Mapping) and isinstance(run.after, Mapping)
            assert isinstance(run.before["items"], tuple)
            assert isinstance(run.before["items"][0], Mapping)
            assert all(isinstance(step, journey_exchange.BoundStep) for step in run.steps)
            assert all(step.observed == step.observed.strip() for step in run.steps)

        bytes_map, digests_map = journey_exchange._validate_proofs(raw_proofs, required_refs=required_refs)
        assert set(bytes_map) == set(required_refs) == set(digests_map)
        for ref in required_refs:
            assert digests_map[ref] == journey_verify._group_hex(hashlib.sha256(bytes_map[ref]).hexdigest())

        with pytest.raises(AttributeError):
            bound[0].target = "target-b"
        with pytest.raises(AttributeError):
            bound[0].steps[0].failed = True
        with pytest.raises(TypeError):
            bound[0].before["screen"] = "mutated"
        with pytest.raises(TypeError):
            bound[0].before["items"][0]["id"] = 99
        with pytest.raises(TypeError):
            bytes_map["extra.png"] = b"x"
        with pytest.raises(TypeError):
            digests_map["extra.png"] = "0" * 64

    stale_v, write_v, bounds_v = verified_list
    assert len(set(all_target_digests)) == 4

    partial_runs, partial_proofs, partial_refs = _valid_runs_and_proofs(write_v, step_limit=1)
    partial_bound = journey_exchange._validate_runs(write_v, partial_runs)
    assert all(len(run.steps) == 1 for run in partial_bound)
    assert len(journey_exchange._validate_proofs(partial_proofs, required_refs=partial_refs)[0]) == len(partial_refs)

    valid_runs, valid_proofs, valid_refs = _valid_runs_and_proofs(write_v)

    for bad_container in ({}, "runs", 123):
        with pytest.raises(Refused, match="^invalid-runs$"):
            journey_exchange._validate_runs(write_v, bad_container)

    def _mutated_runs(mutate):
        cloned = json.loads(json.dumps(valid_runs))
        mutate(cloned)
        return cloned

    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    invalid_run_cases = [
        lambda r: r.__setitem__(0, "not-a-dict"),
        lambda r: r[0].__setitem__("extra", 1),
        lambda r: r[0].pop("attempt"),
        lambda r: r[0].__setitem__("target", "base"),
        lambda r: r[0].__setitem__("target", "target-c"),
        lambda r: r[0].__setitem__("source_digest", 123),
        lambda r: r[0].__setitem__("arm", "control"),
        lambda r: r[0].__setitem__("arm", "arm:arm-1"),
        lambda r: r[0].__setitem__("arm", "arm-99"),
        lambda r: r[0].__setitem__("attempt", True),
        lambda r: r[0].__setitem__("attempt", 0),
        lambda r: r[0].__setitem__("attempt", 3),
        lambda r: r[0].__setitem__("attempt", "1"),
        lambda r: r.append(dict(r[0])),
        lambda r: r[0].__setitem__("before", ["not", "mapping"]),
        lambda r: r[0].__setitem__("before", {1: "non-str-key"}),
        lambda r: r[0].__setitem__("before", {"bad": float("nan")}),
        lambda r: r[0].__setitem__("after", {"bad": float("inf")}),
        lambda r: r[0].__setitem__("before", {"bad": b"bytes"}),
        lambda r: r[0].__setitem__("before", cyclic),
        lambda r: r[0].__setitem__("before", {"persisted_count": True}),
        lambda r: r[0].__setitem__("before", {"persisted_count": -1}),
        lambda r: r[0].__setitem__("after", {"persisted_count": 1.5}),
        lambda r: r[0].__setitem__("after", {"persisted_count": "2"}),
        lambda r: r[0].__setitem__("steps", []),
        lambda r: r[0].__setitem__("steps", "not-a-list"),
        lambda r: r[0]["steps"].__setitem__(0, "not-a-dict"),
        lambda r: r[0]["steps"][0].__setitem__("extra", 1),
        lambda r: r[0]["steps"][0].pop("observed"),
        lambda r: r[0]["steps"][0].__setitem__("kind", "network"),
        lambda r: r[0]["steps"][0].__setitem__("observed", "   "),
        lambda r: r[0]["steps"][0].__setitem__("observed", "x" * (journey_verifier.MAX_TEXT_CHARS + 1)),
        lambda r: r[0]["steps"][0].__setitem__("observed", "line1\nline2"),
        lambda r: r[0]["steps"][0].__setitem__("observed", "ok\n"),
        lambda r: r[0]["steps"][0].__setitem__("failed", 0),
        lambda r: r[0]["steps"][0].__setitem__("proof", 123),
        lambda r: r[0]["steps"][0].__setitem__("proof", "../escape.png"),
        lambda r: r[0]["steps"][0].__setitem__("proof", "/abs/path.png"),
        lambda r: r[0]["steps"][0].__setitem__("step", "Unknown invented step."),
    ]
    for mutate in invalid_run_cases:
        with pytest.raises(Refused, match="^invalid-runs$"):
            journey_exchange._validate_runs(write_v, _mutated_runs(mutate))

    bounds_runs, _, _ = _valid_runs_and_proofs(bounds_v)
    second_step_only = json.loads(json.dumps(bounds_runs))
    second_step_only[0]["steps"] = [second_step_only[0]["steps"][1]]
    with pytest.raises(Refused, match="^invalid-runs$"):
        journey_exchange._validate_runs(bounds_v, second_step_only)

    reversed_steps = json.loads(json.dumps(bounds_runs))
    reversed_steps[0]["steps"] = list(reversed(reversed_steps[0]["steps"]))
    with pytest.raises(Refused, match="^invalid-runs$"):
        journey_exchange._validate_runs(bounds_v, reversed_steps)

    for bad_proofs in ([], "proofs", 42):
        with pytest.raises(Refused, match="^invalid-proofs$"):
            journey_exchange._validate_proofs(bad_proofs, required_refs=valid_refs)

    invalid_proof_cases = [
        {**valid_proofs, "../escape.png": _proof_entry(b"x")},
        {**valid_proofs, "/abs.png": _proof_entry(b"x")},
        {**valid_proofs, "": _proof_entry(b"x")},
        {**valid_proofs, 123: _proof_entry(b"x")},
        {**valid_proofs, valid_refs[0]: "not-a-dict"},
        {**valid_proofs, valid_refs[0]: {**valid_proofs[valid_refs[0]], "extra": True}},
        {**valid_proofs, valid_refs[0]: {**valid_proofs[valid_refs[0]], "content_base64": 123}},
        {**valid_proofs, valid_refs[0]: {**valid_proofs[valid_refs[0]], "sha256": 123}},
    ]
    for bad_map in invalid_proof_cases:
        with pytest.raises(Refused, match="^invalid-proofs$"):
            journey_exchange._validate_proofs(bad_map, required_refs=valid_refs)

    with pytest.raises(Refused, match="^invalid-proofs$"):
        journey_exchange._validate_proofs(valid_proofs, required_refs=valid_refs[0])
    with pytest.raises(Refused, match="^invalid-proofs$"):
        journey_exchange._validate_proofs(valid_proofs, required_refs=["../bad.png"])


def test_import_rejects_swapped_submission(tmp_path, offline):
    _, verified_list = _export_three_challenges(tmp_path)
    stale_v, write_v, bounds_v = verified_list

    stale_runs, _, _ = _valid_runs_and_proofs(stale_v)
    swapped_target = json.loads(json.dumps(stale_runs))
    for run in swapped_target:
        if run["target"] == "target-a":
            run["source_digest"] = stale_v.targets["target-b"]["source_digest"]
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(stale_v, swapped_target)

    swapped_target_raw = json.loads(json.dumps(stale_runs))
    swapped_target_raw[0]["source_digest"] = stale_v.targets["target-b"]["source_digest"].replace(":", "")
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(stale_v, swapped_target_raw)

    write_head_digest = next(
        spec["source_digest"] for spec in write_v.targets.values() if spec["role"] == "head"
    )
    stale_head_label = next(
        label for label, spec in stale_v.targets.items() if spec["role"] == "head"
    )
    swapped_sibling = json.loads(json.dumps(stale_runs))
    for run in swapped_sibling:
        if run["target"] == stale_head_label:
            run["source_digest"] = write_head_digest
            break
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(stale_v, swapped_sibling, other_source_digests=[write_head_digest])
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(
            stale_v, swapped_sibling, other_source_digests=[write_head_digest.replace(":", "")],
        )

    for verified in (stale_v, write_v, bounds_v):
        runs, _, _ = _valid_runs_and_proofs(verified)
        arms = verified.blinded_plan.challenge.arms
        swapped_arms = json.loads(json.dumps(runs))
        first_arm_run = next(r for r in swapped_arms if r["arm"] == arms[0].id)
        second_arm_run = next(r for r in swapped_arms if r["arm"] == arms[1].id)
        first_arm_run["steps"] = json.loads(json.dumps(second_arm_run["steps"]))
        with pytest.raises(Refused, match="^swapped-submission$"):
            journey_exchange._validate_runs(verified, swapped_arms)

    write_runs, _, _ = _valid_runs_and_proofs(write_v)
    assert len(journey_exchange._validate_runs(write_v, write_runs)) == len(write_runs)
    bounds_runs, _, _ = _valid_runs_and_proofs(bounds_v)
    assert len(journey_exchange._validate_runs(bounds_v, bounds_runs)) == len(bounds_runs)

    committed_ref = next(
        ref for ref, spec in write_v.assignment["arms"].items() if spec["id"] == "committed-lost-reply"
    )
    precommit_ref = next(
        ref for ref, spec in write_v.assignment["arms"].items() if spec["id"] == "pre-commit-failure"
    )
    mixed = json.loads(json.dumps(write_runs))
    target_run = next(r for r in mixed if r["arm"] == committed_ref)
    other_arm_first_step = next(a.steps[0] for a in write_v.blinded_plan.challenge.arms if a.id == precommit_ref)
    target_run["steps"][1]["step"] = other_arm_first_step
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(write_v, mixed)

    first_arm, second_arm = bounds_v.blinded_plan.challenge.arms
    overlap_challenge = replace(
        bounds_v.blinded_plan.challenge,
        arms=(first_arm, replace(second_arm, steps=(first_arm.steps[1],))),
    )
    overlap_v = replace(bounds_v, blinded_plan=replace(bounds_v.blinded_plan, challenge=overlap_challenge))
    overlap_runs, _, _ = _valid_runs_and_proofs(overlap_v)
    overlap_first = next(r for r in overlap_runs if r["arm"] == first_arm.id)
    overlap_first["steps"] = [overlap_first["steps"][1]]
    with pytest.raises(Refused, match="^swapped-submission$"):
        journey_exchange._validate_runs(overlap_v, overlap_runs)


def test_import_rejects_missing_source_bytes(tmp_path, offline):
    _, verified_list = _export_three_challenges(tmp_path)
    verified = verified_list[0]
    valid_runs, valid_proofs, valid_refs = _valid_runs_and_proofs(verified)

    for empty_runs in (None, []):
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            journey_exchange._validate_runs(verified, empty_runs)

    for missing_target in journey_exchange.TARGET_LABELS:
        partial_target = [r for r in valid_runs if r["target"] != missing_target]
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            journey_exchange._validate_runs(verified, partial_target)

    def _mutated(mutate):
        cloned = json.loads(json.dumps(valid_runs))
        mutate(cloned)
        return cloned

    missing_run_cases = [
        lambda r: r[0].pop("source_digest"),
        lambda r: r[0].__setitem__("source_digest", None),
        lambda r: r[0].__setitem__("source_digest", ""),
        lambda r: r[0].__setitem__("source_digest", "   "),
        lambda r: r[0].__setitem__("source_digest", "not-a-sha"),
        lambda r: r[0].__setitem__("source_digest", "f" * 64),
        lambda r: r[0]["steps"][0].pop("proof"),
        lambda r: r[0]["steps"][0].__setitem__("proof", None),
        lambda r: r[0]["steps"][0].__setitem__("proof", ""),
        lambda r: r[0]["steps"][0].__setitem__("proof", "   "),
    ]
    for mutate in missing_run_cases:
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            journey_exchange._validate_runs(verified, _mutated(mutate))

    for empty_proofs in (None, {}):
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            journey_exchange._validate_proofs(empty_proofs, required_refs=valid_refs)

    missing_one = {k: v for k, v in valid_proofs.items() if k != valid_refs[0]}
    with pytest.raises(Refused, match="^missing-source-bytes$"):
        journey_exchange._validate_proofs(missing_one, required_refs=valid_refs)

    abc_sha = hashlib.sha256(b"abc").hexdigest()
    one_byte_sha = hashlib.sha256(b"\x01").hexdigest()
    empty_sha = hashlib.sha256(b"").hexdigest()
    ref0 = valid_refs[0]
    bad_proof_entries = [
        {"sha256": abc_sha},
        {"content_base64": "YWJj"},
        {"sha256": None, "content_base64": "YWJj"},
        {"sha256": abc_sha, "content_base64": None},
        {"sha256": abc_sha, "content_base64": ""},
        {"sha256": abc_sha, "content_base64": "not!base64"},
        {"sha256": abc_sha, "content_base64": "YWJ\u00e9"},
        {"sha256": abc_sha, "content_base64": "YWJj="},
        {"sha256": abc_sha, "content_base64": "YWJj=="},
        {"sha256": one_byte_sha, "content_base64": "AR=="},
        {"sha256": empty_sha, "content_base64": "===="},
        {"sha256": "", "content_base64": "YWJj"},
        {"sha256": "bad-sha", "content_base64": "YWJj"},
        {"sha256": "0" * 64, "content_base64": "YWJj"},
        {"sha256": journey_verify._group_hex("0" * 64), "content_base64": "YWJj"},
    ]
    for bad_entry in bad_proof_entries:
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            journey_exchange._validate_proofs({**valid_proofs, ref0: bad_entry}, required_refs=valid_refs)


def _full_submission_envelope(
    verified: journey_exchange.VerifiedAssignment,
    *,
    attempts: tuple[int, ...] = (1,),
    grouped_digests: bool = True,
    packet_sha256: str | None = "DEFAULT",
    verifier: str | None = None,
    assignment_id: str | None = None,
) -> dict[str, object]:
    envelope = _valid_envelope(
        verified,
        verifier=verifier,
        assignment_id=assignment_id,
        packet_sha256=packet_sha256,
    )
    runs, proofs, _ = _valid_runs_and_proofs(
        verified,
        attempts=attempts,
        grouped_digests=grouped_digests,
    )
    for obs in envelope["report"]["observations"]:
        for ref in obs["proof"]:
            if ref not in proofs:
                proofs[ref] = _proof_entry(f"obs-proof:{ref}".encode("utf-8"), grouped=grouped_digests)
    envelope["runs"] = runs
    envelope["proofs"] = proofs
    return envelope


def _collect_keys(value: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, Mapping):
        for k, child in value.items():
            if isinstance(k, str):
                keys.add(k.casefold())
            keys.update(_collect_keys(child))
    elif isinstance(value, (list, tuple)):
        for item in value:
            keys.update(_collect_keys(item))
    return keys


def test_import_binds_full_submission_and_cli_summary(tmp_path, offline, capsys):
    ctx = _exported(tmp_path)
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")

    for idx, record in enumerate(ctx["sealed"]["assignments"]):
        assignment_id = record["assignment_id"]
        verified = journey_exchange.verify_assignment(
            ctx["batch"],
            checkout=ctx["checkout"],
            out_dir=ctx["out_dir"],
            assignment_id=assignment_id,
            rehearsal=True,
            verify_skill=ctx["verify_skill"],
        )
        envelope = _full_submission_envelope(
            verified,
            attempts=(1, 2) if idx == 0 else (1,),
            grouped_digests=(idx == 0),
            packet_sha256="DEFAULT" if idx == 0 else None,
        )

        bound = journey_exchange.bind_submission(
            ctx["batch"],
            checkout=ctx["checkout"],
            out_dir=ctx["out_dir"],
            envelope=envelope,
            rehearsal=True,
            expected_assignment_id=assignment_id if idx == 0 else None,
            verify_skill=ctx["verify_skill"],
        )
        assert isinstance(bound, journey_exchange.BoundSubmission)
        assert bound.assignment_id == assignment_id
        assert bound.project == PROJECT
        assert bound.repo == "acme/shop"
        assert bound.base == verified.entry.candidate.base
        assert bound.head == verified.entry.candidate.head
        assert bound.verifier == "ver-1"
        assert bound.report.case == verified.view.case_ref
        assert len(bound.runs) == len(envelope["runs"])
        assert dict(bound.target_digests) == {
            spec["role"]: spec["source_digest"] for spec in verified.targets.values()
        }
        expected_refs = {
            *(ref for obs in bound.report.observations for ref in obs.proof),
            *(step.proof for run in bound.runs for step in run.steps),
        }
        assert set(bound.proofs) == expected_refs == set(bound.proof_digests)
        for ref in expected_refs:
            assert bound.proof_digests[ref] == journey_verify._group_hex(
                hashlib.sha256(bound.proofs[ref]).hexdigest()
            )

        with pytest.raises(AttributeError):
            bound.verifier = "other"
        with pytest.raises(TypeError):
            bound.target_digests["base"] = "0" * 64
        with pytest.raises(TypeError):
            bound.proofs["extra.png"] = b"x"
        with pytest.raises(TypeError):
            bound.proof_digests["extra.png"] = "0" * 64

        if idx == 0:
            raw_pkt_env = {**envelope, "packet_sha256": record["packet_sha256"].replace(":", "").upper()}
            bound_raw = journey_exchange.bind_submission(
                ctx["batch"],
                checkout=ctx["checkout"],
                out_dir=ctx["out_dir"],
                envelope=raw_pkt_env,
                rehearsal=True,
                verify_skill=ctx["verify_skill"],
            )
            assert bound_raw.assignment_id == assignment_id

        return_file = tmp_path / f"return-{idx}.json"
        return_file.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")
        argv = [
            "import",
            "--batch", str(batch_file),
            "--checkout", str(ctx["checkout"]),
            "--out", str(ctx["out_dir"]),
            "--return", str(return_file),
            "--rehearsal",
            "--verify-skill", "skills/verify-shop/SKILL.md",
        ]
        if idx == 0:
            argv.extend(["--assignment", assignment_id])
        rc = journey_exchange.main(argv)
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        check_output(captured.out)
        assert not _UNGROUPED_HEX.search(captured.out)
        assert str(tmp_path) not in captured.out
        assert "Cart item details appeared." not in captured.out
        assert "Observed step 1 cleanly." not in captured.out
        for proof_entry in envelope["proofs"].values():
            assert proof_entry["content_base64"] not in captured.out

        result = json.loads(captured.out)
        assert result["status"] == "imported"
        assert result["finished"].keys() == journey_exchange._EXCHANGE_FINISHED_FIELDS
        assert result["finished"]["assignment_id"] == assignment_id
        assert journey_exchange.main(argv) == 0
        assert json.loads(capsys.readouterr().out) == {**result, "status": "already-imported"}
        summary = result["submission"]
        assert summary == journey_exchange.bound_to_record(bound)
        assert not (_collect_keys(summary) & journey_exchange._SELF_REPORT_KEYS)
        assert summary["version"] == journey_exchange.EXCHANGE_VERSION
        assert summary["mode"] == "offline-rehearsal"
        assert summary["rehearsal"] is True
        assert summary["assignment_id"] == assignment_id
        assert summary["project"] == PROJECT
        assert summary["repo"] == "acme/shop"
        assert summary["parent"] == record["parent"]
        assert summary["journey"] == record["journey"]
        assert summary["event_id"] == record["event_id"]
        assert summary["protocol"] == record["protocol"]
        assert summary["case_id"] == record["case_id"]
        assert summary["verifier"] == "ver-1"
        assert summary["builder"] == record["builder"]
        assert summary["base"] == record["base"]
        assert summary["head"] == record["head"]
        assert summary["packet_sha256"] == record["packet_sha256"]
        assert summary["verify_skill_digest"] == record["verify_skill_digest"]
        assert list(summary["targets"].keys()) == ["base", "head"]
        assert summary["targets"] == dict(bound.target_digests)
        assert summary["report"] == {
            "case": bound.report.case,
            "observations": len(bound.report.observations),
            "missing": len(bound.report.missing),
            "advisory": len(bound.report.advisory),
            "dependencies": {"db": "real", "mail": "simulated"},
        }
        expected_proof_ids = {
            ref: f"proof-{proof_idx}" for proof_idx, ref in enumerate(sorted(bound.proofs), start=1)
        }
        assert len(summary["runs"]) == len(bound.runs)
        for run_row, run in zip(summary["runs"], bound.runs, strict=True):
            assert run_row == {
                "target": run.target,
                "role": run.role,
                "revision": journey_verify._group_hex(run.revision),
                "source_digest": run.source_digest,
                "arm_ref": run.arm_ref,
                "arm_id": run.arm_id,
                "arm_role": run.arm_role,
                "attempt": run.attempt,
                "steps": len(run.steps),
                "failed_steps": sum(1 for step in run.steps if step.failed),
                "proofs": [expected_proof_ids[step.proof] for step in run.steps],
            }
        assert list(summary["proofs"].keys()) == sorted(expected_proof_ids.values())
        for ref, proof_id in expected_proof_ids.items():
            assert summary["proofs"][proof_id] == {
                "sha256": bound.proof_digests[ref],
                "bytes": len(bound.proofs[ref]),
            }


def test_import_bind_rejects_control_swapped_missing_and_self_report(tmp_path, offline, capsys):
    ctx = _exported(tmp_path)
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")

    first_rec, second_rec = ctx["sealed"]["assignments"]
    first_id, second_id = first_rec["assignment_id"], second_rec["assignment_id"]
    first_v = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=first_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    second_v = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=second_id, rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    first_env = _full_submission_envelope(first_v)
    second_env = _full_submission_envelope(second_v)

    def _bind(env, *, expected_id=first_id, batch=ctx["batch"], rehearsal=True, verify_skill=ctx["verify_skill"]):
        return journey_exchange.bind_submission(
            batch,
            checkout=ctx["checkout"],
            out_dir=ctx["out_dir"],
            envelope=env,
            rehearsal=rehearsal,
            expected_assignment_id=expected_id,
            verify_skill=verify_skill,
        )

    def _clone(env=first_env):
        return json.loads(json.dumps(env))

    with pytest.raises(Refused, match="^rehearsal-required$"):
        _bind(first_env, rehearsal=False)
    assert journey_exchange.main([
        "import",
        "--batch", str(tmp_path / "missing-batch.json"),
        "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]),
        "--return", str(tmp_path / "missing-return.json"),
    ]) == 2
    assert capsys.readouterr().err.strip() == "refused: rehearsal-required"

    control_batch = journey_verify.load_batch(json.dumps(journey_verify.build_control_batch()))
    with pytest.raises(Refused, match="^synthetic-control$"):
        _bind(first_env, batch=control_batch)
    control_results = journey_verify.run_batch(
        control_batch,
        out_dir=tmp_path / "control-run",
        rehearsal=True,
    )
    for bad_control_env in (
        control_results,
        {"project": journey_verify.CONTROL_PROJECT},
        {"provenance": {"scope": "control"}},
    ):
        with pytest.raises(Refused, match="^synthetic-control$"):
            _bind(bad_control_env)
        with pytest.raises(Refused, match="^synthetic-control$"):
            _bind(bad_control_env, expected_id=None)
    control_file = tmp_path / "control-results.json"
    control_file.write_text(json.dumps(control_results), encoding="utf-8")
    assert journey_exchange.main([
        "import",
        "--batch", str(batch_file),
        "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]),
        "--return", str(control_file),
        "--rehearsal",
        "--verify-skill", "skills/verify-shop/SKILL.md",
    ]) == 2
    assert capsys.readouterr().err.strip() == "refused: synthetic-control"

    with pytest.raises(Refused, match="^self-report$"):
        _bind({**_clone(), "verifier": "BUILD-1"})
    for mutate_sr in (
        lambda e: e.__setitem__("verdict", "pass"),
        lambda e: e["report"].__setitem__("score", 1),
        lambda e: e["runs"][0]["before"].__setitem__("grade", "A"),
        lambda e: e["proofs"]["shots/end.png"].__setitem__("credit", True),
    ):
        bad = _clone()
        mutate_sr(bad)
        with pytest.raises(Refused, match="^self-report$"):
            _bind(bad)

    with pytest.raises(Refused, match="^unassigned-verifier$"):
        _bind({**_clone(), "verifier": "ver-other"})

    swapped_with_credit = _clone(second_env)
    swapped_with_credit["report"]["dependencies"] = {"db": "real", "credit": "simulated"}
    with pytest.raises(Refused, match="^swapped-submission$"):
        _bind(swapped_with_credit, expected_id=first_id)

    for sibling_pkt in (second_rec["packet_sha256"], second_rec["packet_sha256"].replace(":", "")):
        with pytest.raises(Refused, match="^swapped-submission$"):
            _bind({**_clone(), "packet_sha256": sibling_pkt})

    swapped_case = _clone()
    swapped_case["report"]["case"] = second_v.view.case_ref
    with pytest.raises(Refused, match="^swapped-submission$"):
        _bind(swapped_case)

    swapped_target = _clone()
    swapped_target["runs"][0]["source_digest"] = first_v.targets["target-b"]["source_digest"]
    with pytest.raises(Refused, match="^swapped-submission$"):
        _bind(swapped_target)

    second_head_digest = next(
        spec["source_digest"] for spec in second_v.targets.values() if spec["role"] == "head"
    )
    first_head_label = next(
        label for label, spec in first_v.targets.items() if spec["role"] == "head"
    )
    swapped_sibling_digest = _clone()
    next(r for r in swapped_sibling_digest["runs"] if r["target"] == first_head_label)["source_digest"] = second_head_digest
    with pytest.raises(Refused, match="^swapped-submission$"):
        _bind(swapped_sibling_digest)

    swapped_arm = _clone()
    arm_a, arm_b = first_v.blinded_plan.challenge.arms[:2]
    run_a = next(r for r in swapped_arm["runs"] if r["arm"] == arm_a.id)
    run_b = next(r for r in swapped_arm["runs"] if r["arm"] == arm_b.id)
    run_a["steps"] = json.loads(json.dumps(run_b["steps"]))
    with pytest.raises(Refused, match="^swapped-submission$"):
        _bind(swapped_arm)

    with pytest.raises(Refused, match="^changed-inputs$"):
        _bind({**_clone(), "packet_sha256": "0" * 64})
    with pytest.raises(Refused, match="^changed-inputs$"):
        _bind(first_env, verify_skill=None)

    for mutate_missing in (
        lambda e: e.pop("runs"),
        lambda e: e.__setitem__("runs", []),
        lambda e: e.pop("proofs"),
        lambda e: e.__setitem__("proofs", {}),
        lambda e: e["proofs"].pop("shots/end.png"),
        lambda e: e["proofs"].pop(e["runs"][0]["steps"][0]["proof"]),
        lambda e: e["proofs"]["shots/end.png"].__setitem__("content_base64", "not!b64"),
        lambda e: e["proofs"]["shots/end.png"].__setitem__("sha256", "0" * 64),
    ):
        bad = _clone()
        mutate_missing(bad)
        with pytest.raises(Refused, match="^missing-source-bytes$"):
            _bind(bad)

    for bad_case in ("", "   ", None, 123):
        bad = _clone()
        if bad_case is None:
            bad["report"].pop("case")
        else:
            bad["report"]["case"] = bad_case
        with pytest.raises(Refused, match="^invalid-report$"):
            _bind(bad)
    with pytest.raises(Refused, match="^invalid-report$"):
        _bind({**_clone(), "report": []})

    with pytest.raises(Refused, match="^invalid-envelope$"):
        _bind(["not-a-mapping"])
    for bad_asg in (None, "", "   ", 123):
        bad = _clone()
        if bad_asg is None:
            bad.pop("assignment_id")
        else:
            bad["assignment_id"] = bad_asg
        with pytest.raises(Refused, match="^invalid-envelope$"):
            _bind(bad, expected_id=first_id)
        with pytest.raises(Refused, match="^invalid-envelope$"):
            _bind(bad, expected_id=None)

    for idx, raw_text in enumerate((
        '{"assignment_id": "a", "assignment_id": "b"}',
        '{"assignment_id": "a", "x": NaN}',
        '{"assignment_id": "a", "x": 1e999}',
        "{not-json",
        "[]",
    )):
        bad_file = tmp_path / f"bad-return-{idx}.json"
        bad_file.write_text(raw_text, encoding="utf-8")
        assert journey_exchange.main([
            "import",
            "--batch", str(batch_file),
            "--checkout", str(ctx["checkout"]),
            "--out", str(ctx["out_dir"]),
            "--return", str(bad_file),
            "--rehearsal",
            "--verify-skill", "skills/verify-shop/SKILL.md",
        ]) == 2
        assert capsys.readouterr().err.strip() == "refused: invalid-envelope"

    invalid_utf8 = tmp_path / "bad-utf8.json"
    invalid_utf8.write_bytes(b"\xff\xfe")
    for unreadable_path in (tmp_path / "does-not-exist.json", invalid_utf8):
        assert journey_exchange.main([
            "import",
            "--batch", str(batch_file),
            "--checkout", str(ctx["checkout"]),
            "--out", str(ctx["out_dir"]),
            "--return", str(unreadable_path),
            "--rehearsal",
            "--verify-skill", "skills/verify-shop/SKILL.md",
        ]) == 2
        assert capsys.readouterr().err.strip() == "refused: unreadable"


def test_import_cli_uses_output_safe_proof_ids_for_runner_receipts(tmp_path, offline, capsys):
    ctx = _exported(tmp_path)
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")

    record = ctx["sealed"]["assignments"][0]
    assignment_id = record["assignment_id"]
    verified = journey_exchange.verify_assignment(
        ctx["batch"],
        checkout=ctx["checkout"],
        out_dir=ctx["out_dir"],
        assignment_id=assignment_id,
        rehearsal=True,
        verify_skill=ctx["verify_skill"],
    )
    candidate = verified.entry.candidate
    artifact_store = journey_verify.FileStore(tmp_path / "runner-store")
    run_request = journey_run.RunRequest(
        case=candidate.case,
        view=verified.view,
        plan=verified.blinded_plan,
        subject=candidate.case.subject,
        projects=ctx["batch"].projects,
        adapter="local-runner",
        verifier=verified.assignment["verifier"],
        author=candidate.builder,
        clock=lambda: 0.0,
        snapshot=candidate.intent,
        store=artifact_store,
        now=lambda: 1_797_638_400,
    )
    obs_bytes = b"runner-observation-artifact"
    step_bytes = b"runner-step-artifact"
    obs_artifact = journey_run._capture_artifact(
        request=run_request,
        revision=candidate.head,
        environment="local",
        arm_index=0,
        attempt_index=1,
        step_index=0,
        observed="Cart item details appeared.",
        data=obs_bytes,
    )
    step_artifact = journey_run._capture_artifact(
        request=run_request,
        revision=candidate.head,
        environment="local",
        arm_index=0,
        attempt_index=1,
        step_index=1,
        observed="Observed step 1 cleanly.",
        data=step_bytes,
    )
    assert obs_artifact.status == "verified"
    assert step_artifact.status == "verified"
    obs_ref = obs_artifact.receipt.object_key
    step_ref = step_artifact.receipt.object_key
    assert obs_ref.startswith("journey-run/") and _UNGROUPED_HEX.search(obs_ref)
    assert step_ref.startswith("journey-run/") and _UNGROUPED_HEX.search(step_ref)

    private_path_ref = "shots/tmp/step.png"
    secret_key_ref = "shots/session"
    opaque_ref = "shots/step-01-capture-20261220-a1b2.png"

    envelope = _full_submission_envelope(verified)
    envelope["report"]["observations"][0]["proof"] = [obs_ref]
    envelope["proofs"].pop("shots/end.png")
    envelope["proofs"][obs_ref] = {
        "sha256": obs_artifact.receipt.sha256,
        "content_base64": base64.b64encode(obs_bytes).decode("ascii"),
    }

    all_steps = [step for run in envelope["runs"] for step in run["steps"]]
    assert len(all_steps) >= 4
    for step, new_ref in zip(
        all_steps[:4], (step_ref, step_ref, private_path_ref, secret_key_ref), strict=True
    ):
        envelope["proofs"].pop(step["proof"], None)
        step["proof"] = new_ref
    envelope["proofs"][step_ref] = {
        "sha256": step_artifact.receipt.sha256,
        "content_base64": base64.b64encode(step_bytes).decode("ascii"),
    }
    envelope["proofs"][private_path_ref] = _proof_entry(b"tmp-path-proof", grouped=True)
    envelope["proofs"][secret_key_ref] = _proof_entry(b"session-key-proof", grouped=True)
    envelope["proofs"][opaque_ref] = _proof_entry(b"opaque-name-proof", grouped=True)

    bound = journey_exchange.bind_submission(
        ctx["batch"],
        checkout=ctx["checkout"],
        out_dir=ctx["out_dir"],
        envelope=envelope,
        rehearsal=True,
        expected_assignment_id=assignment_id,
        verify_skill=ctx["verify_skill"],
    )
    bound_steps = [step for run in bound.runs for step in run.steps]
    assert bound.report.observations[0].proof == (obs_ref,)
    assert [step.proof for step in bound_steps[:4]] == [
        step_ref, step_ref, private_path_ref, secret_key_ref,
    ]
    assert bound.proofs[obs_ref] == obs_bytes
    assert bound.proofs[step_ref] == step_bytes
    assert opaque_ref in bound.proofs

    return_file = tmp_path / "runner-return.json"
    return_file.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")
    rc = journey_exchange.main([
        "import",
        "--batch", str(batch_file),
        "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]),
        "--return", str(return_file),
        "--rehearsal",
        "--verify-skill", "skills/verify-shop/SKILL.md",
        "--assignment", assignment_id,
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    check_output(captured.out)
    assert not _UNGROUPED_HEX.search(captured.out)
    assert str(tmp_path) not in captured.out
    for raw_ref in bound.proofs:
        assert raw_ref not in captured.out

    result = json.loads(captured.out)
    assert result["status"] == "imported"
    summary = result["submission"]
    assert summary == journey_exchange.bound_to_record(bound)
    expected_ids = {ref: f"proof-{idx}" for idx, ref in enumerate(sorted(bound.proofs), start=1)}
    assert set(summary["proofs"]) == set(expected_ids.values())
    for ref, proof_id in expected_ids.items():
        assert summary["proofs"][proof_id] == {
            "sha256": bound.proof_digests[ref],
            "bytes": len(bound.proofs[ref]),
        }
    summary_step_proofs = [pid for run_row in summary["runs"] for pid in run_row["proofs"]]
    assert summary_step_proofs == [expected_ids[step.proof] for step in bound_steps]
    assert summary_step_proofs[0] == summary_step_proofs[1] == expected_ids[step_ref]
    for run_row in summary["runs"]:
        assert all(pid in summary["proofs"] for pid in run_row["proofs"])

    for unsafe_verifier in ("ver-" + "a" * 32, "/tmp/private-verifier"):
        with pytest.raises(Refused, match="^unsafe-output$"):
            journey_exchange.bound_to_record(replace(bound, verifier=unsafe_verifier))

    tampered = json.loads(json.dumps(envelope))
    tampered["proofs"][obs_ref]["sha256"] = "0" * 64
    with pytest.raises(Refused, match="^missing-source-bytes$"):
        journey_exchange.bind_submission(
            ctx["batch"],
            checkout=ctx["checkout"],
            out_dir=ctx["out_dir"],
            envelope=tampered,
            rehearsal=True,
            expected_assignment_id=assignment_id,
            verify_skill=ctx["verify_skill"],
        )


def _bind_for_replay(
    tmp_path: Path,
    *,
    challenge_kind: str = "stale",
    dependencies: tuple[str, ...] = ("db",),
    permitted: tuple[str, ...] = ("db",),
    simulated: tuple[str, ...] = ("mail",),
    attempts: tuple[int, ...] = (1,),
    step_limit: int | None = None,
    fidelity_override: dict[str, str] | None = None,
    with_run_proof_state: bool = True,
    mutate_envelope=None,
) -> tuple[dict, journey_exchange.BoundSubmission]:
    checkout, base, v1, _, skill = _make_git_checkout(tmp_path)
    cand = _verified_candidate(
        parent="7601",
        journey="cart.replay",
        base=base,
        head=v1,
        challenge_kind=challenge_kind,
        dependencies=dependencies,
    )
    raw = _batch(cand)
    batch = journey_verify.load_batch(json.dumps(raw, sort_keys=True))
    out_dir = tmp_path / "exchange-out"
    journey_exchange.export_assignments(
        batch,
        checkout=checkout,
        out_dir=out_dir,
        verifier="ver-1",
        rehearsal=True,
        permitted=permitted,
        simulated=simulated,
        verify_skill=skill,
        rng=random.Random(13),
    )
    sealed = json.loads((out_dir / "sealed" / "assignments.json").read_text(encoding="utf-8"))
    assignment_id = sealed["assignments"][0]["assignment_id"]
    verified = journey_exchange.verify_assignment(
        batch,
        checkout=checkout,
        out_dir=out_dir,
        assignment_id=assignment_id,
        rehearsal=True,
        verify_skill=skill,
    )
    envelope = _valid_envelope(verified)
    if fidelity_override is not None:
        envelope["report"]["dependencies"] = dict(fidelity_override)
    runs, proofs, _ = _valid_runs_and_proofs(verified, attempts=attempts, step_limit=step_limit)
    if with_run_proof_state:
        for idx, run in enumerate(runs, start=1):
            run["before"]["proof"] = f"runs/{run['target']}/{run['arm']}/a{run['attempt']}/before-{idx}.http"
            run["after"]["proof"] = f"runs/{run['target']}/{run['arm']}/a{run['attempt']}/after-{idx}.http"
    for obs in envelope["report"]["observations"]:
        for ref in obs["proof"]:
            if ref not in proofs:
                proofs[ref] = _proof_entry(f"obs-proof:{ref}".encode("utf-8"))
    envelope["runs"] = runs
    envelope["proofs"] = proofs
    if mutate_envelope is not None:
        mutate_envelope(envelope, verified)
    bound = journey_exchange.bind_submission(
        batch,
        checkout=checkout,
        out_dir=out_dir,
        envelope=envelope,
        rehearsal=True,
        expected_assignment_id=assignment_id,
        verify_skill=skill,
    )
    return {"out_dir": out_dir, "verified": verified, "batch": batch, "checkout": checkout}, bound


def test_replay_submission_supported_and_stores_receipts(tmp_path, offline):
    read_dir = tmp_path / "read-case"
    read_dir.mkdir()
    ctx, bound = _bind_for_replay(read_dir, challenge_kind="stale", dependencies=("db",), simulated=("mail",))

    replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert isinstance(replay, journey_exchange.ReplayOutcome)
    assert replay.verdict == "supported"
    assert replay.outcome.verdict == "supported"
    assert replay.outcome.completed is True
    assert replay.outcome.complete is True
    assert replay.outcome.scope == "control"
    assert replay.outcome.rehearsal is True
    assert replay.rehearsal is True
    assert replay.simulated == ()
    assert replay.result.assessment is not None
    assert replay.result.assessment.subject.verifier == bound.verifier

    plan = bound.verified.entry.candidate.challenge
    assert plan is not None
    expected_steps = sum(len(arm.steps) for arm in plan.challenge.arms)
    assert replay.outcome.artifacts_verified == expected_steps
    assert all(attempt.status == "passed" for attempt in replay.result.attempts)
    assert all("proof" not in (attempt.before or {}) and "proof" not in (attempt.after or {}) for attempt in replay.result.attempts)

    assert [c.obligation for c in replay.credits] == ["end", "effect", "base", "dependency:db"]
    assert all(c.credited is True and c.unverified is None for c in replay.credits)

    receipt_files = sorted((ctx["out_dir"] / "artifacts" / "journey-run").iterdir())
    assert len(receipt_files) == expected_steps
    stored_bytes = {path.read_bytes() for path in receipt_files}
    expected_bytes = {
        bound.proofs[step.proof]
        for run in bound.runs
        if run.role == "head" and run.attempt == 1
        for step in run.steps
    }
    assert stored_bytes == expected_bytes

    with pytest.raises(AttributeError):
        replay.simulated = ("db",)
    with pytest.raises(Refused, match="^synthetic-control$"):
        journey_exchange.replay_submission(replace(bound, project=journey_verify.CONTROL_PROJECT), out_dir=ctx["out_dir"])
    with pytest.raises(Refused, match="^unsafe-output-dir$"):
        journey_exchange.replay_submission(bound, out_dir=journey_verify.ROOT / "tmp-replay-out")

    write_dir = tmp_path / "write-case"
    write_dir.mkdir()
    w_ctx, w_bound = _bind_for_replay(write_dir, challenge_kind="write", dependencies=("db",), simulated=())
    w_replay = journey_exchange.replay_submission(w_bound, out_dir=w_ctx["out_dir"], now=lambda: 1_797_638_400)
    assert w_replay.verdict == "supported"
    assert all(attempt.persisted == "held" for attempt in w_replay.result.attempts)
    assert all(c.credited is True and c.unverified is None for c in w_replay.credits)


def test_replay_submission_simulated_dependency_inconclusive(tmp_path, offline):
    mail_dir = tmp_path / "mail-sim"
    mail_dir.mkdir()
    ctx, bound = _bind_for_replay(
        mail_dir,
        challenge_kind="stale",
        dependencies=("db", "mail"),
        permitted=("db",),
        simulated=("mail",),
    )
    replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert replay.verdict == "inconclusive"
    assert replay.outcome.completed is False
    assert replay.simulated == ("mail",)
    by_obligation = {c.obligation: c for c in replay.credits}
    assert by_obligation["dependency:mail"] == journey_exchange.ObligationCredit(
        "dependency:mail", credited=False, unverified="simulated"
    )
    assert by_obligation["dependency:db"] == journey_exchange.ObligationCredit(
        "dependency:db", credited=True, unverified=None
    )
    for ob in ("end", "effect", "base"):
        assert by_obligation[ob] == journey_exchange.ObligationCredit(ob, credited=False, unverified="simulated")

    upgraded_report = replace(bound.report, fidelity={"db": "real", "mail": "real"})
    cannot_upgrade = journey_exchange.replay_submission(
        replace(bound, report=upgraded_report),
        out_dir=tmp_path / "cannot-upgrade",
        now=lambda: 1_797_638_400,
    )
    assert cannot_upgrade.verdict == "inconclusive"
    assert cannot_upgrade.simulated == ("mail",)

    downgrade_dir = tmp_path / "db-downgraded"
    downgrade_dir.mkdir()
    d_ctx, d_bound = _bind_for_replay(
        downgrade_dir,
        challenge_kind="stale",
        dependencies=("db",),
        permitted=("db",),
        simulated=("mail",),
        fidelity_override={"db": "simulated", "mail": "simulated"},
    )
    d_replay = journey_exchange.replay_submission(d_bound, out_dir=d_ctx["out_dir"], now=lambda: 1_797_638_400)
    assert d_replay.verdict == "inconclusive"
    assert d_replay.outcome.completed is False
    assert d_replay.simulated == ("db",)
    d_by_ob = {c.obligation: c for c in d_replay.credits}
    assert set(d_by_ob) == {"end", "effect", "base", "dependency:db"}
    for ob in ("end", "effect", "base", "dependency:db"):
        assert d_by_ob[ob] == journey_exchange.ObligationCredit(ob, credited=False, unverified="simulated")


@pytest.mark.parametrize("mode", ["missing_head_arm_run", "truncated_steps"])
def test_replay_submission_missing_run_or_step_unavailable(tmp_path, offline, mode):
    ctx, bound = _bind_for_replay(
        tmp_path,
        challenge_kind="stale",
        dependencies=("db",),
        simulated=(),
        step_limit=1 if mode == "truncated_steps" else None,
    )
    if mode == "missing_head_arm_run":
        dropped_arm = bound.verified.entry.candidate.challenge.challenge.arms[-1].id
        kept_runs = tuple(run for run in bound.runs if not (run.role == "head" and run.arm_id == dropped_arm))
        bound = replace(bound, runs=kept_runs)

    replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert replay.verdict == "unavailable(observation)"
    assert replay.outcome.unavailable == ("observation",)
    assert replay.outcome.completed is False
    assert all(not c.credited for c in replay.credits)


def test_replay_submission_reset_drift(tmp_path, offline):
    def drift_second_arm(envelope, verified):
        head_label = next(label for label, spec in verified.targets.items() if spec["role"] == "head")
        second_arm_ref = next(
            ref for ref, spec in verified.assignment["arms"].items() if spec["role"] != "control"
        )
        drifted = next(
            run for run in envelope["runs"] if run["target"] == head_label and run["arm"] == second_arm_ref
        )
        drifted["before"]["screen"] = "leaked-previous-state"

    arm_dir = tmp_path / "arm-drift"
    arm_dir.mkdir()
    ctx, bound = _bind_for_replay(
        arm_dir,
        challenge_kind="stale",
        dependencies=("db",),
        simulated=(),
        mutate_envelope=drift_second_arm,
    )
    replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert any(attempt.status == "reset-unconfirmed" for attempt in replay.result.attempts)
    assert "reset-unconfirmed" in replay.outcome.incomplete_reasons
    assert replay.verdict != "supported"
    assert replay.outcome.completed is False
    assert all(not c.credited for c in replay.credits)

    def drift_reproduction_attempt(envelope, verified):
        head_label = next(label for label, spec in verified.targets.items() if spec["role"] == "head")
        control_ref = next(
            ref for ref, spec in verified.assignment["arms"].items() if spec["role"] == "control"
        )
        attempt1 = next(
            run
            for run in envelope["runs"]
            if run["target"] == head_label and run["arm"] == control_ref and run["attempt"] == 1
        )
        attempt2 = next(
            run
            for run in envelope["runs"]
            if run["target"] == head_label and run["arm"] == control_ref and run["attempt"] == 2
        )
        attempt1["steps"][0]["failed"] = True
        attempt2["before"]["screen"] = "drifted-after-reset"

    rep_dir = tmp_path / "repro-drift"
    rep_dir.mkdir()
    r_ctx, r_bound = _bind_for_replay(
        rep_dir,
        challenge_kind="stale",
        dependencies=("db",),
        simulated=(),
        attempts=(1, 2),
        mutate_envelope=drift_reproduction_attempt,
    )
    r_replay = journey_exchange.replay_submission(r_bound, out_dir=r_ctx["out_dir"], now=lambda: 1_797_638_400)
    assert any(attempt.status == "reset-unconfirmed" for attempt in r_replay.result.attempts)
    assert "reset-unconfirmed" in r_replay.outcome.incomplete_reasons
    assert r_replay.verdict != "supported"
    assert all(not c.credited for c in r_replay.credits)


def test_replay_submission_read_only_local_write_unsafe(tmp_path, offline):
    ctx, bound = _bind_for_replay(tmp_path, challenge_kind="stale", dependencies=("db",), simulated=())
    mutated_runs = []
    mutated = False
    for run in bound.runs:
        if run.role == "head" and not mutated:
            new_steps = (replace(run.steps[0], kind="local-write"), *run.steps[1:])
            mutated_runs.append(replace(run, steps=new_steps))
            mutated = True
        else:
            mutated_runs.append(run)
    assert mutated
    tampered = replace(bound, runs=tuple(mutated_runs))

    replay = journey_exchange.replay_submission(tampered, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert any(attempt.status == "unsafe-effect" for attempt in replay.result.attempts)
    assert "unsafe-effect" in replay.outcome.incomplete_reasons
    assert replay.verdict != "supported"
    assert replay.outcome.completed is False
    assert replay.outcome.complete is False
    assert all(not c.credited for c in replay.credits)


def test_replay_submission_contradicted_with_base_reruns(tmp_path, offline):
    def fail_head_adverse(envelope, verified):
        head_label = next(label for label, spec in verified.targets.items() if spec["role"] == "head")
        adverse_ref = next(
            ref for ref, spec in verified.assignment["arms"].items() if spec["role"] == "adverse"
        )
        for run in envelope["runs"]:
            if run["target"] == head_label and run["arm"] == adverse_ref:
                run["steps"][-1]["failed"] = True

    ctx, bound = _bind_for_replay(
        tmp_path,
        challenge_kind="stale",
        dependencies=("db",),
        simulated=(),
        attempts=(1, 2),
        mutate_envelope=fail_head_adverse,
    )
    replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
    assert replay.verdict == "contradicted"
    assert replay.outcome.completed is True
    assert replay.outcome.attribution == "introduced"
    assert sum(1 for attempt in replay.result.attempts if attempt.role == "base") == journey_assessment.REPEATS
    assert all(not c.credited for c in replay.credits)


def test_replay_submission_audits_unopened_attempts_for_unsafe_effect_and_reset_drift(tmp_path, offline):
    clean_dir = tmp_path / "clean-two-attempts"
    clean_dir.mkdir()
    clean_ctx, clean_bound = _bind_for_replay(
        clean_dir,
        challenge_kind="stale",
        dependencies=("db",),
        simulated=(),
        attempts=(1, 2),
    )
    clean_replay = journey_exchange.replay_submission(
        clean_bound, out_dir=clean_ctx["out_dir"], now=lambda: 1_797_638_400
    )
    assert clean_replay.verdict == "supported"
    assert clean_replay.outcome.completed is True
    assert clean_replay.outcome.incomplete_reasons == ()
    assert all(c.credited is True for c in clean_replay.credits)

    write_dir = tmp_path / "clean-write-two-attempts"
    write_dir.mkdir()
    write_ctx, write_bound = _bind_for_replay(
        write_dir,
        challenge_kind="write",
        dependencies=("db",),
        simulated=(),
        attempts=(1, 2),
    )
    write_replay = journey_exchange.replay_submission(
        write_bound, out_dir=write_ctx["out_dir"], now=lambda: 1_797_638_400
    )
    assert write_replay.verdict == "supported"
    assert write_replay.outcome.incomplete_reasons == ()
    assert all(c.credited is True for c in write_replay.credits)

    cases = (
        ("head-a2-write", "head", 2, True, False, ("unsafe-effect",)),
        ("head-a2-drift", "head", 2, False, True, ("reset-unconfirmed",)),
        ("base-a1-write", "base", 1, True, False, ("unsafe-effect",)),
        ("base-a2-drift", "base", 2, False, True, ("reset-unconfirmed",)),
        ("head-a2-both", "head", 2, True, True, ("reset-unconfirmed", "unsafe-effect")),
    )
    for name, role, attempt_num, add_write, add_drift, expected_reasons in cases:
        def mutate(envelope, verified, *, _role=role, _attempt=attempt_num, _write=add_write, _drift=add_drift):
            target_run = next(
                run
                for run in envelope["runs"]
                if run["attempt"] == _attempt
                and verified.targets[run["target"]]["role"] == _role
                and verified.assignment["arms"][run["arm"]]["role"] == "control"
            )
            if _write:
                target_run["steps"][0]["kind"] = "local-write"
            if _drift:
                target_run["before"]["screen"] = "leaked"

        case_dir = tmp_path / name
        case_dir.mkdir()
        ctx, bound = _bind_for_replay(
            case_dir,
            challenge_kind="stale",
            dependencies=("db",),
            simulated=(),
            attempts=(1, 2),
            mutate_envelope=mutate,
        )
        replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
        assert replay.verdict == "inconclusive"
        assert replay.outcome.completed is False
        assert replay.outcome.complete is False
        assert replay.outcome.incomplete_reasons == expected_reasons
        for reason in expected_reasons:
            assert any(
                attempt.status == reason and attempt.index == attempt_num for attempt in replay.result.attempts
            )
        assert all(not c.credited for c in replay.credits)


def test_replay_submission_missing_dependency_unavailable_and_uncredited(tmp_path, offline):
    for name, add_stopped_obs in (("fidelity-only", False), ("with-stopped-obs", True)):
        def mark_missing(envelope, _verified, *, _stopped=add_stopped_obs):
            envelope["report"]["dependencies"]["db"] = "missing"
            if _stopped:
                envelope["report"]["observations"].append({
                    "obligation": "dependency:db",
                    "result": "stopped",
                    "seen": "database was unavailable during verification",
                    "proof": [],
                    "missing": "database unavailable",
                })
                envelope["report"]["missing"] = ["database unavailable"]

        case_dir = tmp_path / name
        case_dir.mkdir()
        ctx, bound = _bind_for_replay(
            case_dir,
            challenge_kind="stale",
            dependencies=("db",),
            permitted=("db",),
            simulated=(),
            attempts=(1, 2),
            mutate_envelope=mark_missing,
        )
        replay = journey_exchange.replay_submission(bound, out_dir=ctx["out_dir"], now=lambda: 1_797_638_400)
        assert replay.verdict == "unavailable(db)"
        assert replay.outcome.unavailable == ("db",)
        assert replay.outcome.incomplete_reasons == ("missing-dependency",)
        assert replay.outcome.completed is False
        assert replay.outcome.complete is False
        assert replay.outcome.artifacts_verified == 0
        assert all(not c.credited and c.unverified is None for c in replay.credits)

    mixed_dir = tmp_path / "missing-db-simulated-mail"
    mixed_dir.mkdir()
    m_ctx, m_bound = _bind_for_replay(
        mixed_dir,
        challenge_kind="stale",
        dependencies=("db", "mail"),
        permitted=("db",),
        simulated=("mail",),
        fidelity_override={"db": "missing", "mail": "simulated"},
    )
    m_replay = journey_exchange.replay_submission(m_bound, out_dir=m_ctx["out_dir"], now=lambda: 1_797_638_400)
    assert m_replay.verdict == "unavailable(db)"
    assert m_replay.outcome.unavailable == ("db",)
    assert m_replay.outcome.incomplete_reasons == ("missing-dependency",)
    assert m_replay.simulated == ("mail",)
    m_by_ob = {c.obligation: c for c in m_replay.credits}
    assert m_by_ob["dependency:db"] == journey_exchange.ObligationCredit(
        "dependency:db", credited=False, unverified=None
    )
    assert m_by_ob["dependency:mail"] == journey_exchange.ObligationCredit(
        "dependency:mail", credited=False, unverified="simulated"
    )
    assert all(not c.credited for c in m_replay.credits)

    both_dir = tmp_path / "missing-with-unsafe-write"
    both_dir.mkdir()

    def missing_and_write(envelope, verified):
        envelope["report"]["dependencies"]["db"] = "missing"
        target_run = next(
            run
            for run in envelope["runs"]
            if run["attempt"] == 2
            and verified.targets[run["target"]]["role"] == "head"
            and verified.assignment["arms"][run["arm"]]["role"] == "control"
        )
        target_run["steps"][0]["kind"] = "local-write"

    b_ctx, b_bound = _bind_for_replay(
        both_dir,
        challenge_kind="stale",
        dependencies=("db",),
        permitted=("db",),
        simulated=(),
        attempts=(1, 2),
        mutate_envelope=missing_and_write,
    )
    b_replay = journey_exchange.replay_submission(b_bound, out_dir=b_ctx["out_dir"], now=lambda: 1_797_638_400)
    assert b_replay.verdict == "unavailable(db)"
    assert b_replay.outcome.unavailable == ("db",)
    assert b_replay.outcome.incomplete_reasons == ("missing-dependency", "unsafe-effect")
    assert any(attempt.status == "unsafe-effect" for attempt in b_replay.result.attempts)
    assert all(not c.credited for c in b_replay.credits)

    for name, permitted_deps, simulated_deps in (
        ("unrelated-permitted-missing", ("db", "mail"), ()),
        ("unrelated-simulated-missing", ("db",), ("mail",)),
    ):
        unrelated_dir = tmp_path / name
        unrelated_dir.mkdir()
        u_ctx, u_bound = _bind_for_replay(
            unrelated_dir,
            challenge_kind="stale",
            dependencies=("db",),
            permitted=permitted_deps,
            simulated=simulated_deps,
            fidelity_override={"db": "real", "mail": "missing"},
        )
        u_replay = journey_exchange.replay_submission(u_bound, out_dir=u_ctx["out_dir"], now=lambda: 1_797_638_400)
        assert u_replay.verdict == "supported"
        assert u_replay.outcome.completed is True
        assert u_replay.outcome.incomplete_reasons == ()
        assert u_replay.simulated == ()
        assert all(c.credited is True and c.unverified is None for c in u_replay.credits)


_EXCHANGE_EID = ":".join(["1" * 16] * 4)
_EXCHANGE_BASE = ":".join(["a" * 8] * 5)
_EXCHANGE_HEAD = ":".join(["b" * 8] * 5)


def _exchange_started(**overrides) -> dict:
    return {
        "version": journey_exchange.EXCHANGE_VERSION,
        "event": "started",
        "project": PROJECT,
        "event_id": _EXCHANGE_EID,
        "assignment_id": "assign-1",
        "attempt": 1,
        "protocol": journey_verify.PROTOCOL_VERSION,
        "base": _EXCHANGE_BASE,
        "head": _EXCHANGE_HEAD,
        **overrides,
    }


def _exchange_finished(**overrides) -> dict:
    return {
        **_exchange_started(),
        "event": "finished",
        "category": "independent-project",
        "scope": "project",
        "mode": "offline-rehearsal",
        "rehearsal": True,
        "verifier": "fresh-verifier",
        "builder": "claude-bot",
        "packet_sha256": ":".join(["2" * 16] * 4),
        "completed": True,
        "complete": True,
        "verdict": "supported",
        "attribution": None,
        "unavailable": [],
        "incomplete_reasons": [],
        "simulated": ["mail"],
        "receipts_verified": 2,
        "obligations": [
            {"obligation": "end", "credited": True, "unverified": None},
            {"obligation": "dependency:mail", "credited": False, "unverified": "simulated"},
        ],
        **overrides,
    }


def test_exchange_ledger_append_validates_rows(tmp_path, monkeypatch, offline):
    monkeypatch.delenv("ORCH_STATE_DIR", raising=False)
    monkeypatch.delenv("ORCH_DASHBOARD_DIR", raising=False)
    assert journey_exchange.EXCHANGE_LEDGER_KEY == "exchange.jsonl"

    real_fsync = os.fsync
    synced_sizes: list[int] = []

    def spy_fsync(fd: int) -> None:
        synced_sizes.append(os.fstat(fd).st_size)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    ledger = tmp_path / "out" / journey_exchange.EXCHANGE_LEDGER_KEY
    rows = [_exchange_started(), _exchange_finished(), _exchange_started(attempt=2)]
    for row in rows:
        journey_exchange.append_exchange_ledger(ledger, row)
    assert len(synced_sizes) == len(rows) and synced_sizes == sorted(set(synced_sizes)) and synced_sizes[0] > 0
    assert stat.S_IMODE(ledger.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600
    raw_text = ledger.read_text(encoding="utf-8")
    check_output(raw_text)
    assert raw_text.splitlines() == [journey_verify._canonical(row) for row in rows]

    end = {"obligation": "end", "credited": True, "unverified": None}
    malformed = [
        "not-a-mapping",
        _exchange_started(version=2),
        _exchange_started(version=True),
        _exchange_started(event="aborted"),
        {k: v for k, v in _exchange_started().items() if k != "head"},
        _exchange_started(extra=1),
        _exchange_started(category="independent-project"),
        {k: v for k, v in _exchange_finished().items() if k != "obligations"},
        _exchange_finished(category="control"),
        _exchange_finished(scope="control"),
        _exchange_finished(mode="live"),
        _exchange_finished(rehearsal=False),
        _exchange_started(project=journey_verify.CONTROL_PROJECT),
        _exchange_finished(project=journey_verify.CONTROL_PROJECT),
        _exchange_started(project="Not A Project"),
        _exchange_finished(verifier="claude-bot"),
        _exchange_finished(verifier="Claude-Bot"),
        _exchange_finished(verifier=" fresh"),
        _exchange_started(attempt=0),
        _exchange_started(attempt=True),
        _exchange_started(event_id="1" * 64),
        _exchange_started(base="a" * 40),
        _exchange_started(head="b" * 40),
        _exchange_finished(packet_sha256="2" * 64),
        _exchange_started(assignment_id="has space"),
        _exchange_started(protocol="journey verify/1"),
        _exchange_started(protocol=""),
        _exchange_finished(completed=True, complete=False),
        _exchange_finished(completed=1),
        _exchange_finished(complete="yes"),
        _exchange_finished(receipts_verified=-1),
        _exchange_finished(receipts_verified=True),
        _exchange_finished(verdict=""),
        _exchange_finished(attribution=" same-author"),
        _exchange_finished(unavailable="db"),
        _exchange_finished(incomplete_reasons=[""]),
        _exchange_finished(simulated=[1]),
        _exchange_finished(obligations=[]),
        _exchange_finished(obligations=[end, end]),
        _exchange_finished(obligations=[{"obligation": "end", "credited": True}]),
        _exchange_finished(obligations=[{**end, "extra": 1}]),
        _exchange_finished(obligations=[{**end, "credited": 1}]),
        _exchange_finished(obligations=[{**end, "unverified": "simulated"}]),
        _exchange_finished(obligations=[{**end, "credited": False, "unverified": "skipped"}]),
        _exchange_finished(obligations=[{**end, "obligation": "has space"}]),
        _exchange_finished(obligations=["end"]),
    ]
    fresh = tmp_path / "malformed" / journey_exchange.EXCHANGE_LEDGER_KEY
    for row in malformed:
        with pytest.raises(Refused, match="^invalid-ledger$"):
            journey_exchange.append_exchange_ledger(fresh, row)
    assert not fresh.parent.exists()
    assert ledger.read_text(encoding="utf-8") == raw_text

    unsafe = tmp_path / "unsafe" / journey_exchange.EXCHANGE_LEDGER_KEY
    for row in (
        _exchange_finished(attribution="/Users/alice/secret"),
        _exchange_finished(attribution="a" * 40),
        _exchange_finished(verdict="ghp_" + "a" * 20),
    ):
        with pytest.raises(Refused, match="^unsafe-output$"):
            journey_exchange.append_exchange_ledger(unsafe, row)
    assert not unsafe.parent.exists()

    symlink_ledger = tmp_path / "link.jsonl"
    symlink_ledger.symlink_to(ledger)
    dangling = tmp_path / "dangling.jsonl"
    dangling.symlink_to(tmp_path / "missing.jsonl")
    dir_ledger = tmp_path / "dir-ledger"
    dir_ledger.mkdir()
    for bad_path in (
        journey_verify.ROOT / journey_exchange.EXCHANGE_LEDGER_KEY,
        Path("/srv/orch") / journey_exchange.EXCHANGE_LEDGER_KEY,
        symlink_ledger,
        dangling,
        dir_ledger,
    ):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            journey_exchange.append_exchange_ledger(bad_path, _exchange_started())
    assert not (tmp_path / "missing.jsonl").exists()
    assert ledger.read_text(encoding="utf-8") == raw_text


def test_exchange_ledger_append_refuses_symlinked_directory(tmp_path, monkeypatch, offline):
    monkeypatch.delenv("ORCH_STATE_DIR", raising=False)
    monkeypatch.delenv("ORCH_DASHBOARD_DIR", raising=False)
    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    real.chmod(0o755)
    (tmp_path / "alias").symlink_to(real, target_is_directory=True)
    (real / "nested").mkdir(mode=0o755)
    for bad_path in (
        tmp_path / "alias" / journey_exchange.EXCHANGE_LEDGER_KEY,
        tmp_path / "alias" / "nested" / journey_exchange.EXCHANGE_LEDGER_KEY,
        tmp_path / "alias" / "fresh" / journey_exchange.EXCHANGE_LEDGER_KEY,
        tmp_path / "alias" / "nested" / ".." / journey_exchange.EXCHANGE_LEDGER_KEY,
    ):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            journey_exchange.append_exchange_ledger(bad_path, _exchange_started())
    assert stat.S_IMODE(real.stat().st_mode) == 0o755
    assert stat.S_IMODE((real / "nested").stat().st_mode) == 0o755
    assert sorted(p.name for p in real.iterdir()) == ["nested"]

    journey_exchange.append_exchange_ledger(real / journey_exchange.EXCHANGE_LEDGER_KEY, _exchange_started())
    assert len((real / journey_exchange.EXCHANGE_LEDGER_KEY).read_text(encoding="utf-8").splitlines()) == 1


def test_exchange_ledger_roundtrip(tmp_path, offline):
    path = tmp_path / "out" / journey_exchange.EXCHANGE_LEDGER_KEY
    load = journey_exchange.load_exchange_ledger
    empty = journey_exchange.ExchangeLedgerState(None, {}, {}, {}, {})
    assert load(path, project=PROJECT) == empty
    assert not path.parent.exists()
    for project in (journey_verify.CONTROL_PROJECT, "Not A Project"):
        with pytest.raises(Refused, match="^project-mismatch$"):
            load(path, project=project)
    path.parent.mkdir()
    path.touch()
    assert load(path) == empty

    retry = _EXCHANGE_EID.replace("1", "2")
    pending = _EXCHANGE_EID.replace("1", "3")
    first = (_EXCHANGE_EID, "assign-1")
    parallel = (_EXCHANGE_EID, "assign-2")
    second = (retry, "assign-1")
    third = (pending, "assign-1")
    rows = [
        _exchange_started(),
        _exchange_started(assignment_id="assign-2"),
        _exchange_finished(),
        _exchange_finished(assignment_id="assign-2", completed=False),
        _exchange_started(event_id=retry),
        _exchange_started(event_id=retry, attempt=2),
        _exchange_finished(event_id=retry, attempt=2),
        _exchange_started(event_id=pending),
        _exchange_finished(event_id=pending, completed=False),
        _exchange_started(event_id=pending, attempt=2),
    ]
    for row in rows:
        journey_exchange.append_exchange_ledger(path, row)
    original = path.read_bytes()
    state = load(path, project=PROJECT)
    assert state == load(str(path))
    assert path.read_bytes() == original
    assert state.project == PROJECT and state.records == len(rows)
    assert state.bases == dict.fromkeys((_EXCHANGE_EID, retry, pending), _EXCHANGE_BASE)
    assert state.incomplete_attempts == {parallel: (1,), second: (1,), third: (1, 2)}
    assert state.next_attempts == {first: 2, parallel: 2, second: 3, third: 3}
    assert state.finished == {
        key: {name: tuple(v) if isinstance(v, list) else v for name, v in row.items()}
        for key, row in ((first, rows[2]), (parallel, rows[3]), (second, rows[6]), (third, rows[8]))
    }
    assert state.completed == {_EXCHANGE_EID: state.finished[first], retry: state.finished[second]}
    with pytest.raises(AttributeError):
        state.records = 0
    for mapping in (
        state.finished, state.completed, state.incomplete_attempts, state.next_attempts, state.bases,
        state.finished[first], state.completed[retry], state.finished[first]["obligations"][0],
    ):
        with pytest.raises(TypeError):
            mapping["new"] = 1

    journey_exchange.append_exchange_ledger(path, _exchange_finished(event_id=pending, attempt=2))
    retried = load(path)
    assert retried.finished[third]["attempt"] == 2
    assert retried.completed[pending] == retried.finished[third]
    assert retried.incomplete_attempts[third] == (1,)
    assert state.finished[third]["attempt"] == 1


def test_exchange_ledger_roundtrip_refuses_invalid_history(tmp_path, offline):
    path = tmp_path / journey_exchange.EXCHANGE_LEDGER_KEY
    start, finish = _exchange_started(), _exchange_finished()
    parallel = _exchange_started(assignment_id="assign-2")
    for rows in (
        [_exchange_started(attempt=2)],
        [start, start],
        [start, _exchange_started(attempt=3)],
        [finish],
        [start, _exchange_finished(assignment_id="assign-2")],
        [start, _exchange_finished(attempt=2)],
        [start, _exchange_finished(protocol="other")],
        [start, _exchange_finished(base=_EXCHANGE_HEAD)],
        [start, _exchange_finished(head=_EXCHANGE_BASE)],
        [start, finish, _exchange_started(attempt=2)],
        [start, finish, parallel],
        [start, parallel, finish, _exchange_finished(assignment_id="assign-2")],
        [start, dict(parallel, base=_EXCHANGE_HEAD)],
        [_exchange_started(project=journey_verify.CONTROL_PROJECT)],
        [start, _exchange_finished(verifier=finish["builder"])],
        [start, _exchange_finished(receipts_verified=False)],
        [start, _exchange_finished(obligations=[])],
    ):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        with pytest.raises(Refused, match="^invalid-ledger$"):
            journey_exchange.load_exchange_ledger(path)

    encoded = json.dumps(start).encode()
    for data in (
        b'{"attempt":1,' + encoded[1:], b'{"attempt":NaN}', b'{"attempt":Infinity}',
        encoded + b"\n\n", b" \t\n", b"\xff", b"[]", b"{",
    ):
        path.write_bytes(data)
        with pytest.raises(Refused, match="^invalid-ledger$"):
            journey_exchange.load_exchange_ledger(path)

    path.write_bytes(encoded + b"\n")
    with pytest.raises(Refused, match="^project-mismatch$"):
        journey_exchange.load_exchange_ledger(path, project="other")
    journey_exchange.append_exchange_ledger(path, dict(parallel, project="other"))
    with pytest.raises(Refused, match="^project-mismatch$"):
        journey_exchange.load_exchange_ledger(path)

    path.write_bytes(encoded + b"\n" + json.dumps(_exchange_finished(attribution="a" * 40)).encode())
    with pytest.raises(Refused, match="^unsafe-output$"):
        journey_exchange.load_exchange_ledger(path)


def test_exchange_ledger_roundtrip_refuses_unsafe_paths(tmp_path, offline):
    name = journey_exchange.EXCHANGE_LEDGER_KEY
    real = tmp_path / "out"
    real.mkdir()
    path = real / name
    path.write_bytes(b"unchanged")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    link = tmp_path / "link"
    link.symlink_to(path)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")
    for bad_path in (
        journey_verify.ROOT / name, Path("/srv/orch") / name, link, dangling, real,
        alias / name, alias / "fresh" / name, alias / ".." / name,
    ):
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            journey_exchange.load_exchange_ledger(bad_path)
    assert path.read_bytes() == b"unchanged"
    assert not (real / "fresh").exists()
    assert not (tmp_path / "missing").exists()


@pytest.fixture
def exchange_import(tmp_path, offline):
    ctx = _exported(tmp_path)
    assignment = ctx["sealed"]["assignments"][0]
    args = {key: ctx[key] for key in ("batch", "checkout", "out_dir", "verify_skill")}
    args["rehearsal"] = True
    verified = journey_exchange.verify_assignment(**args, assignment_id=assignment["assignment_id"])
    args["expected_assignment_id"] = assignment["assignment_id"]
    args["envelope"] = _full_submission_envelope(verified)
    return ctx, args, ctx["out_dir"] / "exchange.jsonl"


@pytest.mark.parametrize("orphan,missing", [(False, False), (True, False), (False, True)])
def test_exchange_ledger_import_submission_records_once(exchange_import, monkeypatch, orphan, missing):
    ctx, args, path = exchange_import
    assignment = ctx["sealed"]["assignments"][0]
    identity = {key: assignment[key] for key in ("event_id", "assignment_id", "protocol", "base", "head")}
    if orphan:
        journey_exchange.append_exchange_ledger(path, _exchange_started(**identity))
    if missing:
        args["envelope"]["report"]["dependencies"]["db"] = "missing"

    replay = journey_exchange.replay_submission
    outcomes = []

    def record_replay(bound, **kwargs):
        with pytest.raises(Refused, match="^output-busy$"):
            journey_exchange.import_submission(**args)
        outcomes.append(replay(bound, **kwargs))
        return outcomes[-1]

    monkeypatch.setattr(journey_exchange, "replay_submission", record_replay)
    result = journey_exchange.import_submission(**args)
    assert result["status"] == "imported"
    replayed, = outcomes
    outcome = replayed.outcome
    assert outcome.verdict == ("unavailable(db)" if missing else "supported")
    assert outcome.completed == (not missing)
    assert (outcome.artifacts_verified > 0) == (not missing)
    assert all(credit.credited == (not missing) for credit in replayed.credits)
    attempt = 2 if orphan else 1
    started = _exchange_started(**identity, attempt=attempt)
    finished = _exchange_finished(
        **identity, attempt=attempt, packet_sha256=assignment["packet_sha256"],
        verifier=assignment["verifier"], builder=assignment["builder"],
        completed=outcome.completed, complete=outcome.complete,
        verdict=outcome.verdict, attribution=outcome.attribution,
        unavailable=list(outcome.unavailable), incomplete_reasons=list(outcome.incomplete_reasons),
        simulated=list(replayed.simulated), receipts_verified=outcome.artifacts_verified,
        obligations=[dataclasses.asdict(credit) for credit in replayed.credits],
    )
    assert result["finished"] == finished
    original = path.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    assert rows == ([_exchange_started(**identity)] if orphan else []) + [started, finished]
    assert journey_exchange.import_submission(**args) == {**result, "status": "already-imported"}
    assert path.read_bytes() == original
    assert len(outcomes) == 1


def test_exchange_ledger_import_submission_refuses_busy_mismatch_and_corrupt(exchange_import, tmp_path):
    ctx, args, path = exchange_import
    assignment = ctx["sealed"]["assignments"][0]
    with pytest.raises(Refused, match="^rehearsal-required$"):
        journey_exchange.import_submission(**{**args, "rehearsal": False})
    with pytest.raises(Refused, match="^missing-assignments$"):
        journey_exchange.import_submission(**{**args, "out_dir": tmp_path / "missing"})
    fd = os.open(ctx["out_dir"], os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(Refused, match="^output-busy$"):
            journey_exchange.import_submission(**args)
    finally:
        os.close(fd)
    assert not path.exists()

    other = {"event_id": assignment["event_id"], "base": assignment["base"]}
    start = _exchange_started(**other)

    def line(row):
        return json.dumps(row).encode() + b"\n"

    for reason, data in (
        ("project-mismatch", line(dict(start, project="other"))),
        ("base-mismatch", line(dict(start, base=_EXCHANGE_BASE))),
        ("event-completed", line(start) + line(_exchange_finished(**other))),
        ("invalid-ledger", line(dict(start, extra=True))),
        ("invalid-ledger", b"{garbage\n"),
        ("invalid-ledger", line(start).rstrip()),
    ):
        path.write_bytes(data)
        with pytest.raises(Refused, match=f"^{reason}$"):
            journey_exchange.import_submission(**args)
        assert path.read_bytes() == data
    assert not (ctx["out_dir"] / "artifacts").exists()


def test_exchange_ledger_import_submission_refuses_directory_alias(exchange_import, tmp_path):
    ctx, args, path = exchange_import
    alias = tmp_path / "alias"
    alias.symlink_to(ctx["out_dir"], target_is_directory=True)
    with pytest.raises(Refused, match="^unsafe-output-dir$"):
        journey_exchange.import_submission(**dict(args, out_dir=alias))
    assert not path.exists()


def test_exchange_ledger_import_submission_binds_first(exchange_import, tmp_path, capsys):
    ctx, args, path = exchange_import
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"]), encoding="utf-8")
    return_file = tmp_path / "return.json"
    argv = [
        "import", "--batch", str(batch_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--return", str(return_file), "--rehearsal",
        "--verify-skill", "skills/verify-shop/SKILL.md", "--assignment", args["expected_assignment_id"],
    ]
    envelope = args["envelope"]
    tampered = json.loads(json.dumps(envelope))
    tampered["proofs"]["shots/end.png"]["sha256"] = "0" * 64
    missing = json.loads(json.dumps(envelope))
    del missing["proofs"]["shots/end.png"]
    swapped = dict(envelope, assignment_id=ctx["sealed"]["assignments"][1]["assignment_id"])
    for state in ("empty", "imported", "corrupt"):
        if state == "imported":
            journey_exchange.import_submission(**args)
        if state == "corrupt":
            path.write_bytes(b"not json\n")
        original = path.read_bytes() if path.exists() else None
        for bad, reason in (
            (tampered, "missing-source-bytes"),
            (missing, "missing-source-bytes"),
            (swapped, "swapped-submission"),
            (dict(envelope, verdict="supported"), "self-report"),
            ({"project": journey_verify.CONTROL_PROJECT}, "synthetic-control"),
        ):
            with pytest.raises(Refused, match=f"^{reason}$"):
                journey_exchange.import_submission(**{**args, "envelope": bad})
            return_file.write_text(json.dumps(bad), encoding="utf-8")
            assert journey_exchange.main(argv) == 2
            captured = capsys.readouterr()
            assert not captured.out
            assert captured.err.strip() == f"refused: {reason}"
            assert (path.read_bytes() if path.exists() else None) == original



def test_isolated_app_roundtrip_credits_control_once_and_holds_broken_return_and_stub(tmp_path, offline, capsys):
    checkout, base, v1, v2 = _make_app_checkout(tmp_path)
    candidates = {
        "cart.v1": _verified_candidate(parent="7401", journey="cart.v1", base=base, head=v1, challenge_kind="write", **_CART),
        "cart.v2": _verified_candidate(parent="7402", journey="cart.v2", base=base, head=v2, challenge_kind="write", **_CART),
        "receipt.mail": _verified_candidate(
            parent="7403", journey="receipt.mail", base=base, head=v1, challenge_kind="write",
            dependencies=("db", "mail"), **_ORDERS,
        ),
    }
    sessions, mail_log = _run_blind_sessions(tmp_path, checkout, base, candidates, mail_mode="accept")
    assert mail_log.read_text(encoding="utf-8").strip()
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(_batch(*candidates.values())), encoding="utf-8")
    out_dir = tmp_path / "exchange-out"
    ledger_path = out_dir / journey_exchange.EXCHANGE_LEDGER_KEY

    def run_import(s: _Session) -> dict:
        return_file = tmp_path / "returns" / f"{s.record['assignment_id']}.json"
        return_file.parent.mkdir(exist_ok=True)
        return_file.write_text(json.dumps(s.envelope), encoding="utf-8")
        argv = [
            "import", "--batch", str(batch_file), "--checkout", str(checkout), "--out", str(out_dir),
            "--return", str(return_file), "--rehearsal",
        ]
        assert journey_exchange.main(argv) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        return json.loads(captured.out)

    imported = {}
    for s in sessions:
        imported[s.record["journey"]] = run_import(s)
        assert imported[s.record["journey"]]["status"] == "imported"
    finished = {journey: result["finished"] for journey, result in imported.items()}

    head_failures = {}
    for s in sessions:
        for run in s.envelope["runs"]:
            if s.record["targets"][run["target"]]["role"] == "head":
                failed = [step for step in run["steps"] if step["failed"]]
                head_failures.setdefault(s.record["journey"], []).append(bool(failed))
                for step in failed:
                    assert b" 500 " in s.proof(step["proof"])
    assert all(head_failures["cart.v2"]) and len(head_failures["cart.v2"]) >= journey_assessment.REPEATS
    assert not any(head_failures["cart.v1"]) and not any(head_failures["receipt.mail"])

    def credits(row: dict) -> dict:
        return {o["obligation"]: (o["credited"], o["unverified"]) for o in row["obligations"]}

    control, broken, stubbed = finished["cart.v1"], finished["cart.v2"], finished["receipt.mail"]
    assert (control["verdict"], control["completed"], control["simulated"]) == ("supported", True, [])
    assert credits(control) == {ob: (True, None) for ob in ("end", "effect", "base", "dependency:db")}
    assert (broken["verdict"], broken["attribution"], broken["completed"]) == ("contradicted", "introduced", True)
    assert credits(broken) == {ob: (False, None) for ob in ("end", "effect", "base", "dependency:db")}
    assert (stubbed["verdict"], stubbed["completed"], stubbed["simulated"]) == ("inconclusive", False, ["mail"])
    assert stubbed["incomplete_reasons"] == ["simulated"]
    assert credits(stubbed) == {
        **{ob: (False, "simulated") for ob in ("end", "effect", "base")},
        "dependency:db": (True, None),
        "dependency:mail": (False, "simulated"),
    }

    ledger_bytes = ledger_path.read_bytes()
    receipts = sorted((out_dir / "artifacts" / "journey-run").iterdir())
    for s in sessions:
        assert run_import(s) == {**imported[s.record["journey"]], "status": "already-imported"}
    assert ledger_path.read_bytes() == ledger_bytes
    assert sorted((out_dir / "artifacts" / "journey-run").iterdir()) == receipts

    ledger = journey_exchange.load_exchange_ledger(ledger_path, project=PROJECT)
    assert ledger.records == 2 * len(sessions)
    assert sorted(row["verdict"] for row in ledger.completed.values()) == ["contradicted", "supported"]
    credited = [(row["assignment_id"], o["obligation"]) for row in ledger.finished.values()
                for o in row["obligations"] if o["credited"]]
    assert sorted(credited) == sorted(
        [(control["assignment_id"], ob) for ob in ("end", "effect", "base", "dependency:db")]
        + [(stubbed["assignment_id"], "dependency:db")]
    )


@pytest.mark.parametrize("command", ["export", "import", "status"])
def test_output_refuses_checkout_and_state_dirs(tmp_path, monkeypatch, offline, capsys, command):
    ctx = _exported(tmp_path)
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")
    assignment = ctx["sealed"]["assignments"][0]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=assignment["assignment_id"], rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    envelope = _full_submission_envelope(verified)
    return_file = tmp_path / "return.json"
    return_file.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")

    state_dir = tmp_path / "state-dir"
    dash_dir = tmp_path / "dash-dir"
    monkeypatch.setenv("ORCH_STATE_DIR", str(state_dir))
    monkeypatch.setenv("ORCH_DASHBOARD_DIR", str(dash_dir))

    benign = tmp_path / "benign-out"
    benign.mkdir()
    alias = tmp_path / "alias-out"
    alias.symlink_to(benign, target_is_directory=True)
    existing_alias = tmp_path / "existing-alias"
    existing_alias.symlink_to(ctx["out_dir"], target_is_directory=True)

    root_sub = journey_verify.ROOT / "exchange-out-should-not-exist"
    bad_targets = [
        ctx["checkout"],
        ctx["checkout"] / "sub",
        ctx["checkout"].parent,
        journey_verify.ROOT,
        root_sub,
        state_dir / "out",
        dash_dir / "out",
        alias,
        alias / "nested",
        existing_alias,
    ]
    before_snapshots = {
        path: sorted(p.name for p in path.iterdir())
        for path in (ctx["checkout"], ctx["checkout"].parent, benign, ctx["out_dir"])
    }
    nonexistent = [ctx["checkout"] / "sub", root_sub, state_dir, dash_dir, benign / "nested"]
    root_artifacts = [
        journey_verify.ROOT / name
        for name in ("sealed", "tasks", journey_exchange.EXCHANGE_LEDGER_KEY, journey_exchange.EXCHANGE_RESULTS_KEY)
        if not (journey_verify.ROOT / name).exists()
    ]

    for bad_out in bad_targets:
        with pytest.raises(Refused, match="^unsafe-output-dir$"):
            if command == "export":
                journey_exchange.export_assignments(
                    ctx["batch"], checkout=ctx["checkout"], out_dir=bad_out,
                    verifier="ver-1", rehearsal=True, permitted=("db",),
                )
            elif command == "import":
                journey_exchange.import_submission(
                    ctx["batch"], checkout=ctx["checkout"], out_dir=bad_out,
                    envelope=envelope, rehearsal=True, verify_skill=ctx["verify_skill"],
                )
            else:
                journey_exchange.exchange_status(
                    ctx["batch"], checkout=ctx["checkout"], out_dir=bad_out,
                    rehearsal=True, verify_skill=ctx["verify_skill"],
                )

        argv = [
            command, "--batch", str(batch_file), "--checkout", str(ctx["checkout"]),
            "--out", str(bad_out), "--rehearsal",
        ]
        if command == "export":
            argv.extend(["--verifier", "ver-1", "--permitted", "db"])
        elif command == "import":
            argv.extend(["--return", str(return_file), "--verify-skill", str(ctx["verify_skill"])])
        else:
            argv.extend(["--verify-skill", str(ctx["verify_skill"])])
        assert journey_exchange.main(argv) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == "refused: unsafe-output-dir"

    for path, before in before_snapshots.items():
        assert sorted(p.name for p in path.iterdir()) == before
    for path in (*nonexistent, *root_artifacts):
        assert not path.exists()


def test_result_is_redacted(tmp_path, monkeypatch, offline, capsys):
    ctx = _exported(tmp_path)
    assignment = ctx["sealed"]["assignments"][0]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=assignment["assignment_id"], rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    token = "ghp_0123456789abcdefABCDEF0123456789"
    private_path = "/home/alice/secret/credentials.txt"
    email = "someone@example.com"
    raw_hex = "deadbeef" * 5
    planted = (token, private_path, email, raw_hex)
    envelope = _full_submission_envelope(verified)
    for run in envelope["runs"]:
        for step in run["steps"]:
            step["observed"] = f"saw {token} at {private_path} for {email} commit {raw_hex}"

    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")
    return_file = tmp_path / "return.json"
    return_file.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")

    replays = []
    real_replay = journey_exchange.replay_submission

    def capture_replay(bound, **kwargs):
        out = real_replay(bound, **kwargs)
        replays.append(out)
        return out

    monkeypatch.setattr(journey_exchange, "replay_submission", capture_replay)
    assert journey_exchange.main([
        "import", "--batch", str(batch_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--return", str(return_file), "--rehearsal",
        "--verify-skill", str(ctx["verify_skill"]),
    ]) == 0
    import_stdout = capsys.readouterr().out

    assert journey_exchange.main([
        "status", "--batch", str(batch_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--rehearsal", "--verify-skill", str(ctx["verify_skill"]),
    ]) == 0
    status_captured = capsys.readouterr()
    assert status_captured.err == ""

    results_path = ctx["out_dir"] / "results.json"
    assert stat.S_IMODE(results_path.stat().st_mode) == 0o600
    results_text = results_path.read_text(encoding="utf-8")
    check_output(results_text)
    ledger_text = (ctx["out_dir"] / journey_exchange.EXCHANGE_LEDGER_KEY).read_text(encoding="utf-8")

    artifact_texts = [
        p.read_bytes().decode("utf-8", errors="replace")
        for p in (ctx["out_dir"] / "artifacts").rglob("*")
        if p.is_file()
    ]
    assert artifact_texts

    assert len(replays) == 1
    effect_obs = [effect.observed for attempt in replays[0].result.attempts for effect in attempt.effects]
    receipt_obs = [
        artifact.receipt.observation
        for attempt in replays[0].result.attempts
        for artifact in attempt.artifacts
    ]
    assert effect_obs and receipt_obs
    for obs in (*effect_obs, *receipt_obs):
        for marker in ("[redacted-token]", "[redacted-path]", "[redacted-email]", "[redacted-hex]"):
            assert marker in obs
        check_output(obs)

    for text in (results_text, ledger_text, import_stdout, status_captured.out, *artifact_texts, *effect_obs, *receipt_obs):
        for secret in planted:
            assert secret not in text

    control_raw = journey_verify.build_control_batch()
    control_batch = journey_verify.load_batch(json.dumps(control_raw, sort_keys=True))
    with pytest.raises(Refused, match="^synthetic-control$"):
        journey_exchange.exchange_status(
            control_batch, checkout=ctx["checkout"], out_dir=ctx["out_dir"], rehearsal=True,
        )
    control_file = tmp_path / "control.json"
    control_file.write_text(json.dumps(control_raw, sort_keys=True), encoding="utf-8")
    assert journey_exchange.main([
        "status", "--batch", str(control_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--rehearsal",
    ]) == 2
    assert capsys.readouterr().err.strip() == "refused: synthetic-control"


def test_unreturned_assignment_serializes_pending(tmp_path, offline, capsys):
    checkout, base, v1, v2, skill = _make_git_checkout(tmp_path)
    first = _verified_candidate(parent="7401", journey="cart.v1", base=base, head=v1, challenge_kind="stale")
    second = _verified_candidate(parent="7402", journey="cart.v2", base=base, head=v2, challenge_kind="write")
    held = _held_candidate()
    raw = _batch(first, second, held)
    batch = journey_verify.load_batch(json.dumps(raw, sort_keys=True))
    out_dir = tmp_path / "exchange-out"
    journey_exchange.export_assignments(
        batch, checkout=checkout, out_dir=out_dir, verifier="ver-1", rehearsal=True,
        permitted=("db",), verify_skill=skill, rng=random.Random(7),
    )
    sealed = json.loads((out_dir / "sealed" / "assignments.json").read_text(encoding="utf-8"))
    returned_asg, pending_asg = sealed["assignments"]

    verified = journey_exchange.verify_assignment(
        batch, checkout=checkout, out_dir=out_dir,
        assignment_id=returned_asg["assignment_id"], rehearsal=True, verify_skill=skill,
    )
    journey_exchange.import_submission(
        batch, checkout=checkout, out_dir=out_dir,
        envelope=_full_submission_envelope(verified), rehearsal=True, verify_skill=skill,
    )
    journey_exchange.append_exchange_ledger(
        out_dir / journey_exchange.EXCHANGE_LEDGER_KEY,
        {
            "version": journey_exchange.EXCHANGE_VERSION,
            "event": "started",
            "project": PROJECT,
            "event_id": pending_asg["event_id"],
            "assignment_id": pending_asg["assignment_id"],
            "attempt": 1,
            "protocol": pending_asg["protocol"],
            "base": pending_asg["base"],
            "head": pending_asg["head"],
        },
    )

    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")
    assert journey_exchange.main([
        "status", "--batch", str(batch_file), "--checkout", str(checkout),
        "--out", str(out_dir), "--rehearsal", "--verify-skill", str(skill),
    ]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    cli_record = json.loads(captured.out)
    results_path = out_dir / "results.json"
    assert stat.S_IMODE(results_path.stat().st_mode) == 0o600
    file_record = json.loads(results_path.read_text(encoding="utf-8"))
    assert file_record == cli_record

    assert file_record["version"] == journey_exchange.EXCHANGE_VERSION
    prov = file_record["provenance"]
    assert prov["category"] == "independent-project"
    assert prov["scope"] == "project"
    assert prov["mode"] == "offline-rehearsal"
    assert prov["rehearsal"] is True
    assert prov["verifier"] == "ver-1"
    assert prov["ledger"] == journey_exchange.EXCHANGE_LEDGER_KEY
    assert prov["sealed_record"] == journey_exchange.ASSIGNMENTS_KEY

    counts = file_record["counts"]
    assert counts["exported"] == 2
    assert counts["returned"] == 1
    assert counts["pending"] == 1
    assert counts["completed"] == 1
    assert counts["incomplete"] == 1
    assert counts["held"] == 1

    by_journey = {entry["journey"]: entry for entry in file_record["entries"]}
    for entry in by_journey.values():
        assert entry["category"] == "independent-project"
        assert entry["scope"] == "project"

    returned_row = by_journey["cart.v1"]
    assert returned_row["status"] == "returned"
    assert returned_row["verdict"] == "supported"
    assert returned_row["completed"] is True
    assert returned_row["prior_incomplete_attempts"] == []

    pending_row = by_journey["cart.v2"]
    assert pending_row["status"] == "pending"
    assert pending_row["verdict"] is None
    assert pending_row["completed"] is False
    assert pending_row["attribution"] is None
    assert pending_row["obligations"] == []
    assert pending_row["prior_incomplete_attempts"] == [1]

    held_row = by_journey["cart.pending"]
    assert held_row["status"] == "held"
    assert held_row["verdict"] is None
    assert held_row["completed"] is None
    assert held_row["attribution"] is None
    assert held_row["obligations"] == []


def test_operator_handoff_checkout_to_blind_session_and_back(tmp_path, offline, capsys):
    checkout, base, v1, v2 = _make_app_checkout(tmp_path)
    verify_skill = checkout / "skills" / "verify-shop" / "SKILL.md"
    verify_skill.parent.mkdir(parents=True)
    verify_skill.write_text("# Verify shop\n", encoding="utf-8")
    checkout_before = sorted(
        p.relative_to(checkout).as_posix() for p in checkout.rglob("*") if ".git" not in p.parts
    )

    candidates = {
        "cart.v1": _verified_candidate(parent="7401", journey="cart.v1", base=base, head=v1, challenge_kind="write", **_CART),
        "cart.v2": _verified_candidate(parent="7402", journey="cart.v2", base=base, head=v2, challenge_kind="write", **_CART),
        "receipt.mail": _verified_candidate(
            parent="7403", journey="receipt.mail", base=base, head=v1, challenge_kind="write",
            dependencies=("db", "mail"), **_ORDERS,
        ),
        "cart.unreturned": _verified_candidate(
            parent="7404", journey="cart.unreturned", base=base, head=v1, challenge_kind="write", **_CART
        ),
    }
    raw_batch = _batch(*candidates.values(), _held_candidate(parent="7499", journey="cart.held"))
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(raw_batch, sort_keys=True), encoding="utf-8")
    out_dir = tmp_path / "exchange-out"

    assert journey_exchange.main([
        "export", "--batch", str(batch_file), "--checkout", str(checkout), "--out", str(out_dir),
        "--verifier", "ver-1", "--permitted", "db", "--simulated", "mail",
        "--verify-skill", "skills/verify-shop/SKILL.md", "--rehearsal",
    ]) == 0
    export_out = capsys.readouterr()
    assert export_out.err == ""
    check_output(export_out.out)
    export_summary = json.loads(export_out.out)
    assert export_summary["counts"]["exported"] == 4
    assert export_summary["counts"]["held"] == 1
    assert export_summary["provenance"]["verify_skill_digest"] is not None

    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    sealed_path = out_dir / journey_exchange.ASSIGNMENTS_KEY
    assert stat.S_IMODE(sealed_path.stat().st_mode) == 0o600
    sealed = json.loads(sealed_path.read_text(encoding="utf-8"))
    for item in sealed["assignments"]:
        task_path = out_dir / "tasks" / f"{item['assignment_id']}.md"
        assert stat.S_IMODE(task_path.stat().st_mode) == 0o600
        task_text = task_path.read_text(encoding="utf-8")
        check_output(task_text)
        assert "ver-1" not in task_text
        assert str(checkout) not in task_text and str(out_dir) not in task_text
        for sha in (base, v1, v2):
            assert sha[:7] not in task_text and journey_verify._group_hex(sha) not in task_text

    assert journey_exchange.main([
        "status", "--batch", str(batch_file), "--checkout", str(checkout), "--out", str(out_dir),
        "--verify-skill", "skills/verify-shop/SKILL.md", "--rehearsal",
    ]) == 0
    pre_status = json.loads(capsys.readouterr().out)
    assert pre_status["counts"]["exported"] == 4
    assert pre_status["counts"]["returned"] == 0
    assert pre_status["counts"]["pending"] == 4

    scratch = tmp_path / "scratch"
    scripts = scratch / "fixture-code"
    scripts.mkdir(parents=True)
    for name, source in (("mail_stub.py", _MAIL_STUB_SOURCE), ("blind_session.py", _BLIND_SESSION_SOURCE)):
        (scripts / name).write_text(source, encoding="utf-8")
    probe = scripts / "probe.py"
    probe.write_text(
        "import socket\ntry:\n    socket.create_connection(('192.0.2.1', 80), timeout=1)\n"
        "except PermissionError as exc:\n    print(exc)\n",
        encoding="utf-8",
    )
    blocked = subprocess.run(
        [sys.executable, "-I", "-c", _LOOPBACK_ONLY, str(probe)], capture_output=True, text=True, timeout=30,
    )
    assert blocked.stdout.strip() == "outbound network is blocked"

    return_files: dict[str, tuple[str, Path]] = {}
    mail_log = scratch / "mail" / "deliveries.jsonl"
    with contextlib.ExitStack() as stack:
        mail_log.parent.mkdir()
        mail_port = _spawn(stack, scripts / "mail_stub.py", str(mail_log), "accept", workdir=mail_log.parent)
        mail_url = f"http://127.0.0.1:{mail_port}/send"

        for record in sealed["assignments"]:
            journey, assignment_id = record["journey"], record["assignment_id"]
            if journey == "cart.unreturned":
                continue
            cand = candidates[journey]
            collection = "orders" if journey == "receipt.mail" else "cart"
            urls = {}
            for label, target in record["targets"].items():
                revision = base if target["role"] == "base" else cand["head"]
                staged = scratch / "targets" / assignment_id / label
                archive = _stage_target(checkout, revision, staged)
                assert journey_verify._group_hex(hashlib.sha256(archive.read_bytes()).hexdigest()) == target["source_digest"]
                port = _spawn(
                    stack, staged / "src" / "app.py", str(archive), str(staged / "store.json"), mail_url, workdir=staged,
                )
                urls[label] = f"http://127.0.0.1:{port}/{collection}"

            session_dir = scratch / "sessions" / assignment_id
            inbox = session_dir / "inbox"
            inbox.mkdir(parents=True)
            task = inbox / "task.md"
            task.write_bytes((out_dir / "tasks" / f"{assignment_id}.md").read_bytes())
            envelope_path = session_dir / "envelope.json"
            argv = [
                sys.executable, "-I", "-c", _LOOPBACK_ONLY, str(scripts / "blind_session.py"),
                "--task", str(task), "--verifier", "ver-1",
                "--evidence", str(session_dir / "evidence"), "--out", str(envelope_path),
                *(arg for label, url in urls.items() for arg in ("--target", f"{label}={url}")),
            ]
            for arg in (str(session_dir), *argv[4:]):
                assert journey not in arg
                for private in (checkout, out_dir, journey_verify.ROOT):
                    assert not Path(arg).is_relative_to(private)
            session = subprocess.run(
                argv, cwd=session_dir, env={"PATH": os.environ.get("PATH", "")},
                capture_output=True, text=True, timeout=120,
            )
            assert session.returncode == 0, session.stderr
            envelope_text = envelope_path.read_text(encoding="utf-8")
            assert str(checkout) not in envelope_text and str(out_dir) not in envelope_text
            for sha in (base, v1, v2):
                assert sha[:7] not in envelope_text and journey_verify._group_hex(sha) not in envelope_text
            return_files[journey] = (assignment_id, envelope_path)

    for journey, (assignment_id, envelope_path) in return_files.items():
        assert journey_exchange.main([
            "import", "--batch", str(batch_file), "--checkout", str(checkout), "--out", str(out_dir),
            "--return", str(envelope_path), "--assignment", assignment_id,
            "--verify-skill", "skills/verify-shop/SKILL.md", "--rehearsal",
        ]) == 0
        imported_out = capsys.readouterr()
        assert imported_out.err == ""
        check_output(imported_out.out)
        assert json.loads(imported_out.out)["status"] == "imported"

    assert journey_exchange.main([
        "status", "--batch", str(batch_file), "--checkout", str(checkout), "--out", str(out_dir),
        "--verify-skill", "skills/verify-shop/SKILL.md", "--rehearsal",
    ]) == 0
    status_out = capsys.readouterr()
    assert status_out.err == ""
    check_output(status_out.out)

    results_path = out_dir / journey_exchange.EXCHANGE_RESULTS_KEY
    ledger_path = out_dir / journey_exchange.EXCHANGE_LEDGER_KEY
    assert stat.S_IMODE(results_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
    results_text = results_path.read_text(encoding="utf-8")
    ledger_text = ledger_path.read_text(encoding="utf-8")
    check_output(results_text)
    check_output(ledger_text)
    for text in (results_text, ledger_text, status_out.out):
        assert str(checkout) not in text and str(out_dir) not in text
        for sha in (base, v1, v2):
            assert sha not in text

    record = json.loads(results_text)
    assert record == json.loads(status_out.out)
    assert record["provenance"]["category"] == "independent-project"
    assert record["provenance"]["scope"] == "project"
    assert record["provenance"]["mode"] == "offline-rehearsal"
    assert record["provenance"]["rehearsal"] is True
    assert record["provenance"]["verifier"] == "ver-1"
    assert record["counts"] == {
        "total": 5, "eligible": 4, "held": 1, "duplicate": 0,
        "exported": 4, "returned": 3, "pending": 1, "completed": 2, "incomplete": 2,
    }

    by_journey = {entry["journey"]: entry for entry in record["entries"]}
    assert all(
        entry["category"] == "independent-project" and entry["scope"] == "project"
        for entry in by_journey.values()
    )

    def credits(row: dict) -> dict:
        return {o["obligation"]: (o["credited"], o["unverified"]) for o in row["obligations"]}

    assert (by_journey["cart.v1"]["status"], by_journey["cart.v1"]["verdict"], by_journey["cart.v1"]["completed"]) == (
        "returned", "supported", True,
    )
    assert by_journey["cart.v1"]["receipts_verified"] > 0
    assert credits(by_journey["cart.v1"]) == {ob: (True, None) for ob in ("end", "effect", "base", "dependency:db")}

    assert (
        by_journey["cart.v2"]["status"],
        by_journey["cart.v2"]["verdict"],
        by_journey["cart.v2"]["attribution"],
        by_journey["cart.v2"]["completed"],
    ) == ("returned", "contradicted", "introduced", True)
    assert credits(by_journey["cart.v2"]) == {ob: (False, None) for ob in ("end", "effect", "base", "dependency:db")}

    assert (
        by_journey["receipt.mail"]["status"],
        by_journey["receipt.mail"]["verdict"],
        by_journey["receipt.mail"]["completed"],
        by_journey["receipt.mail"]["simulated"],
        by_journey["receipt.mail"]["incomplete_reasons"],
    ) == ("returned", "inconclusive", False, ["mail"], ["simulated"])
    assert credits(by_journey["receipt.mail"]) == {
        **{ob: (False, "simulated") for ob in ("end", "effect", "base")},
        "dependency:db": (True, None),
        "dependency:mail": (False, "simulated"),
    }

    pending = by_journey["cart.unreturned"]
    assert pending["status"] == "pending"
    assert pending["verdict"] is None
    assert pending["completed"] is False
    assert pending["complete"] is False
    assert pending["attribution"] is None
    assert pending["attempt"] is None
    assert pending["receipts_verified"] == 0
    assert pending["obligations"] == []
    assert pending["prior_incomplete_attempts"] == []

    held = by_journey["cart.held"]
    assert held["status"] == "held"
    assert held["assignment_id"] is None
    assert held["verdict"] is None
    assert held["completed"] is None

    assert sorted(
        p.relative_to(checkout).as_posix() for p in checkout.rglob("*") if ".git" not in p.parts
    ) == checkout_before


def test_synthetic_control_is_a_distinct_category(tmp_path, offline, capsys):
    control_batch_file = tmp_path / "control-batch.json"
    control_out = tmp_path / "control-out"
    assert journey_verify.main(["control-batch", "--out", str(control_batch_file)]) == 0
    capsys.readouterr()
    assert journey_verify.main(["run", "--batch", str(control_batch_file), "--out", str(control_out), "--rehearsal"]) == 0
    control_results = json.loads(capsys.readouterr().out)

    ctx = _exported(tmp_path)
    project_batch_file = tmp_path / "project-batch.json"
    project_batch_file.write_text(json.dumps(ctx["raw"], sort_keys=True), encoding="utf-8")
    assignment = ctx["sealed"]["assignments"][0]
    verified = journey_exchange.verify_assignment(
        ctx["batch"], checkout=ctx["checkout"], out_dir=ctx["out_dir"],
        assignment_id=assignment["assignment_id"], rehearsal=True, verify_skill=ctx["verify_skill"],
    )
    envelope = _full_submission_envelope(verified)
    return_file = tmp_path / "return.json"
    return_file.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")
    assert journey_exchange.main([
        "import", "--batch", str(project_batch_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--return", str(return_file), "--rehearsal",
        "--verify-skill", str(ctx["verify_skill"]),
    ]) == 0
    capsys.readouterr()
    assert journey_exchange.main([
        "status", "--batch", str(project_batch_file), "--checkout", str(ctx["checkout"]),
        "--out", str(ctx["out_dir"]), "--rehearsal", "--verify-skill", str(ctx["verify_skill"]),
    ]) == 0
    exchange_results = json.loads(capsys.readouterr().out)

    assert control_results["provenance"]["project_id"] == journey_verify.CONTROL_PROJECT
    assert control_results["provenance"]["source_kind"] == "synthetic-fixture"
    assert control_results["provenance"]["scope"] == "control"
    assert control_results["provenance"]["mode"] == "offline-rehearsal"
    assert control_results["provenance"]["rehearsal"] is True
    assert "category" not in control_results["provenance"]
    assert all(
        entry["project"] == journey_verify.CONTROL_PROJECT and "category" not in entry and "scope" not in entry
        for entry in control_results["entries"]
    )

    assert exchange_results["provenance"]["project_id"] == PROJECT
    assert exchange_results["provenance"]["project_id"] != journey_verify.CONTROL_PROJECT
    assert exchange_results["provenance"]["scope"] == "project"
    assert exchange_results["provenance"]["category"] == "independent-project"
    assert exchange_results["provenance"]["mode"] == "offline-rehearsal"
    assert exchange_results["provenance"]["rehearsal"] is True
    assert all(
        entry["scope"] == "project" and entry["category"] == "independent-project"
        for entry in exchange_results["entries"]
    )
    assert control_results["provenance"]["scope"] != exchange_results["provenance"]["scope"]

    ledger = journey_exchange.load_exchange_ledger(
        ctx["out_dir"] / journey_exchange.EXCHANGE_LEDGER_KEY, project=PROJECT
    )
    finished_rows = list(ledger.finished.values())
    assert finished_rows
    assert all(row["category"] == "independent-project" and row["scope"] == "project" for row in finished_rows)
    with pytest.raises(Refused, match="^project-mismatch$"):
        journey_exchange.load_exchange_ledger(
            ctx["out_dir"] / journey_exchange.EXCHANGE_LEDGER_KEY, project=journey_verify.CONTROL_PROJECT
        )
    for bad_row in (
        _exchange_finished(project=journey_verify.CONTROL_PROJECT),
        _exchange_finished(category="control"),
        _exchange_finished(scope="control"),
    ):
        with pytest.raises(Refused, match="^invalid-ledger$"):
            journey_exchange.append_exchange_ledger(tmp_path / "bad-ledger" / journey_exchange.EXCHANGE_LEDGER_KEY, bad_row)

    for argv in (
        [
            "export", "--batch", str(control_batch_file), "--checkout", str(ctx["checkout"]),
            "--out", str(tmp_path / "control-export-refused"), "--verifier", "ver-1", "--rehearsal",
        ],
        [
            "import", "--batch", str(control_batch_file), "--checkout", str(ctx["checkout"]),
            "--out", str(ctx["out_dir"]), "--return", str(return_file), "--rehearsal",
        ],
        [
            "status", "--batch", str(control_batch_file), "--checkout", str(ctx["checkout"]),
            "--out", str(ctx["out_dir"]), "--rehearsal",
        ],
    ):
        assert journey_exchange.main(argv) == 2
        assert capsys.readouterr().err.strip() == "refused: synthetic-control"
    assert not (tmp_path / "control-export-refused").exists()

    assert journey_verify.main([
        "run", "--batch", str(project_batch_file), "--out", str(tmp_path / "verify-foreign"),
        "--rehearsal", "--adapter", f"{PROJECT}=browser-control",
    ]) == 2
    assert capsys.readouterr().err.strip() == "refused: foreign-adapter"

    assert journey_verify.main([
        "run", "--batch", str(project_batch_file), "--out", str(tmp_path / "verify-no-adapter"), "--rehearsal",
    ]) == 0
    unadapted = json.loads(capsys.readouterr().out)
    assert unadapted["provenance"]["adapter"] is None
    assert all(
        entry["execution"] == "missing-adapter" and entry["verdict"] == "unavailable(adapter)"
        for entry in unadapted["entries"]
        if entry["status"] == "eligible"
    )
