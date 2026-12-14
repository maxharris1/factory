from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from lib import cli
from lib.commands import initiative as initiative_cmd
from lib.initiative_acceptance import acceptance_key, intent_revision
from lib.initiative_publish import (
    AmbiguousCreateError,
    PublishError,
    PublishManifest,
    StoredTicket,
    TrackerPermissionError,
)
from lib.orch_yml import DEFAULT_INTAKE_LABEL

ROOT = Path(__file__).resolve().parents[1]
HEAD_SHA = "a" * 40


def _run_orch(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("ORCH_DB", None)
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), *args],
        cwd=cwd or ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def _factory_config(
    tickets: str = "github",
    *,
    hold_paths: list[str] | None = None,
    max_holders_per_path: int = 1,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "base_branch": "main",
        "tickets": tickets,
        "builder": {"harness": "claude"},
        "reviewer": {"harness": "codex"},
        "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
        "ship": "handoff",
        "skills": [],
        "feeder": {"max_holders_per_path": max_holders_per_path},
    }
    if hold_paths:
        cfg["hold"] = {"paths": hold_paths}
    return cfg


def _ticket_body(*gate_lines: str, risk: str = "low", req_tag: str = "") -> str:
    header = [f"Risk: {risk}", "Plan first: no", *gate_lines]
    ac = "- Outcome is verified." + (f" ({req_tag})" if req_tag else "")
    return (
        "\n".join(header)
        + "\n\n## Goal\nDeliver the initiative slice.\n\n## Acceptance criteria\n"
        + ac
        + "\n\n## Out of scope\n- Rollout.\n"
    )


def _receipt_dict(
    issue_key: str,
    *,
    object_key: str = "evidence/check.json",
    intent_revision: str = "0" * 16,
    tested_head: str = HEAD_SHA,
    kind: str = "test-result",
    environment: str = "local",
    expires_at: int | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "issue_key": issue_key,
        "intent_revision": intent_revision,
        "requirement_id": "req-" + "1" * 12,
        "tested_head": tested_head,
        "claim": "Verified approved slice behavior.",
        "observation": "Expected assertion passed.",
        "environment": environment,
        "kind": kind,
        "object_key": object_key,
        "sha256": "b" * 64,
        "expires_at": expires_at,
    }


def _fixture_bundle(
    *,
    tracker: str = "github",
    evidence: list[dict[str, Any]] | None = None,
    merged: list[str] | None = None,
    done: list[str] | None = None,
    in_flight: list[str] | None = None,
    blocked: list[str] | None = None,
    removals: list[dict[str, Any]] | None = None,
    hold_paths: list[str] | None = None,
) -> dict[str, Any]:
    repo = "org/app"
    bundle: dict[str, Any] = {
        "initiative": {
            "id": "live-qa",
            "version": 1,
            "slices": [
                {"id": "base", "ticket": "issue-100"},
                {"id": "replay", "ticket": "issue-101"},
                {"id": "upload", "ticket": "issue-102"},
                {"id": "integrate", "ticket": "issue-103"},
            ],
            "proof_methods": [
                {"id": "scrub", "method": "Select qa-2 and verify scrubber position."},
                {"id": "header", "method": "Compare header to QaLane and count four segments."},
                {"id": "journey", "method": "Upload a file and replay it from the scrubber."},
            ],
            "design_assets": [
                {
                    "id": "lane-board",
                    "path": "docs/design/live-qa/QaLane.dc.html",
                    "version": "b806c13d6c3b",
                }
            ],
            "outcomes": [
                {
                    "id": "seek",
                    "text": "Selecting a scenario moves the scrubber.",
                    "source": "PRD / Playback#seek",
                    "owner_id": "replay",
                    "proof_ids": ["scrub"],
                },
                {
                    "id": "progress",
                    "text": "Show a progress bar with one segment per scenario.",
                    "source": "Design & UX Specification / Header",
                    "owner_id": "replay",
                    "proof_ids": ["header"],
                    "asset_ids": ["lane-board"],
                },
                {
                    "id": "upload-replay",
                    "text": "An uploaded file replays from the scrubber.",
                    "source": "PRD / Journeys#upload-replay",
                    "owner_id": "upload",
                    "proof_ids": ["journey"],
                },
            ],
            "removals": removals or [],
        },
        "configs": {repo: _factory_config(tracker, hold_paths=hold_paths)},
        "drafts": [
            {
                "id": "base",
                "repo": repo,
                "touches": ["lib/base.py"],
                "title": "Add shared playback base",
                "body": _ticket_body("Depends on: none", "Touches: lib/base.py"),
            },
            {
                "id": "replay",
                "repo": repo,
                "depends_on": ["base"],
                "touches": ["lib/shared.py"],
                "risk": "high" if hold_paths else "low",
                "title": "Implement scrubber replay",
                "body": _ticket_body(
                    "Depends on: base",
                    "Touches: lib/shared.py",
                    risk="high" if hold_paths else "low",
                ),
            },
            {
                "id": "upload",
                "repo": repo,
                "depends_on": ["base"],
                "touches": ["lib/shared.py"],
                "conflicts_with": ["replay"],
                "title": "Implement upload flow",
                "body": _ticket_body(
                    "Depends on: base",
                    "Conflicts with: replay",
                    "Touches: lib/shared.py",
                ),
            },
            {
                "id": "integrate",
                "repo": repo,
                "depends_on": ["replay", "upload"],
                "touches": ["lib/integrate.py"],
                "title": "Wire integrated playback",
                "body": _ticket_body("Depends on: replay, upload", "Touches: lib/integrate.py"),
            },
        ],
        "done": done or [],
        "in_flight": in_flight or [],
        "blocked": blocked or [],
        "merged": merged or [],
        "evidence": evidence
        if evidence is not None
        else [
            {
                "outcome_id": "seek",
                "slice_id": "replay",
                "proof": {"id": "scrub", "method": "Select qa-2 and verify scrubber position."},
                "assets": [],
                "verification": {
                    "status": "verified",
                    "receipt": _receipt_dict("issue-101", object_key="evidence/scrub.json"),
                },
                "passed": True,
            },
            {
                "outcome_id": "progress",
                "slice_id": "replay",
                "proof": {"id": "header", "method": "Compare header to QaLane and count four segments."},
                "assets": [
                    {
                        "id": "lane-board",
                        "path": "docs/design/live-qa/QaLane.dc.html",
                        "version": "old-rev-0001",
                    }
                ],
                "verification": {
                    "status": "verified",
                    "receipt": _receipt_dict(
                        "issue-101",
                        object_key="evidence/header.png",
                        kind="screenshot",
                    ),
                },
                "passed": True,
            },
        ],
    }
    if tracker == "linear":
        bundle["intake_states"] = {repo: "Ready"}
    return bundle


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def test_help_lists_initiative_command_and_subcommands() -> None:
    assert "  initiative " in cli.USAGE
    top = _run_orch(["--help"])
    assert top.returncode == 0
    assert "initiative" in top.stdout

    sub = _run_orch(["initiative", "--help"])
    assert sub.returncode == 0
    for name in ("plan", "publish", "status"):
        assert name in sub.stdout


def test_ac1_dry_run_prints_dependencies_conflicts_layers_unmet_claims_and_proof_sources_with_no_writes(
    tmp_path: Path,
) -> None:
    spec_path = _write_json(tmp_path / "initiative.json", _fixture_bundle(hold_paths=["lib/shared.py"]))
    store_path = tmp_path / "tracker.json"
    manifest_path = tmp_path / "manifest.json"

    plan_run = _run_orch(["initiative", "plan", "--spec", str(spec_path)])
    assert plan_run.returncode == 0, plan_run.stderr
    out = plan_run.stdout
    assert "Direct dependencies:" in out
    assert "replay -> base" in out
    assert "integrate -> replay, upload" in out
    assert "Temporary conflicts:" in out
    assert "replay <-> upload" in out
    assert "Ready layers:" in out
    assert "Layer 0: base" in out
    assert "Layer 1: replay, upload" in out
    assert "Layer 2: integrate" in out
    assert "Unmet claims:" in out
    assert "progress [stale]" in out
    assert "upload-replay [missing]" in out
    assert "Proof sources:" in out
    assert "Design & UX Specification / Header" in out
    assert "docs/design/live-qa/QaLane.dc.html@b806c13d6c3b" in out
    assert "evidence/scrub.json" in out
    assert "evidence/header.png" in out
    assert "Protected review:" in out

    plan_json = _run_orch(["initiative", "plan", "--spec", str(spec_path), "--json"])
    assert plan_json.returncode == 0, plan_json.stderr
    data = json.loads(plan_json.stdout)
    assert data["mode"] == "dry-run"
    assert data["tracker_writes"] == 0
    assert data["direct_dependencies"]["integrate"] == ["replay", "upload"]
    assert any(item["tickets"] == ["replay", "upload"] for item in data["temporary_conflicts"])
    assert data["ready_layers"] == [["base"], ["replay", "upload"], ["integrate"]]
    assert {item["outcome_id"]: item["status"] for item in data["unmet_claims"]} == {
        "progress": "stale",
        "upload-replay": "missing",
    }
    assert any(
        item["outcome_id"] == "seek" and item["receipts"][0]["object_key"] == "evidence/scrub.json"
        for item in data["proof_sources"]
    )

    dry_pub = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
            "--dry-run",
        ]
    )
    assert dry_pub.returncode == 0, dry_pub.stderr
    assert "Direct dependencies:" in dry_pub.stdout
    assert "Temporary conflicts:" in dry_pub.stdout
    assert "Ready layers:" in dry_pub.stdout
    assert "Unmet claims:" in dry_pub.stdout
    assert "Proof sources:" in dry_pub.stdout
    assert "no tracker writes" in dry_pub.stdout.lower()
    assert not store_path.exists()
    assert not manifest_path.exists()


def test_ac2_publish_requires_explicit_authorization_and_leaves_graph_inspectable(tmp_path: Path) -> None:
    spec_path = _write_json(tmp_path / "initiative.json", _fixture_bundle())
    store_path = tmp_path / "tracker.json"
    manifest_path = tmp_path / "manifest.json"

    refused = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert refused.returncode == 1
    assert "--authorize" in refused.stderr
    assert "Direct dependencies:" in refused.stdout
    assert "Ready layers:" in refused.stdout
    assert not store_path.exists()
    assert not manifest_path.exists()


def test_ac2_explicit_publish_stages_github_and_linear_without_duplicates(tmp_path: Path) -> None:
    gh_spec = _write_json(tmp_path / "gh.json", _fixture_bundle(tracker="github"))
    gh_store = tmp_path / "gh-store.json"
    gh_manifest = tmp_path / "gh-manifest.json"

    res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(gh_spec),
            "--store",
            str(gh_store),
            "--manifest",
            str(gh_manifest),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
            "--json",
        ]
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["manifest"]["halted"] is False
    assert payload["manifest"]["activated"] == ["base"]
    assert set(payload["manifest"]["entries"]) == {"base", "replay", "upload", "integrate"}

    loaded = PublishManifest.from_dict(json.loads(gh_manifest.read_text(encoding="utf-8")))
    assert loaded.activated == ("base",)
    assert all(entry.readback_verified for entry in loaded.entries.values())

    store_data = json.loads(gh_store.read_text(encoding="utf-8"))
    assert len(store_data["tickets"]) == 4
    by_id = {t["external_id"]: t for t in store_data["tickets"]}
    base_ext = loaded.entries["base"].external_id
    assert by_id[base_ext]["active"] is True
    assert DEFAULT_INTAKE_LABEL in by_id[base_ext]["labels"]
    for tid in ("replay", "upload", "integrate"):
        ext = loaded.entries[tid].external_id
        assert by_id[ext]["active"] is False

    resumed = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(gh_spec),
            "--store",
            str(gh_store),
            "--resume",
            str(gh_manifest),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert resumed.returncode == 0, resumed.stderr
    assert len(json.loads(gh_store.read_text(encoding="utf-8"))["tickets"]) == 4

    lin_spec = _write_json(tmp_path / "lin.json", _fixture_bundle(tracker="linear"))
    lin_store = tmp_path / "lin-store.json"
    lin_manifest = tmp_path / "lin-manifest.json"
    lin_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(lin_spec),
            "--store",
            str(lin_store),
            "--manifest",
            str(lin_manifest),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "linear",
        ]
    )
    assert lin_res.returncode == 0, lin_res.stderr
    lin_loaded = PublishManifest.from_dict(json.loads(lin_manifest.read_text(encoding="utf-8")))
    assert lin_loaded.activated == ("base",)
    lin_tickets = {t["external_id"]: t for t in json.loads(lin_store.read_text(encoding="utf-8"))["tickets"]}
    assert lin_tickets[lin_loaded.entries["base"].external_id]["state"] == "Ready"
    assert lin_tickets[lin_loaded.entries["replay"].external_id]["linear_blocked_by"] == [
        [lin_loaded.entries["base"].external_id, "unstarted"]
    ]


def test_ac2_halted_publish_retains_manifest_and_resumes_safely_without_duplicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec_path = _write_json(tmp_path / "initiative.json", _fixture_bundle())
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "manifest.json"

    backing = initiative_cmd.GitHubFileTrackerStore(store_path)

    class FlakyClient:
        def __init__(self) -> None:
            self.creates = 0

        def check_permissions(self, repo: str) -> None:
            backing.check_permissions(repo)

        def find_by_program_key(self, repo: str, program_key: str):
            return backing.find_by_program_key(repo, program_key)

        def create_ticket(self, repo: str, *, title: str, body: str, labels=(), program_key: str) -> StoredTicket:
            self.creates += 1
            if self.creates == 2:
                backing.create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)
                raise AmbiguousCreateError("simulated timeout after create")
            if self.creates == 3:
                raise TrackerPermissionError("missing write permission on third ticket")
            return backing.create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)

        def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket:
            return backing.update_ticket(repo, external_id, body=body)

        def read_ticket(self, repo: str, external_id: str) -> StoredTicket:
            return backing.read_ticket(repo, external_id)

        def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket:
            return backing.activate_ticket(repo, external_id, label=label)

    rc = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--manifest",
            str(manifest_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ],
        client=FlakyClient(),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "missing write permission" in captured.err
    assert "--resume" in captured.err
    assert "Direct dependencies:" in captured.out
    assert manifest_path.is_file()

    halted = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert halted.halted is True
    assert halted.activated == ()
    assert len(halted.entries) == 2

    resumed = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert resumed.returncode == 0, resumed.stderr
    completed = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert completed.halted is False
    assert completed.activated == ("base",)
    for tid, entry in halted.entries.items():
        if entry.external_id is not None:
            assert completed.entries[tid].external_id == entry.external_id
    tickets = json.loads(store_path.read_text(encoding="utf-8"))["tickets"]
    assert len(tickets) == 4


def test_ac2_failed_checks_produce_actionable_output_and_leave_graph_inspectable(tmp_path: Path) -> None:
    broken = _fixture_bundle()
    broken["drafts"][0]["depends_on"] = ["integrate"]
    broken_path = _write_json(tmp_path / "cycle.json", broken)
    store_path = tmp_path / "store.json"

    plan_res = _run_orch(["initiative", "plan", "--spec", str(broken_path)])
    assert plan_res.returncode == 1
    assert "Validation errors:" in plan_res.stdout
    assert "cycle:" in plan_res.stdout
    assert "Direct dependencies:" in plan_res.stdout
    assert "Temporary conflicts:" in plan_res.stdout
    assert "Unmet claims:" in plan_res.stdout
    assert "cycle" in plan_res.stderr.lower()

    pub_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(broken_path),
            "--store",
            str(store_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert pub_res.returncode == 1
    assert "cycle" in pub_res.stderr.lower()
    assert "Direct dependencies:" in pub_res.stdout
    assert not store_path.exists()

    valid_path = _write_json(tmp_path / "valid.json", _fixture_bundle())
    denied_store = _write_json(
        tmp_path / "denied-store.json",
        {"version": 1, "tracker": "github", "next_id": 1, "denied_repos": ["org/app"], "tickets": []},
    )
    manifest_path = tmp_path / "denied-manifest.json"
    perm_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(valid_path),
            "--store",
            str(denied_store),
            "--manifest",
            str(manifest_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert perm_res.returncode == 1
    assert "permission" in perm_res.stderr.lower()
    assert "--resume" in perm_res.stderr
    assert "Direct dependencies:" in perm_res.stdout
    assert manifest_path.is_file()
    assert PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8"))).halted is True


def test_status_verifies_outcomes_even_after_all_child_slices_merge(tmp_path: Path) -> None:
    bundle = _fixture_bundle(merged=["base", "replay", "upload", "integrate"])
    spec_path = _write_json(tmp_path / "merged.json", bundle)

    status_run = _run_orch(["initiative", "status", "--spec", str(spec_path), "--strict"])
    assert status_run.returncode == 1
    assert "Unmerged slices: (none)" in status_run.stdout
    assert "Status: incomplete" in status_run.stdout
    assert "progress [stale]" in status_run.stdout
    assert "upload-replay [missing]" in status_run.stdout
    assert "Proof sources:" in status_run.stdout

    complete_evidence = [
        {
            "outcome_id": "seek",
            "slice_id": "replay",
            "proof": {"id": "scrub", "method": "Select qa-2 and verify scrubber position."},
            "assets": [],
            "verification": {
                "status": "verified",
                "receipt": _receipt_dict("issue-101", object_key="evidence/scrub.json"),
            },
            "passed": True,
        },
        {
            "outcome_id": "progress",
            "slice_id": "replay",
            "proof": {"id": "header", "method": "Compare header to QaLane and count four segments."},
            "assets": [
                {
                    "id": "lane-board",
                    "path": "docs/design/live-qa/QaLane.dc.html",
                    "version": "b806c13d6c3b",
                }
            ],
            "verification": {
                "status": "verified",
                "receipt": _receipt_dict("issue-101", object_key="evidence/header-v2.png", kind="screenshot"),
            },
            "passed": True,
        },
        {
            "outcome_id": "upload-replay",
            "slice_id": "upload",
            "proof": {"id": "journey", "method": "Upload a file and replay it from the scrubber."},
            "assets": [],
            "verification": {
                "status": "verified",
                "receipt": _receipt_dict("issue-102", object_key="evidence/upload-replay.json"),
            },
            "passed": True,
        },
    ]
    ev_path = _write_json(tmp_path / "complete-evidence.json", {"evidence": complete_evidence})
    ok_run = _run_orch(
        ["initiative", "status", "--spec", str(spec_path), "--evidence", str(ev_path), "--strict", "--json"]
    )
    assert ok_run.returncode == 0, ok_run.stderr
    data = json.loads(ok_run.stdout)
    assert data["complete"] is True
    assert data["unmerged_slices"] == []
    assert data["unmet_claims"] == []
    assert len(data["proof_sources"]) == 3


def test_status_supports_integrated_acceptance_and_path_safety(tmp_path: Path) -> None:
    bundle = _fixture_bundle(merged=["base", "replay", "upload", "integrate"])
    spec_path = _write_json(tmp_path / "spec.json", bundle)

    overwrite = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--manifest",
            str(spec_path),
            "--store",
            str(tmp_path / "store.json"),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert overwrite.returncode == 1
    assert "same file" in overwrite.stderr.lower()

    bad_manifest = _write_json(tmp_path / "bad-manifest.json", {"version": 99})
    store_path = tmp_path / "store.json"
    bad_resume = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--store",
            str(store_path),
            "--resume",
            str(bad_manifest),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert bad_resume.returncode == 1
    assert not store_path.exists()
    assert "Direct dependencies:" in bad_resume.stdout


def test_readback_mismatch_halts_before_activation_and_resumes_after_repair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec_path = _write_json(tmp_path / "initiative.json", _fixture_bundle())
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "manifest.json"
    backing = initiative_cmd.GitHubFileTrackerStore(store_path)

    class CorruptReadbackClient:
        def check_permissions(self, repo: str) -> None:
            backing.check_permissions(repo)

        def find_by_program_key(self, repo: str, program_key: str):
            return backing.find_by_program_key(repo, program_key)

        def create_ticket(self, repo: str, *, title: str, body: str, labels=(), program_key: str) -> StoredTicket:
            return backing.create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)

        def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket:
            return backing.update_ticket(repo, external_id, body=body)

        def read_ticket(self, repo: str, external_id: str) -> StoredTicket:
            stored = backing.read_ticket(repo, external_id)
            if external_id == "1":
                return StoredTicket(
                    repo=stored.repo,
                    external_id=stored.external_id,
                    title=stored.title,
                    body="corrupted body without program key",
                    labels=stored.labels,
                    state=stored.state,
                    active=stored.active,
                )
            return stored

        def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket:
            return backing.activate_ticket(repo, external_id, label=label)

    rc = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--manifest",
            str(manifest_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ],
        client=CorruptReadbackClient(),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "program key" in captured.err.lower()
    assert "--resume" in captured.err
    assert "Direct dependencies:" in captured.out

    halted = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert halted.halted is True
    assert halted.activated == ()
    assert len(halted.entries) == 4

    resumed = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
            "--authorize",
            "--actor",
            "max",
            "--tracker",
            "github",
        ]
    )
    assert resumed.returncode == 0, resumed.stderr
    finished = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert finished.halted is False
    assert finished.activated == ("base",)
    assert len(json.loads(store_path.read_text(encoding="utf-8"))["tickets"]) == 4


def test_plan_cli_overlays_factory_done_deferred_split_coverage_and_usage(tmp_path: Path) -> None:
    bundle = _fixture_bundle(
        removals=[{"outcome_id": "upload-replay", "reason": "Deferred to v2", "source": "planning#7"}]
    )
    bundle["initiative"]["outcomes"] = [
        o for o in bundle["initiative"]["outcomes"] if o["id"] != "upload-replay"
    ]
    bundle.pop("configs")
    bundle["drafts"][1]["body"] = _ticket_body(
        "Depends on: base",
        "Touches: lib/shared.py",
        req_tag="req: seek, proof: scrub",
    )
    spec_path = _write_json(tmp_path / "bundle.json", bundle)
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(
        "---\n" + yaml.safe_dump(_factory_config("github"), sort_keys=False) + "---\n",
        encoding="utf-8",
    )

    plan = _run_orch(
        [
            "initiative",
            "plan",
            "--spec",
            str(spec_path),
            "--factory",
            f"org/app={factory_path}",
            "--done",
            "base",
            "--search-budget",
            "0",
            "--json",
        ]
    )
    assert plan.returncode == 0, plan.stderr
    data = json.loads(plan.stdout)
    assert data["eligible"] == ["replay", "upload"]
    assert data["widest_ready_set"] == ["replay"]
    assert data["optimality"] == "feasible"
    assert data["evidence"]["deferred_outcomes"] == [
        {"outcome_id": "upload-replay", "reason": "Deferred to v2", "source": "planning#7"}
    ]
    assert data["split_coverage"]["ok"] is False
    assert data["split_coverage"]["missing"] == ["progress"]

    bundle_obj = initiative_cmd.load_bundle(spec_path)
    assert bundle_obj.initiative is not None
    acc_key = acceptance_key(bundle_obj.initiative)
    rev = intent_revision(bundle_obj.initiative)
    acc_path = _write_json(
        tmp_path / "acceptance.json",
        {
            "head": HEAD_SHA,
            "checks": [
                {
                    "outcome_id": "seek",
                    "proof": {"id": "scrub", "method": "Select qa-2 and verify scrubber position."},
                    "assets": [],
                    "head": HEAD_SHA,
                    "verification": {
                        "status": "verified",
                        "receipt": _receipt_dict(
                            acc_key,
                            intent_revision=rev,
                            object_key="evidence/integrated-seek.json",
                        ),
                    },
                    "passed": False,
                }
            ],
        },
    )
    acc_run = _run_orch(
        [
            "initiative",
            "status",
            "--spec",
            str(spec_path),
            "--acceptance",
            str(acc_path),
            "--strict",
        ]
    )
    assert acc_run.returncode == 1
    assert "Integrated acceptance" in acc_run.stdout
    assert "integrated=failed slice=satisfied" in acc_run.stdout
    assert "remediation (owner: replay, source: PRD / Playback#seek)" in acc_run.stdout

    bad_cli = _run_orch(["initiative", "plan"])
    assert bad_cli.returncode == 2
    bad_sub = _run_orch(["initiative", "unknown-cmd"])
    assert bad_sub.returncode == 2


def _conflict_spec_and_factory(
    tmp_path: Path,
    *,
    initiative_id: str = "demo",
    body_a: str = "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement A",
    ticket_a_id: str = "A",
) -> tuple[Path, Path]:
    spec_path = _write_json(
        tmp_path / "spec.json",
        {
            "initiative_id": initiative_id,
            "repo": "o/r",
            "drafts": [
                {"id": ticket_a_id, "title": "Build A", "body": body_a},
                {
                    "id": "B",
                    "title": "Build B",
                    "conflicts_with": [ticket_a_id],
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                },
            ],
        },
    )
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(
        "---\n" + yaml.safe_dump(_factory_config("github"), sort_keys=False) + "---\n",
        encoding="utf-8",
    )
    return spec_path, factory_path


def test_f1_resume_rejects_incompatible_replan_with_prior_activation(tmp_path: Path) -> None:
    spec_path, factory_path = _conflict_spec_and_factory(tmp_path)
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "m.json"

    first = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--blocked",
            "A",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert first.returncode == 0, first.stderr
    assert "Activated: B" in first.stdout

    manifest_before = manifest_path.read_text(encoding="utf-8")
    second = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
        ]
    )
    assert second.returncode == 1
    assert "B" in second.stderr
    assert "Direct dependencies:" in second.stdout
    assert manifest_path.read_text(encoding="utf-8") == manifest_before

    store_tickets = {t["title"]: t for t in json.loads(store_path.read_text(encoding="utf-8"))["tickets"]}
    assert store_tickets["Build B"]["active"] is True
    assert store_tickets["Build A"]["active"] is False


def test_f2_invalid_manifest_destination_rejected_before_staging_and_post_save_failure_is_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec_path, factory_path = _conflict_spec_and_factory(tmp_path)
    store_path = tmp_path / "store.json"
    manifest_dir = tmp_path / "manifest-dir"
    manifest_dir.mkdir()

    dir_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_dir),
        ]
    )
    assert dir_res.returncode == 1
    assert "directory" in dir_res.stderr.lower()
    assert "Direct dependencies:" in dir_res.stdout
    assert not store_path.exists()
    assert not list(tmp_path.glob(".*.tmp"))

    # Non-directory parent must also fail before staging.
    file_parent = tmp_path / "not-a-dir"
    file_parent.write_text("file\n", encoding="utf-8")
    bad_parent_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(file_parent / "m.json"),
        ]
    )
    assert bad_parent_res.returncode == 1
    assert not store_path.exists()

    # Retrying with a valid file now succeeds cleanly.
    valid_manifest = tmp_path / "m.json"
    ok_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(valid_manifest),
        ]
    )
    assert ok_res.returncode == 0, ok_res.stderr

    # If saving the manifest still fails after activation, surface a recoverable manifest.
    store2 = tmp_path / "store2.json"
    manifest2 = tmp_path / "m2.json"
    orig_write_atomic = initiative_cmd._write_atomic

    def flaky_write_atomic(path: Path, payload: object) -> None:
        if path == manifest2:
            raise OSError("simulated disk full saving manifest")
        orig_write_atomic(path, payload)

    monkeypatch.setattr(initiative_cmd, "_write_atomic", flaky_write_atomic)
    rc = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store2),
            "--manifest",
            str(manifest2),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "simulated disk full" in captured.err
    assert "Activated: A" in captured.out
    assert "Mode: dry-run" not in captured.out
    match = re.search(r"`([^`]+)`", captured.err)
    assert match is not None, captured.err
    retry_tokens = shlex.split(match.group(1))
    assert retry_tokens[:3] == ["orch", "initiative", "publish"]
    recovery_path = Path(retry_tokens[retry_tokens.index("--resume") + 1])
    assert recovery_path.is_file()
    try:
        resumed = _run_orch(retry_tokens[1:])
        assert resumed.returncode == 0, resumed.stderr
        assert len(json.loads(store2.read_text(encoding="utf-8"))["tickets"]) == 2
    finally:
        recovery_path.unlink(missing_ok=True)


def test_f3_readback_halt_reports_actual_halted_state_and_staged_ids_alongside_graph(tmp_path: Path) -> None:
    spec_path, factory_path = _conflict_spec_and_factory(tmp_path, body_a="Missing intake fields")
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "m.json"

    res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert res.returncode == 1
    assert "Mode: dry-run" not in res.stdout
    assert "no tracker writes" not in res.stdout.lower()
    assert "Status: halted" in res.stdout
    assert "A -> o/r#1" in res.stdout
    assert "B -> o/r#2" in res.stdout
    assert f"Manifest: {manifest_path}" in res.stdout
    assert "Direct dependencies:" in res.stdout
    assert "Temporary conflicts:" in res.stdout

    res_json = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
            "--json",
        ]
    )
    assert res_json.returncode == 1
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is False
    assert payload["status"] == "halted"
    assert payload["plan"]["mode"] == "publish"
    assert payload["plan"]["tracker_writes"] == 2
    assert payload["manifest"]["halted"] is True


def test_f4_printed_retry_command_preserves_store_config_and_planning_flags(tmp_path: Path) -> None:
    spec_path, factory_path = _conflict_spec_and_factory(tmp_path)
    store_path = _write_json(
        tmp_path / "store.json",
        {"version": 1, "tracker": "github", "denied_repos": ["o/r"]},
    )
    manifest_path = tmp_path / "m.json"

    halted = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--blocked",
            "A",
            "--search-budget",
            "5",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert halted.returncode == 1
    match = re.search(r"`([^`]+)`", halted.stderr)
    assert match is not None, halted.stderr
    retry_tokens = shlex.split(match.group(1))
    assert retry_tokens[:3] == ["orch", "initiative", "publish"]
    assert "--store" in retry_tokens
    assert "--factory" in retry_tokens
    assert "--blocked" in retry_tokens
    assert "--search-budget" in retry_tokens
    assert "--resume" in retry_tokens

    # Clear denied_repos and execute the printed retry command verbatim.
    _write_json(store_path, {"version": 1, "tracker": "github", "denied_repos": []})
    resumed = _run_orch(retry_tokens[1:])
    assert resumed.returncode == 0, resumed.stderr
    assert "Activated: B" in resumed.stdout
    store_tickets = {t["title"]: t for t in json.loads(store_path.read_text(encoding="utf-8"))["tickets"]}
    assert store_tickets["Build B"]["active"] is True
    assert store_tickets["Build A"]["active"] is False


def test_f5_invalid_program_key_fails_preflight_with_offending_id_and_retains_graph(tmp_path: Path) -> None:
    spec_path, factory_path = _conflict_spec_and_factory(tmp_path, initiative_id="Spring project")
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "m.json"

    dry = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--dry-run",
        ]
    )
    assert dry.returncode == 1
    assert "Spring project" in dry.stderr
    assert "Spring project" in dry.stdout
    assert "Preflight errors:" in dry.stdout
    assert "Direct dependencies:" in dry.stdout
    assert "Temporary conflicts:" in dry.stdout

    plan_no_cfg = _run_orch(["initiative", "plan", "--spec", str(spec_path)])
    assert plan_no_cfg.returncode == 1
    assert "Spring project" in plan_no_cfg.stderr
    assert "Spring project" in plan_no_cfg.stdout
    assert "Direct dependencies:" in plan_no_cfg.stdout

    pub = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert pub.returncode == 1
    assert "Spring project" in pub.stderr
    assert "Spring project" in pub.stdout
    assert "Direct dependencies:" in pub.stdout
    assert not store_path.exists()
    assert not manifest_path.exists()

    # Also verify invalid ticket IDs fail preflight with the offending ticket ID.
    bad_ticket_spec, _ = _conflict_spec_and_factory(tmp_path, initiative_id="demo", ticket_a_id="Task A")
    bad_ticket_plan = _run_orch(["initiative", "plan", "--spec", str(bad_ticket_spec)])
    assert bad_ticket_plan.returncode == 1
    assert "Task A" in bad_ticket_plan.stderr
    assert "Task A" in bad_ticket_plan.stdout
    assert "Direct dependencies:" in bad_ticket_plan.stdout


def test_f1_resume_missing_and_empty_store_preserve_manifest_and_create_nothing(tmp_path: Path) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(
        "---\n" + yaml.safe_dump(_factory_config("github"), sort_keys=False) + "---\n",
        encoding="utf-8",
    )
    spec_path = _write_json(
        tmp_path / "spec.json",
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                }
            ],
        },
    )
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "m.json"

    first = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert first.returncode == 0, first.stderr
    orig_manifest = manifest_path.read_text(encoding="utf-8")
    backup_store = tmp_path / "store.orig.json"
    store_path.rename(backup_store)

    _write_json(
        spec_path,
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "A",
                    "title": "Build A",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement A",
                },
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                },
            ],
        },
    )

    missing_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
        ]
    )
    assert missing_res.returncode == 1
    assert not store_path.exists()
    assert manifest_path.read_text(encoding="utf-8") == orig_manifest
    assert "does not exist" in missing_res.stderr
    assert "restore tracker store" in missing_res.stderr
    assert "planning flags" not in missing_res.stderr
    assert "Direct dependencies:" in missing_res.stdout

    # Existing-but-empty store must also verify B before creating A and preserve m.json.
    _write_json(store_path, {"version": 1, "tracker": "github", "next_id": 1, "tickets": []})
    empty_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
        ]
    )
    assert empty_res.returncode == 1
    assert json.loads(store_path.read_text(encoding="utf-8"))["tickets"] == []
    assert manifest_path.read_text(encoding="utf-8") == orig_manifest
    assert "o/r#1 not found" in empty_res.stderr
    match = re.search(r"`([^`]+)`", empty_res.stderr)
    assert match is not None, empty_res.stderr
    retry_tokens = shlex.split(match.group(1))

    # Restoring the original store and running the printed retry succeeds with B #1 and A #2.
    backup_store.replace(store_path)
    resumed = _run_orch(retry_tokens[1:])
    assert resumed.returncode == 0, resumed.stderr
    final_manifest = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert final_manifest.entries["B"].external_id == "1"
    assert final_manifest.entries["A"].external_id == "2"
    assert set(final_manifest.activated) == {"A", "B"}


def test_f1_cli_id_collision_preserves_usable_manifest_for_retry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(
        "---\n" + yaml.safe_dump(_factory_config("github"), sort_keys=False) + "---\n",
        encoding="utf-8",
    )
    spec_path = _write_json(
        tmp_path / "spec.json",
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                }
            ],
        },
    )
    store_path = tmp_path / "store.json"
    manifest_path = tmp_path / "m.json"

    first = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert first.returncode == 0, first.stderr
    orig_manifest = manifest_path.read_text(encoding="utf-8")

    _write_json(
        spec_path,
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "A",
                    "title": "Build A",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement A",
                },
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                },
            ],
        },
    )

    backing = initiative_cmd.GitHubFileTrackerStore(store_path)

    class ReusingClient:
        def check_permissions(self, repo: str) -> None:
            backing.check_permissions(repo)

        def find_by_program_key(self, repo: str, program_key: str) -> Any:
            return backing.find_by_program_key(repo, program_key)

        def create_ticket(self, repo: str, *, title: str, body: str, labels: Any = (), program_key: str) -> StoredTicket:
            return StoredTicket(repo=repo, external_id="1", title=title, body=body, labels=tuple(labels))

        def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket:
            return backing.update_ticket(repo, external_id, body=body)

        def read_ticket(self, repo: str, external_id: str) -> StoredTicket:
            return backing.read_ticket(repo, external_id)

        def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket:
            return backing.activate_ticket(repo, external_id, label=label)

    rc = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
        ],
        client=ReusingClient(),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "tracker reused o/r#1" in captured.err
    assert manifest_path.read_text(encoding="utf-8") == orig_manifest
    match = re.search(r"`([^`]+)`", captured.err)
    assert match is not None, captured.err
    retry_tokens = shlex.split(match.group(1))

    resumed = _run_orch(retry_tokens[1:])
    assert resumed.returncode == 0, resumed.stderr
    final_manifest = PublishManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert final_manifest.entries["B"].external_id == "1"
    assert final_manifest.entries["A"].external_id == "2"


def test_f3_seeded_missing_store_and_later_lookup_failure_report_writes_accurately(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(
        "---\n" + yaml.safe_dump(_factory_config("github"), sort_keys=False) + "---\n",
        encoding="utf-8",
    )
    store_path = _write_json(tmp_path / "store.json", {"version": 1, "tracker": "github", "next_id": 2})
    spec_path = _write_json(
        tmp_path / "spec.json",
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                }
            ],
        },
    )
    manifest_path = tmp_path / "m.json"

    first = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--manifest",
            str(manifest_path),
        ]
    )
    assert first.returncode == 0, first.stderr
    assert "B -> o/r#2" in first.stdout

    store_path.unlink()
    _write_json(
        spec_path,
        {
            "initiative_id": "demo",
            "repo": "o/r",
            "drafts": [
                {
                    "id": "A",
                    "title": "Build A",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement A",
                },
                {
                    "id": "B",
                    "title": "Build B",
                    "body": "Risk: low\nPlan first: no\n\n## Acceptance criteria\n- Implement B",
                },
            ],
        },
    )

    missing_res = _run_orch(
        [
            "initiative",
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(store_path),
            "--resume",
            str(manifest_path),
        ]
    )
    assert missing_res.returncode == 1
    assert not store_path.exists()
    assert "Mode: publish (failed before tracker writes)" in missing_res.stdout
    assert "restore tracker store" in missing_res.stderr
    assert "planning flags" not in missing_res.stderr

    # If a later lookup fails after partial writes, output must report those writes instead of zero writes.
    fresh_store_path = tmp_path / "partial-store.json"
    fresh_manifest_path = tmp_path / "partial-m.json"
    backing = initiative_cmd.GitHubFileTrackerStore(fresh_store_path)

    class LateLookupFailClient:
        def __init__(self) -> None:
            self.reads = 0

        def check_permissions(self, repo: str) -> None:
            backing.check_permissions(repo)

        def find_by_program_key(self, repo: str, program_key: str) -> Any:
            return backing.find_by_program_key(repo, program_key)

        def create_ticket(self, repo: str, *, title: str, body: str, labels: Any = (), program_key: str) -> StoredTicket:
            return backing.create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)

        def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket:
            return backing.update_ticket(repo, external_id, body=body)

        def read_ticket(self, repo: str, external_id: str) -> StoredTicket:
            self.reads += 1
            if self.reads == 2:
                raise PublishError(f"ticket {repo}#{external_id} not found in tracker store {fresh_store_path}")
            return backing.read_ticket(repo, external_id)

        def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket:
            return backing.activate_ticket(repo, external_id, label=label)

    rc = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(fresh_store_path),
            "--manifest",
            str(fresh_manifest_path),
        ],
        client=LateLookupFailClient(),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "failed before tracker writes" not in captured.out
    assert "Status: halted" in captured.out
    assert "A -> o/r#1" in captured.out
    assert "B -> o/r#2" in captured.out
    assert "Direct dependencies:" in captured.out
    assert "planning flags" not in captured.err
    assert "--resume" in captured.err
    saved = PublishManifest.from_dict(json.loads(fresh_manifest_path.read_text(encoding="utf-8")))
    assert saved.halted is True
    assert saved.entries["A"].external_id == "1"
    assert saved.entries["B"].external_id == "2"

    rc_json = initiative_cmd.initiative_command(
        [
            "publish",
            "--spec",
            str(spec_path),
            "--factory",
            f"o/r={factory_path}",
            "--authorize",
            "--actor",
            "owner",
            "--tracker",
            "github",
            "--store",
            str(fresh_store_path),
            "--resume",
            str(fresh_manifest_path),
            "--json",
        ],
        client=LateLookupFailClient(),
    )
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["status"] == "halted"
    assert payload["plan"]["tracker_writes"] == 2
    assert payload["manifest"]["entries"]["A"]["external_id"] == "1"
    assert payload["manifest"]["entries"]["B"]["external_id"] == "2"
