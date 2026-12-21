from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import BriefError, render_qa_brief
from lib.brief import qa as qa_brief
from lib.brief.qa import STARTUP_CONNECT_TIMEOUT, STARTUP_MAX_TIME, WORKTREE, LaneFacts
from lib.factory_md import QaLanePrerequisites
from lib.qa_storage import (
    CHECKS_PHASE, STARTUP_PHASES, STARTUP_RECEIPT_CAP, UPLOAD_LAUNCH_ALLOWANCE, UPLOAD_TARGETS, StartupLink,
    links_for_lane,
)
from tests.qa_support import FakeStorage
from tests.regenerate_brief_snapshots import QA_CASES, UPLOADS, render_qa_snapshot, upload_link
from tests.test_qa_brief import GIT_ENV, RUNNERS, _git, _telemetry_receiver, brief_block, run_script
from tests.test_qa_prerequisite_readiness import SHELLS, SWARM, _assert_blocked_handover, _facts, _tool

NPM = QaLanePrerequisites(("node", "npm", "npx"), ("package.json",))
_UTILITIES = ("bash", "curl", "git", "grep", "mkdir", "sh", "sleep", "touch")
_HEARTBEAT = upload_link("live/heartbeat/attempt-1.txt")


def _repo(tmp_path: Path, build: Callable[[Path], None]) -> tuple[Path, str, str]:
    clone = tmp_path / "clone"
    _git("init", "-b", "main", clone, cwd=tmp_path)
    build(clone)
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "base", cwd=clone)
    base = _git("rev-parse", "HEAD", cwd=clone)
    (clone / "README.md").write_text("head\n")
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "head", cwd=clone)
    return clone, base, _git("rev-parse", "HEAD", cwd=clone)


def _npm_project(*, deps: str = "present", package: str = "file") -> Callable[[Path], None]:
    def build(clone: Path) -> None:
        if package == "file":
            (clone / "package.json").write_text("{}\n")
        elif package == "escaping":
            (clone / "package.json").symlink_to(clone.parent / "outside/package.json")
        (clone / "scripts/qa").mkdir(parents=True)
        (clone / "scripts/qa/boot-lane.sh").write_text("touch booted\n")
        if deps == "present":
            (clone / "node_modules/left-pad").mkdir(parents=True)
            (clone / "node_modules/left-pad/index.js").write_text("")
        elif deps == "escaping":
            (clone / "node_modules").symlink_to(clone.parent / "outside/node_modules")
    return build


def _with_checks(facts: LaneFacts, *, checks: bool = True, heartbeat: bool = False) -> LaneFacts:
    phases = (*STARTUP_PHASES, CHECKS_PHASE) if checks else STARTUP_PHASES
    startup = tuple(StartupLink(phase, upload_link(f"live/startup/{phase}.json")) for phase in phases)
    return replace(facts, links=replace(facts.links, startup=startup, heartbeat=_HEARTBEAT if heartbeat else None))


def _tools(tmp_path: Path, *, missing: str = "", broken: str = "") -> dict[str, str]:
    tools, utilities = tmp_path / "bin", tmp_path / "utilities"
    tools.mkdir()
    utilities.mkdir()
    for name in _UTILITIES:
        (utilities / name).symlink_to(shutil.which(name))
    for name in NPM.executables:
        if name != missing:
            _tool(tools / name, mode=0o644 if name == broken else 0o755)
    outside = tmp_path / "outside"
    (outside / "node_modules").mkdir(parents=True)
    (outside / "package.json").write_text("{}\n")
    return {**GIT_ENV, "PATH": f"{tools}:{utilities}", "CDPATH": str(tmp_path)}


def _checkout(brief: str, clone: Path, tmp_path: Path, env: dict[str, str], url: str, shell: str = "sh",
              worktree: str = "wt") -> subprocess.CompletedProcess[str]:
    name, errexit, pipefail = SHELLS[shell]
    paths = {WORKTREE: tmp_path / worktree, SWARM: tmp_path / "swarm", UPLOADS: url}
    return run_script(brief_block(brief, "Exact commit"), clone, paths, env=env, shell=name, errexit=errexit,
                      pipefail=pipefail, timeout=15)


def _checks(hits: list) -> dict[str, object]:
    (body,) = [hit.body for hit in hits if hit.name == "checks.json"]
    assert len(body) <= STARTUP_RECEIPT_CAP
    return json.loads(body)


def _no_tool_ran(tmp_path: Path) -> None:
    assert not list(tmp_path.rglob("*.ran"))


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("shell", SHELLS)
def test_npm_lane_records_three_tools_boot_file_and_dependencies(tmp_path: Path, runner: str, shell: str) -> None:
    clone, base, head = _repo(tmp_path, _npm_project())
    env = _tools(tmp_path)
    for kind in ("head", "base-check", "regression"):
        facts = _with_checks(_facts(head, NPM, base_commit=base, kind=kind))
        brief = render_qa_brief(facts, runner)
        assert brief == render_qa_brief(facts, "claude-cloud")
        with _telemetry_receiver() as (url, hits):
            run = _checkout(brief, clone, tmp_path, env, url, shell, worktree=f"wt-{kind}")
        assert run.returncode == 0, run.stdout + run.stderr
        assert [hit.name for hit in hits] == ["checkout-start.json", "checkout.json", "checks.json"]
        assert _checks(hits) == {
            "schema": 1, "run_id": facts.run_id, "lane": 1, "attempt": 1,
            "commit": head if kind == "head" else base, "phase": "checks", "outcome": "ok",
            "tools": "111", "files": "1", "deps": "present", "setting": "unknown",
        }
        assert not (tmp_path / "swarm/worker-1/result.json").exists()
    _no_tool_ran(tmp_path)


DISTINCT = {
    "tool-missing": ({"missing": "npx"}, {}, NPM, {"outcome": "blocked", "tools": "110", "files": "1",
                                                   "deps": "present"}),
    "tool-not-executable": ({"broken": "npm"}, {}, NPM, {"outcome": "blocked", "tools": "101", "files": "1",
                                                          "deps": "present"}),
    "file-missing": ({}, {"package": "none"}, NPM, {"outcome": "blocked", "tools": "111", "files": "0",
                                                    "deps": "present"}),
    "file-escaping": ({}, {"package": "escaping"}, NPM, {"outcome": "blocked", "tools": "111", "files": "0",
                                                         "deps": "present"}),
    "cold-worktree": ({}, {"deps": "none"}, NPM, {"outcome": "ok", "tools": "111", "files": "1",
                                                  "deps": "absent"}),
    "node-modules-escaping": ({}, {"deps": "escaping"}, NPM, {"outcome": "ok", "tools": "111", "files": "1",
                                                              "deps": "absent"}),
    "package-undeclared": ({}, {}, QaLanePrerequisites(NPM.executables, ("scripts/qa/boot-lane.sh",)),
                           {"outcome": "ok", "tools": "111", "files": "1", "deps": "unchecked"}),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", sorted(DISTINCT))
def test_tool_failure_file_failure_and_cold_worktree_are_distinct(tmp_path: Path, shell: str, case: str) -> None:
    tools, project, required, expected = DISTINCT[case]
    env = _tools(tmp_path, **tools)
    clone, _, head = _repo(tmp_path, _npm_project(**project))
    brief = render_qa_brief(_with_checks(_facts(head, required)), "cursor-cloud")
    with _telemetry_receiver() as (url, hits):
        run = _checkout(brief, clone, tmp_path, env, url, shell)
    assert {key: _checks(hits)[key] for key in expected} == expected
    blocked = expected["outcome"] == "blocked"
    assert (run.returncode != 0) == blocked
    assert run.stdout.startswith("Missing prerequisites: ") == blocked
    assert (tmp_path / "swarm/worker-1/result.json").exists() == blocked
    _no_tool_ran(tmp_path)


_STALLING_CURL = """#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    file=@*checkout.json) touch "$STALLED"; exec sleep 30 ;;
    file=@*) echo "${arg##*/}" >> "$POSTED"; printf 204; exit 0 ;;
  esac
done
exit 2
"""


def test_interrupted_check_leaves_checkout_without_checks_receipt(tmp_path: Path) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    env = _tools(tmp_path)
    (tmp_path / "bin/curl").write_text(_STALLING_CURL)
    (tmp_path / "bin/curl").chmod(0o755)
    stalled, posted = tmp_path / "stalled", tmp_path / "posted"
    env.update(STALLED=str(stalled), POSTED=str(posted))
    brief = render_qa_brief(_with_checks(_facts(head, NPM)), "claude-cloud")
    block = brief_block(brief, "Exact commit")
    for old, new in {WORKTREE: tmp_path / "wt", SWARM: tmp_path / "swarm"}.items():
        block = block.replace(old, str(new))
    proc = subprocess.Popen(["sh", "-c", block], cwd=clone, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 15
        while not stalled.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    startup = tmp_path / "swarm/startup-1"
    assert sorted(p.name for p in startup.iterdir()) == ["checkout-start.json", "checkout.json"]
    assert posted.read_text().split() == ["checkout-start.json"]
    assert not (tmp_path / "swarm/worker-1/result.json").exists()


def test_checkout_block_never_installs(tmp_path: Path) -> None:
    clone, _, head = _repo(tmp_path, _npm_project(deps="none"))
    env = _tools(tmp_path)
    brief = render_qa_brief(_with_checks(_facts(head, NPM)), "claude-cloud")
    block = brief_block(brief, "Exact commit")
    assert not any(word in block for word in ("npm install", "npm ci", "pnpm", "yarn", "pip"))
    with _telemetry_receiver() as (url, hits):
        run = _checkout(brief, clone, tmp_path, env, url, "bash-errexit-pipefail")
    assert run.returncode == 0, run.stderr
    assert _checks(hits)["deps"] == "absent"
    assert not (tmp_path / "wt/node_modules").exists()
    _no_tool_ran(tmp_path)


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_nonparticipating_lane_brief_and_links_unchanged(case: str) -> None:
    facts = QA_CASES[case]
    assert render_qa_brief(facts, "cursor-cloud") == render_qa_snapshot(case)
    for heartbeat in (False, True):
        plain = _with_checks(facts, checks=False, heartbeat=heartbeat)
        assert "checks.json" not in render_qa_brief(plain, "claude-cloud")
        with pytest.raises(BriefError, match="declares prerequisites"):
            render_qa_brief(_with_checks(facts, heartbeat=heartbeat), "claude-cloud")

    def sign(**flags: bool) -> tuple[object, list]:
        storage = FakeStorage()
        return links_for_lane("run-1", 1, [], 600, storage=storage, repo="acme/widgets", **flags), storage.signed

    assert sign() == sign(include_checks=True) == sign(include_startup=False, include_checks=True)
    assert sign(include_startup=True) == sign(include_startup=True, include_checks=False)
    assert CHECKS_PHASE not in STARTUP_PHASES and CHECKS_PHASE not in UPLOAD_TARGETS

    declared = _with_checks(_facts("a" * 40, NPM), heartbeat=True)
    assert "checks.json" in render_qa_brief(declared, "claude-cloud")
    fallback = replace(declared, links=replace(declared.links, heartbeat=None, startup=()))
    assert "checks.json" not in render_qa_brief(fallback, "claude-cloud")


@pytest.mark.parametrize("runner", RUNNERS)
def test_declared_failure_still_blocked_handover(tmp_path: Path, runner: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    facts = _facts(head, NPM)
    outputs = []
    for checks in (False, True):
        root = tmp_path / f"checks-{checks}"
        root.mkdir()
        env = _tools(root, missing="npx")
        participating = _with_checks(facts, checks=checks)
        brief = render_qa_brief(participating, runner)
        with _telemetry_receiver({"checks.json": (503, 0)}) as (url, hits):
            run = _checkout(brief, clone, root, env, url)
        assert [(h.name, h.status) for h in hits][-1] == (("checks.json", 503) if checks else ("checkout.json", 204))
        outputs.append((run.stdout, (root / "swarm/worker-1/result.json").read_bytes()))
        _assert_blocked_handover(brief, participating, run, "npx", root, runner)
    assert outputs[0] == outputs[1]


def test_checks_post_uses_existing_time_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = _with_checks(_facts("a" * 40, NPM), heartbeat=True)
    block = brief_block(render_qa_brief(facts, "claude-cloud"), "Exact commit")
    (line,) = [line for line in block.splitlines() if "checks.json" in line]
    assert f"--connect-timeout {STARTUP_CONNECT_TIMEOUT} --max-time {STARTUP_MAX_TIME} " in line
    assert line.endswith(" || true") and "python3 -I -S" not in line
    assert (STARTUP_CONNECT_TIMEOUT, STARTUP_MAX_TIME) == (5, 10)

    storage = FakeStorage()
    links = links_for_lane("run-1", 1, [], 600, storage=storage, repo="acme/widgets",
                           include_startup=True, include_checks=True)
    assert [s.phase for s in links.startup] == [*STARTUP_PHASES, CHECKS_PHASE]
    checks = links.startup[-1].link
    assert checks.key == "qa/widgets/run-1/lane-1/live/startup/checks.json"
    assert (checks.max_bytes, checks.expires_s) == (STARTUP_RECEIPT_CAP, 600 + UPLOAD_LAUNCH_ALLOWANCE)

    monkeypatch.setattr(qa_brief, "STARTUP_RECEIPT_CAP", 200)
    with pytest.raises(BriefError, match="checks receipt is over"):
        render_qa_brief(facts, "claude-cloud")
