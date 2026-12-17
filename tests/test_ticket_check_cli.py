"""CLI tests for read-only ticket preflight (`orch check-ticket`, #4905, P00-07C)."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest
import yaml

from lib import cli
from lib.dispatch.schema import StateSchema
from lib.evidence.criteria import numbered
from lib.factory_md import load_factory_md
from lib.feeder import parse_intake
from lib.followups import SplitPart, split_issue
from lib.journeys import Journey, qa_plan, read_feature_map
from lib.queue import JobRequest, SQLiteJobQueue
from lib.ticket_check import preview_ticket

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_OPTIONS = [(), ("--json",), ("--handoffs",), ("--handoffs", "--json")]

BASE_FACTORY = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "handoff",
    "skills": [],
    "qa": {
        "enabled": True,
        "gate": "block",
        "runners": ["claude-cloud"],
        "claude_cloud": {"environment": "qa-app"},
        "profile": "none",
        "verify": "verify-app",
        "paths": ["web/**"],
        "lanes": 1,
        "lane": {
            "boot": "python3 -m http.server 8787",
            "base_url": "http://127.0.0.1:8787/",
        },
    },
}

GOOD_DRAFT = """\
Risk: low
Plan first: no
Depends on: none
Touches: lib/commands/config.py, tests/test_ticket_check_cli.py
Features: cli-scratch-db

## Goal
Expose read-only ticket preflight in orch.

## Acceptance criteria
- A CLI invocation prints the preview and exits 0 on a valid draft.
- qa(cli-scratch-db): Run the read-only CLI check against the scratch setup.

## Out of scope
- Publishing, credentials and automatic rewrites.
"""

MISSING_FEATURE_DRAFT = """\
Risk: low
Plan first: no
Depends on: none
Touches: lib/commands/config.py
Features: nonexistent-journey

## Goal
Check missing feature reporting.

## Acceptance criteria
- qa(nonexistent-journey): Exercise a journey that does not exist in the feature map.

## Out of scope
- Live writes.
"""

MALFORMED_DRAFT = """\
Depends on: 4867
Touches: /etc/passwd

## Goal
Missing required fields and contains <placeholder>.
"""


def _run_orch(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: str | bytes | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ if env is None else env)
    run_env.pop("ORCH_DB", None)
    if isinstance(stdin, bytes):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "orch"), *args],
            cwd=cwd or ROOT,
            env=run_env,
            input=stdin,
            capture_output=True,
            check=False,
        )
        return subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), *args],
        cwd=cwd or ROOT,
        env=run_env,
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )


def _write_orch(path: Path, repo: str, factory_ref: str | None = "main") -> Path:
    project: dict[str, object] = {"repo": repo}
    if factory_ref is not None:
        project["factory_ref"] = factory_ref
    data = {
        "poll_seconds": 30,
        "projects": [project],
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _write_factory(path: Path, data: dict[str, object]) -> Path:
    raw = yaml.safe_dump(data, sort_keys=False)
    path.write_text(f"---\n{raw}---\n", encoding="utf-8")
    return path


def _git(repo_dir: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_checkout(
    repo_dir: Path,
    *,
    branch: str = "main",
    factory_data: dict[str, object] | None = None,
    features: tuple[str, ...] = ("existing-flow",),
) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", branch)
    _git(repo_dir, "config", "user.name", "Test Author")
    _git(repo_dir, "config", "user.email", "author@example.com")
    cfg = dict(BASE_FACTORY if factory_data is None else factory_data)
    cfg["base_branch"] = branch
    _write_factory(repo_dir / "factory.md", cfg)
    qa_cfg = cfg.get("qa")
    if isinstance(qa_cfg, dict) and qa_cfg.get("verify"):
        skill_dir = repo_dir / "skills" / str(qa_cfg["verify"])
        (skill_dir / "features").mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# Verify skill\n", encoding="utf-8")
        (skill_dir / "features" / "README.md").write_text("# Features\n", encoding="utf-8")
        for fid in features:
            (skill_dir / "features" / f"{fid}.md").write_text(
                f"# {fid}\n\n## Source paths\n- `web/{fid}.tsx`\n",
                encoding="utf-8",
            )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", f"seed {branch}")
    return repo_dir


def test_help_lists_check_ticket() -> None:
    top = _run_orch(["--help"])
    assert top.returncode == 0
    assert "check-ticket" in top.stdout

    sub = _run_orch(["check-ticket", "--help"])
    assert sub.returncode == 0
    assert "--repo" in sub.stdout
    assert "--draft" in sub.stdout
    assert "--existing-brief" in sub.stdout
    assert "--json" in sub.stdout


def test_good_draft_text_and_json_match_fields_against_factory_repo(tmp_path: Path) -> None:
    draft = tmp_path / "good.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")

    text_run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--title",
            "feat(factory): add ticket preflight",
        ],
        cwd=tmp_path,
    )
    assert text_run.returncode == 0, text_run.stderr
    assert "status: ok" in text_run.stdout
    assert "intake_accepted: yes" in text_run.stdout
    assert "repo: maxharris1/factory" in text_run.stdout
    assert "risk: low (source: Risk line)" in text_run.stdout
    assert "plan_mode: none" in text_run.stdout
    assert "start_state: building" in text_run.stdout
    assert "journeys: cli-scratch-db" in text_run.stdout
    assert "ac-1 [review]:" in text_run.stdout
    assert "ac-2 [qa: cli-scratch-db]:" in text_run.stdout
    assert "defects (0): none" in text_run.stdout

    json_run_1 = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--title",
            "feat(factory): add ticket preflight",
            "--json",
        ],
        cwd=tmp_path,
    )
    json_run_2 = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--title",
            "feat(factory): add ticket preflight",
            "--json",
        ],
        cwd=tmp_path,
    )
    assert json_run_1.returncode == 0, json_run_1.stderr
    assert json_run_1.stdout == json_run_2.stdout
    payload = json.loads(json_run_1.stdout)
    assert payload["ok"] is True
    assert payload["intake_accepted"] is True
    assert payload["repo"] == "maxharris1/factory"
    assert payload["title"] == "feat(factory): add ticket preflight"
    assert payload["risk"] == "low"
    assert payload["risk_source"] == "Risk line"
    assert payload["plan_first"] is False
    assert payload["plan_mode"] == "none"
    assert payload["start_state"] == "building"
    assert payload["effective_type"] == "feature"
    assert payload["paths"] == ["lib/commands/config.py", "tests/test_ticket_check_cli.py"]
    assert payload["journeys"] == [{"id": "cli-scratch-db", "new": False}]
    assert [c["owner"] for c in payload["criteria"]] == ["review", "qa"]
    assert payload["criteria"][1]["journeys"] == ["cli-scratch-db"]
    assert payload["defects"] == []
    assert payload["clipped"] is False


def test_missing_feature_returns_distinct_defect_exit_code_in_text_and_json(tmp_path: Path) -> None:
    draft = tmp_path / "missing-feature.md"
    draft.write_text(MISSING_FEATURE_DRAFT, encoding="utf-8")

    text_run = _run_orch(["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft)])
    assert text_run.returncode == 1
    assert "status: failed" in text_run.stdout
    assert "intake_accepted: no" in text_run.stdout
    assert "[features-unknown]" in text_run.stdout
    assert "nonexistent-journey" in text_run.stdout

    json_run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"]
    )
    assert json_run.returncode == 1
    payload = json.loads(json_run.stdout)
    assert payload["ok"] is False
    assert payload["intake_accepted"] is False
    codes = {item["code"] for item in payload["defects"]}
    assert "features-unknown" in codes
    fields = {item["field"] for item in payload["defects"] if item["code"] == "features-unknown"}
    assert fields == {"Features"}


def test_malformed_draft_returns_deterministic_defect_result(tmp_path: Path) -> None:
    draft = tmp_path / "malformed.md"
    draft.write_text(MALFORMED_DRAFT, encoding="utf-8")

    run_1 = _run_orch(["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"])
    run_2 = _run_orch(["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"])
    assert run_1.returncode == 1
    assert run_2.returncode == 1
    assert run_1.stdout == run_2.stdout
    payload = json.loads(run_1.stdout)
    assert payload["ok"] is False
    codes = {item["code"] for item in payload["defects"]}
    assert {"no-risk", "no-plan-first", "no-criteria", "bad-reference", "unresolved-placeholder"} <= codes


def test_trusted_checkout_uses_factory_ref_and_ignores_pr_branch_and_dirty_worktree(tmp_path: Path) -> None:
    checkout = _init_checkout(tmp_path / "app", branch="dev", features=("existing-flow",))
    orch = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="dev")

    _git(checkout, "checkout", "-b", "feature/untrusted")
    untrusted_feature = checkout / "skills" / "verify-app" / "features" / "untrusted-flow.md"
    untrusted_feature.write_text("# untrusted\n", encoding="utf-8")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-m", "untrusted branch feature")
    dirty_cfg = dict(BASE_FACTORY)
    dirty_cfg["base_branch"] = "dev"
    dirty_cfg.pop("qa", None)
    _write_factory(checkout / "factory.md", dirty_cfg)

    good = tmp_path / "good.md"
    good.write_text(
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: web/app.tsx\nFeatures: existing-flow\n\n"
        "## Acceptance criteria\n- qa(existing-flow): Verify the existing flow.\n",
        encoding="utf-8",
    )
    untrusted = tmp_path / "untrusted.md"
    untrusted.write_text(
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: web/app.tsx\nFeatures: untrusted-flow\n\n"
        "## Acceptance criteria\n- qa(untrusted-flow): Verify the untrusted branch flow.\n",
        encoding="utf-8",
    )

    ok_run = _run_orch([
        "check-ticket", "--repo", "owner/app", "--draft", str(good),
        "--orch", str(orch), "--checkout", str(checkout), "--json",
    ])
    assert ok_run.returncode == 0, ok_run.stderr
    assert json.loads(ok_run.stdout)["ok"] is True

    bad_run = _run_orch([
        "check-ticket", "--repo", "owner/app", "--draft", str(untrusted),
        "--orch", str(orch), "--checkout", str(checkout), "--json",
    ])
    assert bad_run.returncode == 1, bad_run.stderr
    payload = json.loads(bad_run.stdout)
    assert payload["ok"] is False
    assert any(d["code"] == "features-unknown" for d in payload["defects"])


def _seed_history(path: Path) -> None:
    queue = SQLiteJobQueue(path, clock=lambda: 1.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    request = JobRequest("maxharris1/factory", "7", "qa", "qa", "1", 600, head="a" * 40)
    job = queue.enqueue(request, dedupe_key="prior-qa")
    queue.claim("qa")
    queue.finish(job.id, owner="qa", handoff_comment_id="prior-report")
    with queue.connect() as db:
        db.execute(
            "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, verdict) VALUES (?, ?, '2', ?, 'APPROVE')",
            (request.repo, request.ticket_id, request.head),
        )
        db.execute(
            "INSERT INTO qa_evidence_approvals (repo, ticket_id, comment_id, job_id, report_id) "
            "VALUES (?, ?, '3', ?, 'prior-report')",
            (request.repo, request.ticket_id, job.id),
        )


@pytest.mark.parametrize("compare, options", [(False, ("--json",)), *((True, args) for args in OUTPUT_OPTIONS)])
def test_no_live_issues_or_orch_db_touched(tmp_path: Path, compare: bool, options: tuple[str, ...]) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")
    brief = _write_existing_brief(tmp_path / "brief.md", GOOD_DRAFT.replace("scratch setup", "old setup"))
    args = ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--checkout", str(ROOT), *options]
    if compare:
        args.extend(["--existing-brief", str(brief)])
    originals = {path: path.read_bytes() for path in (draft, brief)}

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text("#!/bin/sh\ntouch \"$GH_CALLED\"\nexit 99\n", encoding="utf-8")
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    missing_db = tmp_path / "never-created" / "orch.db"
    history = tmp_path / "orch.db"
    _seed_history(history)
    originals[history] = history.read_bytes()
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["GH_CALLED"] = str(tmp_path / "gh-called")
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env.pop("LINEAR_API_KEY", None)

    for db in (missing_db, history):
        env["ORCH_DB"] = str(db)
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "orch"), *args],
            cwd=tmp_path, env=env, text=True, capture_output=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert ("brief-pass-test-drift" in result.stdout) == compare
        assert not Path(env["GH_CALLED"]).exists()
        assert not missing_db.parent.exists()
        assert not list(tmp_path.glob("orch.db-*"))
        for path, original in originals.items():
            assert path.read_bytes() == original


@pytest.mark.parametrize("options", OUTPUT_OPTIONS)
def test_existing_brief_preview_is_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: tuple[str, ...],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("preview attempted network or database access")

    draft = tmp_path / "draft.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")
    brief = _write_existing_brief(tmp_path / "brief.md", GOOD_DRAFT.replace("scratch setup", "old setup"))
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    assert cli.main([
        "check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft),
        "--checkout", str(ROOT), "--existing-brief", str(brief), *options,
    ]) == 0
    assert "brief-pass-test-drift" in capsys.readouterr().out


def test_split_issue_compatibility_boundary(tmp_path: Path) -> None:
    part = SplitPart(
        title="Add read-only ticket preflight",
        scope="Expose `orch check-ticket` against trusted project settings.",
        criteria=(
            "CLI prints the preview and exits 1 on defects.",
            "qa(cli-scratch-db): Verify the scratch CLI check stays read-only.",
        ),
        depends=(),
        estimate=120,
    )
    title, body = split_issue(
        "4905",
        "https://github.com/maxharris1/factory/pull/5085#issuecomment-1",
        "1",
        1,
        part,
        "low",
        (),
        (Journey("cli-scratch-db"),),
    )
    draft = tmp_path / "split-child.md"
    draft.write_text(body, encoding="utf-8")

    ok_run = _run_orch([
        "check-ticket",
        "--repo",
        "maxharris1/factory",
        "--draft",
        str(draft),
        "--title",
        title,
        "--json",
    ])
    assert ok_run.returncode == 0, ok_run.stderr
    payload = json.loads(ok_run.stdout)
    assert payload["ok"] is True
    assert payload["intake_accepted"] is True
    assert payload["plan_mode"] == "none"
    assert payload["start_state"] == "building"
    assert [c["owner"] for c in payload["criteria"]] == ["review", "qa"]

    bad_title, bad_body = split_issue(
        "4905",
        "https://github.com/maxharris1/factory/pull/5085#issuecomment-1",
        "1",
        2,
        SplitPart(
            title="Bad split feature",
            scope="Missing feature",
            criteria=("qa(no-such-journey): Verify missing journey.",),
            depends=(),
            estimate=40,
        ),
        "low",
        (),
        (Journey("no-such-journey"),),
    )
    bad_draft = tmp_path / "split-bad.md"
    bad_draft.write_text(bad_body, encoding="utf-8")
    bad_run = _run_orch([
        "check-ticket",
        "--repo",
        "maxharris1/factory",
        "--draft",
        str(bad_draft),
        "--title",
        bad_title,
        "--json",
    ])
    assert bad_run.returncode == 1
    assert any(d["code"] == "features-unknown" for d in json.loads(bad_run.stdout)["defects"])


def test_stdin_labels_and_explicit_factory_with_features_dir(tmp_path: Path) -> None:
    factory_path = _write_factory(tmp_path / "factory.md", BASE_FACTORY)
    orch_path = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="main")
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    (features_dir / "signup.md").write_text("# signup\n", encoding="utf-8")

    draft_text = (
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: lib/a.py\nFeatures: signup\n\n"
        "## Acceptance criteria\n- qa(signup): Verify signup flow.\n"
    )
    run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "owner/app",
            "--draft",
            "-",
            "--orch",
            str(orch_path),
            "--factory",
            str(factory_path),
            "--features-dir",
            str(features_dir),
            "--label",
            "risk:high",
            "--json",
        ],
        stdin=draft_text,
    )
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["ok"] is True
    assert payload["risk"] == "high"
    assert payload["risk_source"] == "risk:high label"


def test_warnings_exit_zero_and_surface_in_text_and_json(tmp_path: Path) -> None:
    draft = tmp_path / "warn.md"
    draft.write_text(
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: lib/commands/config.py\n\n"
        "## Acceptance criteria\n- Ensure all handlers validate flags consistently.\n",
        encoding="utf-8",
    )
    text_run = _run_orch(["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft)])
    assert text_run.returncode == 0, text_run.stderr
    assert "status: ok" in text_run.stdout
    assert "[unbounded-criterion]" in text_run.stdout

    json_run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"]
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    assert payload["ok"] is True
    assert any(item["code"] == "unbounded-criterion" for item in payload["warnings"])


def test_usage_and_input_errors_return_exit_2(tmp_path: Path) -> None:
    draft = tmp_path / "good.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")

    bad_repo = _run_orch(["check-ticket", "--repo", "not-a-repo", "--draft", str(draft)])
    assert bad_repo.returncode == 2
    assert bad_repo.stdout == ""
    assert "orch check-ticket:" in bad_repo.stderr

    missing_draft = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(tmp_path / "missing.md")]
    )
    assert missing_draft.returncode == 2
    assert missing_draft.stdout == ""

    bad_utf8 = tmp_path / "binary.md"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
    utf8_run = _run_orch(["check-ticket", "--repo", "maxharris1/factory", "--draft", str(bad_utf8)])
    assert utf8_run.returncode == 2
    assert utf8_run.stdout == ""

    orch_path = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="dev")
    mismatched_factory = _write_factory(tmp_path / "factory.md", BASE_FACTORY)
    mismatch_run = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(orch_path),
        "--factory",
        str(mismatched_factory),
    ])
    assert mismatch_run.returncode == 2
    assert "factory_ref" in mismatch_run.stderr

    matching_orch = _write_orch(tmp_path / "orch-main.yml", "owner/app", factory_ref="main")
    no_features_dir = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(matching_orch),
        "--factory",
        str(mismatched_factory),
    ])
    assert no_features_dir.returncode == 2
    assert "--features-dir" in no_features_dir.stderr

    conflict = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--factory",
        str(mismatched_factory),
        "--checkout",
        str(tmp_path),
    ])
    assert conflict.returncode == 2

    unknown_repo = _run_orch(["check-ticket", "--repo", "nobody/unknown", "--draft", str(draft)])
    assert unknown_repo.returncode == 2
    assert "not in" in unknown_repo.stderr

    no_ref_orch = _write_orch(tmp_path / "orch-no-ref.yml", "owner/app", factory_ref=None)
    no_ref_run = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(no_ref_orch),
    ])
    assert no_ref_run.returncode == 2
    assert "factory_ref" in no_ref_run.stderr

    bad_stdin = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", "-"],
        stdin=b"\xff\xfe",
    )
    assert bad_stdin.returncode == 2
    assert bad_stdin.stdout == ""

    missing_fdir = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(matching_orch),
        "--factory",
        str(mismatched_factory),
        "--features-dir",
        str(tmp_path / "no-such-dir"),
    ])
    assert missing_fdir.returncode == 2
    assert "features directory not found" in missing_fdir.stderr


@pytest.mark.parametrize("options", OUTPUT_OPTIONS)
def test_ordinary_draft_output_matches_preview_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], options: tuple[str, ...],
) -> None:
    factory_path = _write_factory(tmp_path / "factory.md", BASE_FACTORY)
    orch_path = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="main")
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    (features_dir / "signup.md").write_text("# signup\n", encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft_body = (
        "Risk: low\nPlan first: no\nDepends on: #12\nConflicts with: #13\n"
        "Touches: web/signup.tsx\nFeatures: signup\nDesign ref: docs/signup.png\n\n"
        "## Acceptance criteria\n"
        "- Signup submits once.\n"
        "- qa(signup): Verify signup renders cleanly.\n"
        "- ops: Rotate staging seed.\n\n"
        "## Assumed environment\n- Seeded staging user.\n\n"
        "## Out of scope\n- Password reset.\n"
    )
    draft.write_text(draft_body, encoding="utf-8")

    code = cli.main([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--title",
        "feat(auth): signup",
        "--orch",
        str(orch_path),
        "--factory",
        str(factory_path),
        "--features-dir",
        str(features_dir),
        *options,
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "brief_comparison" not in out and "brief-" not in out and "[omitted]" not in out
    assert "Signup submits once." in out and "Verify signup renders cleanly." in out
    if "--json" not in options:
        assert ("handoffs: rendered" in out) == ("--handoffs" in options)
        return

    factory_cfg, _ = load_factory_md(factory_path)
    feature_map = read_feature_map(
        "verify-app",
        "",
        ["signup.md"],
        lambda p: (features_dir / Path(p).name).read_text(encoding="utf-8"),
    )
    expected = preview_ticket(
        draft_body,
        repo="owner/app",
        title="feat(auth): signup",
        factory=factory_cfg,
        feature_map=feature_map,
    ).to_dict()
    payload = json.loads(out)
    if "--handoffs" in options:
        assert draft_body.strip() in payload.pop("handoffs")["brief"]
    assert payload == expected


def test_missing_verify_skill_in_checkout_fails_closed_for_features_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "no-skill-repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test Author")
    _git(repo_dir, "config", "user.email", "author@example.com")
    _write_factory(repo_dir / "factory.md", BASE_FACTORY)
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "seed without verify skill")
    orch_path = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="main")

    with_features = tmp_path / "with-features.md"
    with_features.write_text(MISSING_FEATURE_DRAFT, encoding="utf-8")
    code = cli.main([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(with_features),
        "--orch",
        str(orch_path),
        "--checkout",
        str(repo_dir),
    ])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "verify skill verify-app not found" in captured.err

    without_features = tmp_path / "without-features.md"
    without_features.write_text(
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: lib/a.py\n\n"
        "## Acceptance criteria\n- Works without QA features.\n",
        encoding="utf-8",
    )
    code_ok = cli.main([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(without_features),
        "--orch",
        str(orch_path),
        "--checkout",
        str(repo_dir),
    ])
    captured_ok = capsys.readouterr()
    assert code_ok == 0
    assert "status: ok" in captured_ok.out


def test_subdirectory_cwd_and_checkout_resolve_full_trusted_tree(tmp_path: Path) -> None:
    draft = tmp_path / "good.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")

    root_run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"],
        cwd=ROOT,
    )
    assert root_run.returncode == 0, root_run.stderr

    subdir_run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"],
        cwd=ROOT / "lib",
    )
    assert subdir_run.returncode == 0, subdir_run.stderr
    assert subdir_run.stdout == root_run.stdout

    deep_subdir_run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", str(draft), "--json"],
        cwd=ROOT / "lib" / "commands",
    )
    assert deep_subdir_run.returncode == 0, deep_subdir_run.stderr
    assert deep_subdir_run.stdout == root_run.stdout

    explicit_subdir_run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--checkout",
            str(ROOT / "lib"),
            "--json",
        ],
        cwd=tmp_path,
    )
    assert explicit_subdir_run.returncode == 0, explicit_subdir_run.stderr
    assert explicit_subdir_run.stdout == root_run.stdout


def test_checkout_subdir_not_in_trusted_ref_and_bare_clone(tmp_path: Path) -> None:
    checkout = _init_checkout(tmp_path / "app", branch="main", features=("existing-flow",))
    orch = _write_orch(tmp_path / "orch.yml", "owner/app", factory_ref="main")

    _git(checkout, "checkout", "-b", "feature/new-dir")
    new_subdir = checkout / "nested" / "subdir"
    new_subdir.mkdir(parents=True)
    (new_subdir / "note.txt").write_text("hi\n", encoding="utf-8")

    bare = tmp_path / "app.git"
    subprocess.run(
        ["git", "clone", "--bare", str(checkout), str(bare)],
        check=True,
        capture_output=True,
        text=True,
    )

    draft = tmp_path / "good.md"
    draft.write_text(
        "Risk: low\nPlan first: no\nDepends on: none\nTouches: web/app.tsx\nFeatures: existing-flow\n\n"
        "## Acceptance criteria\n- qa(existing-flow): Verify the existing flow.\n",
        encoding="utf-8",
    )

    root_run = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(orch),
        "--checkout",
        str(checkout),
        "--json",
    ])
    assert root_run.returncode == 0, root_run.stderr

    new_subdir_run = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(orch),
        "--checkout",
        str(new_subdir),
        "--json",
    ])
    assert new_subdir_run.returncode == 0, new_subdir_run.stderr
    assert new_subdir_run.stdout == root_run.stdout

    bare_run = _run_orch([
        "check-ticket",
        "--repo",
        "owner/app",
        "--draft",
        str(draft),
        "--orch",
        str(orch),
        "--checkout",
        str(bare),
        "--json",
    ])
    assert bare_run.returncode == 0, bare_run.stderr
    assert bare_run.stdout == root_run.stdout


def _write_existing_brief(path: Path, draft: str, *, verify: str = "verify-factory") -> Path:
    template = parse_intake(draft, ())
    criteria = numbered(draft)
    plan = qa_plan(verify, "b" * 40, template.journeys, ((c.id, c.text) for c in criteria))
    path.write_text(
        "\n".join(
            [
                "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->",
                "**Brief for draft**",
                "",
                *plan.render(),
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_existing_brief_reports_same_tag_pass_test_drift_in_text_and_json(tmp_path: Path) -> None:
    brief = _write_existing_brief(tmp_path / "brief.md", GOOD_DRAFT)
    amended = tmp_path / "amended.md"
    amended.write_text(
        GOOD_DRAFT.replace(
            "Run the read-only CLI check against the scratch setup.",
            "Run the read-only CLI check and verify JSON drift details against the scratch setup.",
        ),
        encoding="utf-8",
    )

    text_run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(amended),
            "--existing-brief",
            str(brief),
        ],
        cwd=tmp_path,
    )
    assert text_run.returncode == 0, text_run.stderr
    assert "status: ok" in text_run.stdout
    assert "[brief-pass-test-drift] (Acceptance criteria)" in text_run.stdout
    assert "brief_comparison: drift" in text_run.stdout
    assert "qa-1 (ac-2) [regression: cli-scratch-db]" in text_run.stdout
    assert "frozen_pass_test: Run the read-only CLI check against the scratch setup." in text_run.stdout
    assert (
        "proposed_pass_test: Run the read-only CLI check and verify JSON drift details against the scratch setup."
        in text_run.stdout
    )

    json_args = [
        "check-ticket",
        "--repo",
        "maxharris1/factory",
        "--draft",
        str(amended),
        "--existing-brief",
        str(brief),
        "--json",
    ]
    json_run_1 = _run_orch(json_args, cwd=tmp_path)
    json_run_2 = _run_orch(json_args, cwd=tmp_path)
    assert json_run_1.returncode == 0, json_run_1.stderr
    assert json_run_1.stdout == json_run_2.stdout

    payload = json.loads(json_run_1.stdout)
    assert payload["ok"] is True
    assert any(
        w["code"] == "brief-pass-test-drift" and w["field"] == "Acceptance criteria" and w["value"] == "ac-2"
        for w in payload["warnings"]
    )
    assert payload["brief_comparison"] == {
        "has_qa_plan": True,
        "has_drift": True,
        "status": "drift",
        "tag_changes": [],
        "problems": [],
        "edited_tag_criterion": None,
        "edited_tag_reason": None,
        "pass_test_changes": [
            {
                "kind": "pass-test-stale",
                "scenario_id": "qa-1",
                "criterion": "ac-2",
                "lane": "regression",
                "journeys": ["cli-scratch-db"],
                "frozen_pass_test": "Run the read-only CLI check against the scratch setup.",
                "proposed_pass_test": (
                    "Run the read-only CLI check and verify JSON drift details against the scratch setup."
                ),
            }
        ],
    }


def test_existing_brief_no_warning_on_identical_or_unrelated_prose_edit(tmp_path: Path) -> None:
    brief = _write_existing_brief(tmp_path / "brief.md", GOOD_DRAFT)
    identical = tmp_path / "identical.md"
    identical.write_text(GOOD_DRAFT, encoding="utf-8")
    prose_edit = tmp_path / "prose.md"
    prose_edit.write_text(
        GOOD_DRAFT.replace(
            "Expose read-only ticket preflight in orch.",
            "Document and expose read-only ticket preflight in orch.",
        ).replace(
            "A CLI invocation prints the preview and exits 0 on a valid draft.",
            "A CLI invocation prints the preview and returns exit code 0 on a valid draft.",
        ),
        encoding="utf-8",
    )

    for draft_path in (identical, prose_edit):
        text_run = _run_orch(
            [
                "check-ticket",
                "--repo",
                "maxharris1/factory",
                "--draft",
                str(draft_path),
                "--existing-brief",
                str(brief),
            ],
            cwd=tmp_path,
        )
        assert text_run.returncode == 0, text_run.stderr
        assert "warnings (0): none" in text_run.stdout
        assert "brief_comparison: match" in text_run.stdout
        assert "pass_test_changes (0): none" in text_run.stdout

        json_run = _run_orch(
            [
                "check-ticket",
                "--repo",
                "maxharris1/factory",
                "--draft",
                str(draft_path),
                "--existing-brief",
                str(brief),
                "--json",
            ],
            cwd=tmp_path,
        )
        assert json_run.returncode == 0, json_run.stderr
        payload = json.loads(json_run.stdout)
        assert payload["warnings"] == []
        assert payload["brief_comparison"] == {
            "has_qa_plan": True,
            "has_drift": False,
            "status": "match",
            "tag_changes": [],
            "problems": [],
            "edited_tag_criterion": None,
            "edited_tag_reason": None,
            "pass_test_changes": [],
        }


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_existing_brief_scrubs_credentials_and_signed_urls_without_handoffs(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    token = "ghp_" + "z" * 36
    original_draft = GOOD_DRAFT.replace(
        "Run the read-only CLI check against the scratch setup.",
        f"Check https://example.org/frozen.png?token=frozen-secret with {token}.",
    )
    amended_draft = GOOD_DRAFT.replace(
        "Run the read-only CLI check against the scratch setup.",
        "Check https://example.org/proposed.png?token=proposed-secret after reload.",
    )
    brief = _write_existing_brief(tmp_path / "brief.md", original_draft)
    draft = tmp_path / "draft.md"
    draft.write_text(amended_draft, encoding="utf-8")

    run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--existing-brief",
            str(brief),
            *extra,
        ],
        cwd=tmp_path,
    )
    assert run.returncode == 0, run.stderr
    assert "frozen-secret" not in run.stdout
    assert "proposed-secret" not in run.stdout
    assert token not in run.stdout
    assert "https://example.org/frozen.png?[redacted]" in run.stdout
    assert "https://example.org/proposed.png?[redacted]" in run.stdout


def test_existing_brief_missing_file_exits_2(tmp_path: Path) -> None:
    draft = tmp_path / "good.md"
    draft.write_text(GOOD_DRAFT, encoding="utf-8")

    missing = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--draft",
            str(draft),
            "--existing-brief",
            str(tmp_path / "missing-brief.md"),
        ],
        cwd=tmp_path,
    )
    assert missing.returncode == 2
    assert missing.stdout == ""
    assert "existing brief file not found" in missing.stderr


def test_existing_brief_reports_drift_for_bold_heading_checkbox_replay(tmp_path: Path) -> None:
    original_text = (
        "Risk: low\n"
        "Plan first: no\n"
        "Depends on: none\n"
        "Touches: lib/commands/config.py\n"
        "Features: cli-scratch-db\n\n"
        "## Goal\n"
        "Show record totals.\n\n"
        "## **Acceptance criteria**\n"
        "- [ ] qa(cli-scratch-db): Show exactly two rows.\n\n"
        "## Out of scope\n"
        "- File writes.\n"
    )
    original = tmp_path / "original.md"
    original.write_text(original_text, encoding="utf-8")

    first = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--factory",
            str(ROOT / "factory.md"),
            "--features-dir",
            str(ROOT / "skills" / "factory" / "verify-factory" / "features"),
            "--draft",
            str(original),
            "--handoffs",
            "--json",
        ],
        cwd=tmp_path,
    )
    assert first.returncode == 0, first.stderr
    brief = tmp_path / "brief.md"
    brief.write_text(json.loads(first.stdout)["handoffs"]["brief"], encoding="utf-8")

    amended = tmp_path / "amended.md"
    amended.write_text(original_text.replace("two rows", "three rows"), encoding="utf-8")
    prose_only = tmp_path / "prose.md"
    prose_only.write_text(
        original_text.replace("Show record totals.", "Show summary record totals."),
        encoding="utf-8",
    )

    for unchanged in (original, prose_only):
        control = _run_orch(
            [
                "check-ticket",
                "--repo",
                "maxharris1/factory",
                "--factory",
                str(ROOT / "factory.md"),
                "--features-dir",
                str(ROOT / "skills" / "factory" / "verify-factory" / "features"),
                "--draft",
                str(unchanged),
                "--handoffs",
                "--existing-brief",
                str(brief),
                "--json",
            ],
            cwd=tmp_path,
        )
        assert control.returncode == 0, control.stderr
        control_payload = json.loads(control.stdout)
        assert control_payload["ok"] is True
        assert control_payload["warnings"] == []
        assert control_payload["brief_comparison"] == {
            "has_qa_plan": True,
            "has_drift": False,
            "status": "match",
            "tag_changes": [],
            "problems": [],
            "edited_tag_criterion": None,
            "edited_tag_reason": None,
            "pass_test_changes": [],
        }

    json_run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--factory",
            str(ROOT / "factory.md"),
            "--features-dir",
            str(ROOT / "skills" / "factory" / "verify-factory" / "features"),
            "--draft",
            str(amended),
            "--handoffs",
            "--existing-brief",
            str(brief),
            "--json",
        ],
        cwd=tmp_path,
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    assert payload["ok"] is True
    assert any(
        w["code"] == "brief-pass-test-drift" and w["field"] == "Acceptance criteria" and w["value"] == "ac-1"
        for w in payload["warnings"]
    )
    assert payload["handoffs"]["lane_pass_tests"] == [
        {
            "id": "qa-1",
            "criterion": "ac-1",
            "lane": "regression",
            "pass_test": "Show exactly three rows.",
        }
    ]
    assert payload["brief_comparison"] == {
        "has_qa_plan": True,
        "has_drift": True,
        "status": "drift",
        "tag_changes": [],
        "problems": [],
        "edited_tag_criterion": None,
        "edited_tag_reason": None,
        "pass_test_changes": [
            {
                "kind": "pass-test-stale",
                "scenario_id": "qa-1",
                "criterion": "ac-1",
                "lane": "regression",
                "journeys": ["cli-scratch-db"],
                "frozen_pass_test": "Show exactly two rows.",
                "proposed_pass_test": "Show exactly three rows.",
            }
        ],
    }

    text_run = _run_orch(
        [
            "check-ticket",
            "--repo",
            "maxharris1/factory",
            "--factory",
            str(ROOT / "factory.md"),
            "--features-dir",
            str(ROOT / "skills" / "factory" / "verify-factory" / "features"),
            "--draft",
            str(amended),
            "--existing-brief",
            str(brief),
        ],
        cwd=tmp_path,
    )
    assert text_run.returncode == 0, text_run.stderr
    assert "[brief-pass-test-drift] (Acceptance criteria)" in text_run.stdout
    assert "brief_comparison: drift" in text_run.stdout
    assert "qa-1 (ac-1) [regression: cli-scratch-db]" in text_run.stdout
    assert "frozen_pass_test: Show exactly two rows." in text_run.stdout
    assert "proposed_pass_test: Show exactly three rows." in text_run.stdout


@pytest.mark.parametrize("options", OUTPUT_OPTIONS)
def test_existing_brief_boundary_output_is_deterministic_and_private(tmp_path: Path, options: tuple[str, ...]) -> None:
    draft = GOOD_DRAFT.replace("- A CLI invocation", "- qa: PRIVATE-UNCHANGED\n- A CLI invocation")
    token = "ghp_" + "z" * 36
    url = "https://user:PRIVATE-PASSWORD@example.org/file?X-Amz-Signature=PRIVATE-SIGNATURE#sig=PRIVATE"
    original = draft.replace("Run the", f"{token} {url} https://{token}.example.org/path Run the")
    brief = _write_existing_brief(tmp_path / "brief.md", original)
    with brief.open("a") as stream:
        stream.write("### Ticket\n```\nPRIVATE-TICKET\n```\n### factory.md\nPRIVATE-CONTEXT\n")
    args = ["check-ticket", "--repo", "maxharris1/factory", "--draft", "-", "--existing-brief", str(brief), *options]
    first, second = [_run_orch(args, cwd=tmp_path, stdin=draft) for _ in range(2)]
    assert first.returncode == second.returncode == 0
    assert first.stderr == second.stderr == ""
    assert first.stdout == second.stdout
    assert "PRIVATE" not in first.stdout and token not in first.stdout
    assert "https://example.org/file?[redacted]" in first.stdout
    assert "pass-test-stale" in first.stdout


@pytest.mark.parametrize("arg", [".", "bad.bin", "", "-"])
def test_existing_brief_io_errors_exit_2(tmp_path: Path, arg: str) -> None:
    (tmp_path / "bad.bin").write_bytes(b"PRIVATE\xff")
    (tmp_path / "-").write_text("PRIVATE")
    run = _run_orch(
        ["check-ticket", "--repo", "maxharris1/factory", "--draft", "-", "--existing-brief", arg],
        cwd=tmp_path, stdin=GOOD_DRAFT,
    )
    assert run.returncode == 2 and run.stdout == ""
    assert "existing brief" in run.stderr and "PRIVATE" not in run.stderr


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_existing_brief_reports_tag_changes_and_problems_without_prose(tmp_path: Path, extra: tuple[str, ...]) -> None:
    brief = _write_existing_brief(tmp_path / "brief.md", GOOD_DRAFT)
    args = ["check-ticket", "--repo", "maxharris1/factory", "--draft", "-", "--existing-brief", str(brief), *extra]
    removed = _run_orch(args, cwd=tmp_path, stdin=GOOD_DRAFT.replace("qa(cli-scratch-db):", "review:"))
    draft = GOOD_DRAFT.split("## Acceptance criteria")[0] + "## Acceptance criteria\n- ac-2: qa: PRIVATE\n"
    mismatch = _run_orch(args, cwd=tmp_path, stdin=draft)
    assert removed.returncode == mismatch.returncode == 0
    assert "brief-qa-tag-removed" in removed.stdout and "brief-pass-test-drift" not in removed.stdout
    assert "brief-comparison-ambiguous" in mismatch.stdout and "PRIVATE" not in mismatch.stdout
    problem = "draft-ac-prefix-mismatch:ac-1!=ac-2"
    if extra:
        assert json.loads(removed.stdout)["brief_comparison"]["tag_changes"] == [
            {
                "criterion": "ac-2", "kind": "qa-tag-removed",
                "frozen_journeys": ["cli-scratch-db"], "proposed_journeys": [],
            }
        ]
        assert json.loads(mismatch.stdout)["brief_comparison"]["problems"] == [problem]
    else:
        assert "brief_comparison: edited-tag\ntag_changes (1):" in removed.stdout
        assert "ac-2 qa-tag-removed frozen=[cli-scratch-db] proposed=[]" in removed.stdout
        assert f"problems (1):\n  - {problem}" in mismatch.stdout


def test_existing_brief_compares_a_split_child_by_parent_labels_in_text_and_json(tmp_path: Path) -> None:
    from lib.dispatcher import Comment
    from lib.evidence.criteria import issue_criteria
    from lib.evidence.scenarios import LiveScenarios, qa_scenarios

    frozen = "Run the read-only CLI check and expect exactly two rows."
    part = SplitPart(
        "Preflight", ("ac-3: review: The CLI prints the preview and exits 0.", f"ac-6: qa(cli-scratch-db): {frozen}"),
        80, (),
    )
    child = split_issue("6756", "https://example.test/plan", "77", 2, part, "low", (), (Journey("cli-scratch-db"),))[1]
    args = ["check-ticket", "--repo", "maxharris1/factory", "--draft", "-"]
    feeder = _run_orch([*args, "--handoffs", "--json"], stdin=child)
    assert feeder.returncode == 0, feeder.stderr
    brief_body = json.loads(feeder.stdout)["handoffs"]["brief"]
    assert "- ac-2 [cli-scratch-db]: " + frozen in brief_body
    brief = tmp_path / "brief.md"
    brief.write_text(brief_body, encoding="utf-8")
    args.extend(["--existing-brief", str(brief)])

    def compare(draft: str) -> tuple[dict[str, object], str]:
        as_json, as_text = _run_orch([*args, "--json"], stdin=draft), _run_orch(args, stdin=draft)
        assert as_json.returncode == as_text.returncode == 0, as_json.stderr + as_text.stderr
        return json.loads(as_json.stdout)["brief_comparison"], as_text.stdout

    labels = "parent_labels (2):\n  - ac-1 is parent ac-3\n  - ac-2 is parent ac-6\n"
    unchanged, text = compare(child)
    assert (unchanged["status"], unchanged["parent_labels"]) == ("match", {"ac-1": "ac-3", "ac-2": "ac-6"})
    assert "brief_comparison: match\n" + labels in text

    amended = child.replace("exactly two rows", "exactly three rows")
    drift, text = compare(amended)
    active = qa_scenarios(Comment("1", "factory-app[bot]", brief_body, 1.0), issue_criteria(amended), ())
    assert isinstance(active, LiveScenarios) and active.scenarios[0].passes == frozen
    assert drift["status"] == "drift" and drift["problems"] == []
    assert drift["pass_test_changes"] == [
        {
            "kind": "pass-test-stale", "scenario_id": "qa-1", "criterion": "ac-2", "lane": "regression",
            "journeys": ["cli-scratch-db"], "frozen_pass_test": active.scenarios[0].passes,
            "proposed_pass_test": "Run the read-only CLI check and expect exactly three rows.",
        }
    ]
    assert "brief_comparison: drift\n" + labels in text
    assert "qa-1 (ac-2) [regression: cli-scratch-db] pass-test-stale" in text
    assert f"frozen_pass_test: {active.scenarios[0].passes}" in text
    assert "proposed_pass_test: Run the read-only CLI check and expect exactly three rows." in text

    edited, text = compare(child.replace("qa(cli-scratch-db):", "review:"))
    assert (edited["status"], edited["edited_tag_criterion"]) == ("edited-tag", "ac-2")
    assert edited["tag_changes"] == [
        {"criterion": "ac-2", "kind": "qa-tag-removed", "frozen_journeys": ["cli-scratch-db"], "proposed_journeys": []}
    ]
    assert "brief_comparison: edited-tag\n" + labels in text
    assert "ac-2 qa-tag-removed frozen=[cli-scratch-db] proposed=[]" in text
