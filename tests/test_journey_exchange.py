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
            intent.requirements[0].id, "a shopper", "opens the cart", "selects an item", "sees its details",
            dependencies,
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
