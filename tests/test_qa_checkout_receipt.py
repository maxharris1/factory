from __future__ import annotations

import dataclasses
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib import qa_cloud, qa_lane_diagnosis, qa_lane_progress
from lib.brief import BriefError, render_qa_brief
from lib.brief import qa as qa_brief
from lib.brief.qa import STARTUP_CONNECT_TIMEOUT, STARTUP_MAX_TIME, WORKTREE, LaneFacts
from lib.factory_md import QaLane, QaLanePrerequisites, QaRunner
from lib.qa_cloud import LOCAL_DOCKER_RUNNER, LaneRow
from lib.qa_lane_progress import (
    CHECKS_DEPS,
    CHECKS_KEYS,
    CHECKS_MAX_ITEMS,
    CHECKS_OUTCOMES,
    CHECKS_RECEIPT_KEYS,
    CHECKS_SETTINGS,
    CHECKS_STATES,
    SERIALIZED_KEYS,
    Attempt,
    CheckoutChecks,
    LaneProgress,
    Milestone,
    ProgressRecorder,
    diagnose,
    last_evidence_at,
    observe_checks,
    parse_observer_field,
    start_class,
    startup_evidence,
)
from lib.qa_storage import (
    CHECKS_PHASE, STARTUP_PHASES, STARTUP_RECEIPT_CAP, UPLOAD_LAUNCH_ALLOWANCE, UPLOAD_TARGETS, StartupLink,
    links_for_lane,
)
from tests.qa_support import STORE, FakeStorage
from tests.regenerate_brief_snapshots import QA_CASES, QA_FACTS, UPLOADS, render_qa_snapshot, upload_link
from tests.test_qa_brief import (
    GIT_ENV, RUNNERS, _git, _telemetry_receiver, bind_clone, brief_block, run_script, unused_base_url,
)
from tests.test_qa_cloud import (
    REPO, Lab, _crash_after_launch, _first_live_key, _heartbeat_record, _observation, _poll_at, _private_poll,
    _private_signed_lab, _restart, _restart_with_longer_boot, _saved_startup, _sweep_startup_run,
    replay_root,
)
from tests.test_qa_prerequisite_readiness import SHELLS, SWARM, _assert_blocked_handover, _facts, _tool

__all__ = ["replay_root", "unused_base_url"]

NPM = QaLanePrerequisites(("node", "npm", "npx"), ("package.json",))
_UTILITIES = ("bash", "curl", "git", "grep", "mkdir", "sh", "sleep", "touch")
_HEARTBEAT = upload_link("live/heartbeat/attempt-1.txt")


def _repo(
    tmp_path: Path, build: Callable[[Path], None], *, repo: str = QA_FACTS.repo,
) -> tuple[Path, str, str]:
    clone = tmp_path / "clone"
    _git("init", "-b", "main", clone, cwd=tmp_path)
    build(clone)
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "base", cwd=clone)
    base = _git("rev-parse", "HEAD", cwd=clone)
    (clone / "README.md").write_text("head\n")
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "head", cwd=clone)
    bind_clone(clone, repo)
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
    return {**GIT_ENV, "HOME": str(tmp_path), "PATH": f"{tools}:{utilities}", "CDPATH": str(tmp_path)}


def _checkout(brief: str, clone: Path, tmp_path: Path, env: dict[str, str], url: str, shell: str = "sh",
              worktree: str = "wt", xtrace: bool = False, swarm: str = SWARM,
              uploads: str = UPLOADS) -> subprocess.CompletedProcess[str]:
    name, errexit, pipefail = SHELLS[shell]
    paths = {WORKTREE: tmp_path / worktree, swarm: tmp_path / "swarm", uploads: url}
    return run_script(brief_block(brief, "Exact commit"), clone, paths, env=env, shell=name, errexit=errexit,
                      pipefail=pipefail, timeout=15, xtrace=xtrace)


def _checks(hits: list) -> dict[str, object]:
    (body,) = [hit.body for hit in hits if hit.name == "checks.json"]
    assert len(body) <= STARTUP_RECEIPT_CAP
    return json.loads(body)


def _no_tool_ran(tmp_path: Path) -> None:
    assert not list(tmp_path.rglob("*.ran"))


LAB_SWARM = "/tmp/swarm-833"


def _set_lane(lab: Lab, lane: QaLane) -> None:
    base = lab.run.thread.base
    lab.run.thread.base = replace(base, factory=replace(base.factory, qa=replace(base.factory.qa, lane=lane)))


def _declaring(lab: Lab, prerequisites: QaLanePrerequisites = NPM) -> Lab:
    _set_lane(lab, replace(lab.run.thread.base.factory.qa.lane, prerequisites=prerequisites))
    return lab


def _launch(lab: Lab, runner: str, **job: Any) -> LaneRow:
    lab.enqueue(ids=1, runner=runner, **job)
    lab.silent.add((0, 1))
    lab.tick()
    [row] = lab.worker._lanes(f"run-784-{runner}")
    return row


def _stall(lab: Lab, row: LaneRow) -> str:
    lab.worker._log_stall(row)
    assert "stalled at" in lab.logs[-1]
    return lab.logs[-1]


def _stored_progress(lab: Lab) -> dict[str, Any]:
    [path] = (lab.run.queue.path.parent / "qa-progress").glob("*.json")
    return _raw(path)


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("shell", SHELLS)
def test_npm_lane_records_three_tools_boot_file_and_dependencies(
    tmp_path: Path, runner: str, shell: str, unused_base_url: str,
) -> None:
    clone, base, head = _repo(tmp_path, _npm_project())
    env = _tools(tmp_path)
    for kind in ("head", "base-check", "regression"):
        facts = _with_checks(_facts(head, NPM, base_commit=base, kind=kind, base_url=unused_base_url))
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
def test_tool_failure_file_failure_and_cold_worktree_are_distinct(
    tmp_path: Path, shell: str, case: str, unused_base_url: str,
) -> None:
    tools, project, required, expected = DISTINCT[case]
    env = _tools(tmp_path, **tools)
    clone, _, head = _repo(tmp_path, _npm_project(**project))
    brief = render_qa_brief(_with_checks(_facts(head, required, base_url=unused_base_url)), "cursor-cloud")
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


def test_interrupted_check_leaves_checkout_without_checks_receipt(tmp_path: Path, unused_base_url: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    env = _tools(tmp_path)
    (tmp_path / "bin/curl").write_text(_STALLING_CURL)
    (tmp_path / "bin/curl").chmod(0o755)
    stalled, posted = tmp_path / "stalled", tmp_path / "posted"
    env.update(STALLED=str(stalled), POSTED=str(posted))
    brief = render_qa_brief(_with_checks(_facts(head, NPM, base_url=unused_base_url)), "claude-cloud")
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


def test_checkout_block_never_installs(tmp_path: Path, unused_base_url: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project(deps="none"))
    env = _tools(tmp_path)
    brief = render_qa_brief(_with_checks(_facts(head, NPM, base_url=unused_base_url)), "claude-cloud")
    block = brief_block(brief, "Exact commit")
    assert not any(word in block for word in ("npm install", "npm ci", "pnpm", "yarn", "pip"))
    with _telemetry_receiver() as (url, hits):
        run = _checkout(brief, clone, tmp_path, env, url, "bash-errexit-pipefail")
    assert run.returncode == 0, run.stderr
    assert _checks(hits)["deps"] == "absent"
    assert not (tmp_path / "wt/node_modules").exists()
    _no_tool_ran(tmp_path)


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_nonparticipating_lane_brief_and_links_unchanged(case: str, unused_base_url: str) -> None:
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

    declared = _with_checks(_facts("a" * 40, NPM, base_url=unused_base_url), heartbeat=True)
    assert "checks.json" in render_qa_brief(declared, "claude-cloud")
    fallback = replace(declared, links=replace(declared.links, heartbeat=None, startup=()))
    assert "checks.json" not in render_qa_brief(fallback, "claude-cloud")


@pytest.mark.parametrize("runner", RUNNERS)
def test_nonparticipating_lane_brief_and_links_unchanged_through_worker(tmp_path: Path, runner: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    row = _launch(lab, runner)
    assert not [key for _, key, _ in lab.storage.signed if key.endswith("/checks.json")]
    assert "checks.json" not in lab.launched()[0].brief
    before = _stored_progress(lab)
    assert set(before) == SERIALIZED_KEYS | {"startup_offer"}
    assert " checks=not-offered evidence=" in _stall(lab, row)
    assert _stored_progress(lab) == before

    _restart(lab)
    lab.logs.clear()
    _poll_at(lab, row.started_at + 300)
    [stall] = [line for line in lab.logs if "stalled at" in line]
    assert " checks=not-offered evidence=" in stall
    assert "checks" not in _stored_progress(lab)


def test_nonparticipating_lane_brief_and_links_unchanged_on_local_docker(tmp_path: Path) -> None:
    lab = _declaring(Lab(tmp_path, lanes=1))
    row = _launch(lab, "claude-cloud")
    plan = lab.worker._plans[row.run_id]
    local = replace(plan, qa=replace(plan.qa, runners=(QaRunner(LOCAL_DOCKER_RUNNER, "full-stack"),)))
    lab.storage.signed.clear()
    _, links, _ = lab.worker._lane(local, replace(row, runner=LOCAL_DOCKER_RUNNER), LOCAL_DOCKER_RUNNER)
    assert links.startup == ()
    assert not [key for _, key, _ in lab.storage.signed if "/startup/" in key]


def test_startup_size_fallback_marks_checks_not_offered(tmp_path: Path, replay_root: Path) -> None:
    def launch(name: str, pad: str) -> tuple[Lab, LaneRow, str]:
        lab = _declaring(_private_signed_lab(tmp_path / name, replay_root))
        row = _launch(lab, "claude-cloud", pad=pad)
        [lane] = lab.launched()
        return lab, row, lane.brief

    def shape(brief: str) -> tuple[bool, bool, bool]:
        phases = {phase for phase in STARTUP_PHASES if f"/live/startup/{phase}.json" in brief}
        assert phases in (set(), set(STARTUP_PHASES))
        return "/live/startup/checks.json" in brief, "qa-heartbeat 1" in brief, bool(phases)

    lab, row, brief = launch("full", "")
    assert shape(brief) == (True, True, True)
    assert "checks" not in _stored_progress(lab)
    assert " checks=unknown evidence=" in _stall(lab, row)

    _, row, at_cap = launch("at-cap", "x" * (131071 - len(brief.encode())))
    assert len(at_cap.encode()) == 131071 and shape(at_cap) == (True, True, True)

    steps = (
        ("no-checks", (False, True, True), "requested", "requested"),
        ("no-heartbeat", (False, False, True), "omitted:brief-size", "requested"),
        ("no-startup", (False, False, False), "omitted:brief-size", "omitted:argument-cap"),
    )
    unpadded = len(brief.encode())
    for name, expected, heartbeat, startup in steps:
        pad = "x" * (131072 - unpadded)
        lab, row, brief = launch(name, pad)
        unpadded = len(brief.encode()) - len(pad)
        assert shape(brief) == expected, name
        assert _heartbeat_record(lab, row).offer == heartbeat
        saved = _saved_startup(lab, row)
        assert (saved.startup_offer, saved.checks, saved.checks_receipt) == (startup, "not-offered", None)
        assert _stored_progress(lab)["checks"] == "not-offered"
        assert any("omitted by design (argument-cap)" in line for line in lab.logs) == (name == "no-startup")
        evidence = "omitted" if name == "no-startup" else "unknown"
        suffix = f" checks=not-offered evidence={evidence} startup={startup}"
        assert _stall(lab, row).endswith(suffix)
        _restart(lab)
        assert _stall(lab, row).endswith(suffix)


def test_adopted_lane_never_claims_checks_not_offered(tmp_path: Path, replay_root: Path) -> None:
    probe = _declaring(_private_signed_lab(tmp_path / "probe", replay_root))
    _launch(probe, "claude-cloud")
    [lane] = probe.launched()
    lab = _declaring(_private_signed_lab(tmp_path / "run", replay_root))
    lab.enqueue(ids=1, pad="x" * (131071 - len(lane.brief.encode())))
    lab.silent.add((0, 1))
    _crash_after_launch(lab)
    [original] = lab.launched()
    assert "/live/startup/checks.json" in original.brief
    _restart_with_longer_boot(lab)
    lab.tick()
    assert lab.launched() == [original]
    [row] = lab.worker._lanes("run-784-claude-cloud")
    assert "checks" not in _stored_progress(lab)
    assert " checks=unknown evidence=" in _stall(lab, row)


def test_stall_line_prints_a_recorded_receipt_in_fixed_words(tmp_path: Path) -> None:
    lab = _declaring(Lab(tmp_path, lanes=1))
    row = _launch(lab, "claude-cloud")
    receipt = CheckoutChecks(outcome="blocked", tools="110", files="1", deps="absent", setting="unknown")
    lab.worker._progress(row, checks="recorded", checks_receipt=receipt)
    assert (" checks=recorded outcome=blocked tools=110 files=1 deps=absent setting=unknown evidence="
            in _stall(lab, row))


def _checks_bytes(row: LaneRow, **changes: object) -> bytes:
    return json.dumps({
        "schema": 1, "run_id": row.run_id, "lane": row.lane_no, "attempt": row.attempt,
        "commit": row.commit, "phase": "checks", "outcome": "ok", "tools": "111",
        "files": "1", "deps": "present", "setting": "unknown", **changes,
    }).encode()


def test_wrong_attempt_commit_or_base_receipt_is_malformed(tmp_path: Path) -> None:
    row = _launch(_declaring(Lab(tmp_path, lanes=1)), "claude-cloud")
    base = replace(row, kind="base-check", commit=row.base_commit)
    parse = qa_cloud._checks_receipt
    good = _checks_bytes(row)
    assert parse(good.ljust(STARTUP_RECEIPT_CAP), row, NPM) == CheckoutChecks("ok", "111", "1", "present", "unknown")
    assert parse(_checks_bytes(base, outcome="blocked", tools="101"), base, NPM) == (
        CheckoutChecks("blocked", "101", "1", "present", "unknown")
    )
    assert parse(_checks_bytes(row, files="0", outcome="blocked"), row, NPM)
    assert parse(_checks_bytes(row, deps="absent"), row, NPM)
    tools_only = QaLanePrerequisites(NPM.executables)
    assert parse(_checks_bytes(row, files="", deps="unchecked"), row, tools_only)
    assert parse(_checks_bytes(row, files=""), row, tools_only) is None
    assert parse(_checks_bytes(row, tools="", files="", deps="unchecked"), row, QaLanePrerequisites()) is None
    assert parse(good, base, NPM) is None
    assert parse(_checks_bytes(base), row, NPM) is None
    for field, value in (
        ("schema", 2), ("schema", True), ("run_id", "another"), ("lane", 2), ("lane", True),
        ("attempt", 2), ("attempt", True), ("commit", "wrong"), ("phase", "checkout"), ("outcome", "blocked"),
        ("tools", "11"), ("tools", "110"), ("tools", "112"), ("files", "11"), ("files", "0"),
        ("deps", "unchecked"), ("setting", True), ("setting", "invalid"), ("setting", "true"),
        ("setting", "false"), ("extra", "ignored"),
    ):
        assert parse(_checks_bytes(row, **{field: value}), row, NPM) is None, field
    for bad in (
        b"{", b"\xff", good.ljust(STARTUP_RECEIPT_CAP + 1), good.replace(b', "setting": "unknown"', b""),
        b'{"schema": 1, ' + good[1:], good.replace(b'"files"', b'"tools"'),
    ):
        assert parse(bad, row, NPM) is None


@pytest.mark.parametrize("runner", RUNNERS)
def test_poll_records_checks_state_transitions(
    tmp_path: Path, replay_root: Path, runner: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _declaring(_private_signed_lab(tmp_path, replay_root, runner))
    row = _launch(lab, runner)
    key = _first_live_key(runner, "startup/checks.json")
    fetch = lab.storage.fetch

    def fail_checks(name: str, dest: Path, cap: int) -> bool:
        if name == key:
            lab.storage.fail.append(RuntimeError("unavailable"))
        return fetch(name, dest, cap)

    def poll(expected: str, *, fetched: bool = True, unavailable: bool = False) -> None:
        monkeypatch.setattr(lab.storage, "fetch", fail_checks if unavailable else fetch)
        lab.storage.fetched.clear()
        _private_poll(lab, lab.run.now[0] + 10)
        assert [k for k in lab.storage.fetched if k.endswith("/checks.json")] == ([key] if fetched else [])
        saved = _saved_startup(lab, row)
        assert saved.checks == expected and saved.observer == "available"
        assert set(_observation(lab, row).counts) == {"listed-empty"}

    assert _saved_startup(lab, row).checks == "unknown"
    poll("absent")
    poll("unavailable", unavailable=True)
    poll("absent")
    lab.storage.objects[key] = _checks_bytes(row).ljust(STARTUP_RECEIPT_CAP + 1)
    poll("malformed")
    del lab.storage.objects[key]
    poll("malformed")
    poll("malformed", unavailable=True)
    lab.storage.objects[key] = _checks_bytes(row, attempt=2)
    poll("malformed")
    lab.storage.objects[key] = _checks_bytes(row)
    poll("recorded")
    lab.storage.objects[key] = _checks_bytes(row, deps="absent")
    poll("recorded", fetched=False)
    assert _saved_startup(lab, row).checks_receipt == CheckoutChecks("ok", "111", "1", "present", "unknown")


def test_poll_records_checks_state_transitions_during_close(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _declaring(_private_signed_lab(tmp_path, replay_root))
    row = _launch(lab, "claude-cloud")
    key = _first_live_key(row.runner, "startup/checks.json")
    lab.storage.objects[key] = _checks_bytes(row)
    fetch = lab.storage.fetch
    reading, resume = threading.Event(), threading.Event()

    def pause(name: str, dest: Path, cap: int) -> bool:
        if name == key:
            reading.set()
            assert resume.wait(5)
        return fetch(name, dest, cap)

    monkeypatch.setattr(lab.storage, "fetch", pause)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(_private_poll, lab, lab.run.now[0])
        try:
            assert reading.wait(5)
            with lab.worker._closing_lock:
                lab.worker._closing[row.lane_id] = lab.run.now[0]
        finally:
            resume.set()
        pending.result()
    assert _saved_startup(lab, row).checks == "unknown"
    repo = lab.worker._plans[row.run_id].repo
    lab.worker._read_checks(row, repo)
    del lab.worker._closing[row.lane_id]
    _poll_at(lab, row.started_at + 300)
    assert lab.worker._lanes(row.run_id)[0].finished_at is not None
    assert lab.storage.fetched.count(key) == 2
    assert _saved_startup(lab, row).checks == "recorded"
    lab.worker._read_checks(row, repo)
    assert lab.storage.fetched.count(key) == 2


RECORDED = "recorded outcome=ok tools=111 files=1 deps=present setting=unknown"


def _hang_checks(monkeypatch: pytest.MonkeyPatch, lab: Lab, key: str) -> threading.Event:
    release, fetch = threading.Event(), lab.storage.fetch

    def hang(name: str, dest: Path, cap: int) -> bool:
        found = fetch(name, dest, cap)
        if name == key:
            release.wait(10)
        return found

    monkeypatch.setattr(lab.storage, "fetch", hang)
    return release


def _refuse_checks(monkeypatch: pytest.MonkeyPatch, lab: Lab, key: str, error: str = "offline") -> None:
    fetch = lab.storage.fetch

    def refuse(name: str, dest: Path, cap: int) -> bool:
        if name == key:
            lab.storage.fetched.append(name)
            raise RuntimeError(error)
        return fetch(name, dest, cap)

    monkeypatch.setattr(lab.storage, "fetch", refuse)


def _time_out(lab: Lab, row: LaneRow) -> str:
    before = len(lab.logs)
    _poll_at(lab, row.started_at + 300)
    [closed] = [lane for lane in lab.worker._lanes(row.run_id) if lane.attempt == row.attempt]
    assert (closed.state, closed.reason) == ("timed-out", "no-result-in-time")
    [line] = [line for line in lab.logs[before:] if f"attempt {row.attempt}: stalled at" in line]
    return line


def _checks_token(line: str) -> str:
    [token] = re.findall(r" checks=(.*?) evidence=", line)
    return token


def test_bound_receipt_survives_sweep_and_worker_restart(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = CheckoutChecks("ok", "111", "1", "present", "unknown")
    for name, attempt, state, receipt, token in (
        ("bound", 1, "recorded", good, RECORDED), ("unbound", 2, "malformed", None, "malformed"),
    ):
        lab = _declaring(_private_signed_lab(tmp_path / name, replay_root))
        row = _launch(lab, "claude-cloud")
        _private_poll(lab, row.started_at + 100)
        assert _saved_startup(lab, row).checks == "absent"
        lab.storage.objects[_first_live_key(row.runner, "startup/checks.json")] = _checks_bytes(row, attempt=attempt)
        assert _checks_token(_time_out(lab, row)) == token
        saved = _saved_startup(lab, row)
        assert (saved.checks, saved.checks_receipt) == (state, receipt)

        _sweep_startup_run(lab, row)

        def unread(*_: object) -> Any:
            pytest.fail("a closed lane read storage again")

        for read in ("list_keys", "list_objects", "fetch"):
            monkeypatch.setattr(lab.storage, read, unread)
        _restart(lab)
        lab.worker.stream_activity()
        assert _checks_token(_stall(lab, row)) == token
        reloaded = _saved_startup(lab, row)
        assert (reloaded.checks, reloaded.checks_receipt) == (state, receipt)
        recorder = lab.worker.progress
        assert isinstance(recorder, ProgressRecorder)
        assert recorder.retention(reloaded.attempt) == "complete"


@pytest.mark.parametrize("read", ["poll", "final"])
@pytest.mark.parametrize("setting", ["true", "false"])
def test_setting_claim_without_trusted_check_is_malformed(
    tmp_path: Path, replay_root: Path, setting: str, read: str,
) -> None:
    lab = _declaring(_private_signed_lab(tmp_path, replay_root))
    row = _launch(lab, "claude-cloud")
    key = _first_live_key(row.runner, "startup/checks.json")
    lab.storage.objects[key] = _checks_bytes(row, setting=setting)
    if read == "poll":
        _private_poll(lab, row.started_at + 100)
        assert _saved_startup(lab, row).checks == "malformed"
        del lab.storage.objects[key]
    assert _checks_token(_time_out(lab, row)) == "malformed"
    saved = _saved_startup(lab, row)
    assert (saved.checks, saved.checks_receipt) == ("malformed", None)


@pytest.mark.parametrize("stopped", ["checks-save", "final-marker"])
def test_receipt_survives_worker_stop_during_final_writes(
    tmp_path: Path, replay_root: Path, stopped: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _declaring(_private_signed_lab(tmp_path, replay_root))
    row = _launch(lab, "claude-cloud")
    _private_poll(lab, row.started_at + 100)
    assert _saved_startup(lab, row).checks == "absent"
    lab.storage.objects[_first_live_key(row.runner, "startup/checks.json")] = _checks_bytes(row)

    def stop(*_: object) -> None:
        raise SystemExit

    if stopped == "checks-save":
        monkeypatch.setattr(lab.worker, "_save_checks", stop)
    else:
        monkeypatch.setattr(lab.worker.progress, "record_final", stop)
    with pytest.raises(SystemExit):
        _poll_at(lab, row.started_at + 300)
    assert _observation(lab, row).final is None
    assert _saved_startup(lab, row).checks == ("absent" if stopped == "checks-save" else "recorded")

    _restart(lab)
    assert _checks_token(_time_out(lab, row)) == RECORDED
    assert _observation(lab, row).final is not None
    _sweep_startup_run(lab, row)
    _restart(lab)
    assert _checks_token(_stall(lab, row)) == RECORDED


@pytest.mark.parametrize("late", [True, False])
def test_final_checks_read_is_judged_by_when_it_finished(
    tmp_path: Path, replay_root: Path, late: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _declaring(_private_signed_lab(tmp_path, replay_root))
    row = _launch(lab, "claude-cloud")
    key = _first_live_key(row.runner, "startup/checks.json")
    lab.storage.objects[key] = _checks_bytes(row)
    fetch, record = lab.storage.fetch, lab.worker._record_milestones
    past_limit = qa_cloud.TELEMETRY_FINISH_TIMEOUT + 0.05

    def slow_fetch(name: str, dest: Path, cap: int) -> bool:
        if name == key and late:
            time.sleep(past_limit)
        return fetch(name, dest, cap)

    def slow_record(*args: Any, **kwargs: Any) -> None:
        time.sleep(past_limit + 0.2)
        record(*args, **kwargs)

    monkeypatch.setattr(lab.storage, "fetch", slow_fetch)
    monkeypatch.setattr(lab.worker, "_record_milestones", slow_record)
    state = "unavailable" if late else "recorded"
    assert _checks_token(_time_out(lab, row)) == (RECORDED if state == "recorded" else state)
    assert _saved_startup(lab, row).checks == state
    assert key in lab.storage.fetched


def test_absent_malformed_unavailable_not_offered_distinct_on_timeout(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens: dict[str, str] = {}
    sized = _declaring(_private_signed_lab(tmp_path / "size", replay_root))
    _launch(sized, "claude-cloud")
    [lane] = sized.launched()
    unpadded = len(lane.brief.encode())
    for case, state in (
        ("no-object", "absent"), ("wrong-attempt", "malformed"), ("oversize", "malformed"),
        ("fetch-error", "unavailable"), ("no-thread", "unavailable"), ("hanging", "unavailable"),
        ("link-dropped", "not-offered"), ("valid", "recorded"),
    ):
        lab = _declaring(_private_signed_lab(tmp_path / case, replay_root))
        row = _launch(lab, "claude-cloud", pad="x" * (131072 - unpadded) if case == "link-dropped" else "")
        key = _first_live_key(row.runner, "startup/checks.json")
        body = {"wrong-attempt": _checks_bytes(row, attempt=2), "valid": _checks_bytes(row),
                "oversize": _checks_bytes(row).ljust(STARTUP_RECEIPT_CAP + 1), "hanging": _checks_bytes(row),
                "no-thread": _checks_bytes(row)}
        if case in body:
            lab.storage.objects[key] = body[case]
        with monkeypatch.context() as patch:
            release = threading.Event()
            if case == "fetch-error":
                _refuse_checks(patch, lab, key)
            elif case == "hanging":
                patch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
                release = _hang_checks(patch, lab, key)
            elif case == "no-thread":
                def refuse(_: threading.Thread) -> None:
                    raise RuntimeError("can't start new thread")

                patch.setattr(threading.Thread, "start", refuse)
            started = time.monotonic()
            try:
                line = _time_out(lab, row)
            finally:
                elapsed = time.monotonic() - started
                release.set()
        if case == "hanging":
            assert elapsed < 1
        assert (key in lab.storage.fetched) == (case not in ("no-thread", "link-dropped")), case
        tokens[case] = _checks_token(line)
        assert tokens[case] == (RECORDED if state == "recorded" else state), case
        assert _saved_startup(lab, row).checks == state, case
        _restart(lab)
        assert _checks_token(_stall(lab, row)) == tokens[case], case
    assert len({token.split()[0] for token in tokens.values()}) == 5


@pytest.mark.parametrize("runner", RUNNERS)
def test_unavailable_checks_never_advance_stage_or_claim_boot(
    tmp_path: Path, replay_root: Path, runner: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timed_out(case: str) -> tuple:
        lab = _private_signed_lab(tmp_path / case, replay_root, runner)
        if case != "control":
            _declaring(lab)
        row = _launch(lab, runner)
        key = _first_live_key(runner, "startup/checks.json")
        if case == "malformed":
            lab.storage.objects[key] = _checks_bytes(row, attempt=2)
        with monkeypatch.context() as patch:
            release = threading.Event()
            if case == "unavailable":
                _refuse_checks(patch, lab, key)
            elif case == "hanging":
                release = _hang_checks(patch, lab, key)
            try:
                line = _time_out(lab, row)
            finally:
                release.set()
        state = {"control": "unknown", "hanging": "unavailable"}.get(case, case)
        saved, observation = _saved_startup(lab, row), _observation(lab, row)
        assert (saved.checks, saved.checks_receipt) == (state, None)
        assert _checks_token(line) == ("not-offered" if case == "control" else state)
        assert (key in lab.storage.fetched) == (case != "control")
        assert observation.final is not None
        assert saved.reached is None or saved.reached < Milestone.BOOT_STARTED
        return (lab.lanes(), diagnose(saved).stage, start_class(saved), startup_evidence(saved, observation),
                saved.observer, saved.reached, saved.observed, saved.provider, observation.final.outcome,
                re.sub(r" checks=.*? evidence=", " evidence=", line))

    control = timed_out("control")
    for case in ("absent", "malformed", "unavailable", "hanging"):
        assert timed_out(case) == control, case


@pytest.mark.parametrize("runner", RUNNERS)
def test_poll_checks_read_changes_no_other_progress_fact(tmp_path: Path, replay_root: Path, runner: str) -> None:
    plain = _private_signed_lab(tmp_path / "plain", replay_root, runner)
    _launch(plain, runner)
    _private_poll(plain, plain.run.now[0])
    assert not any(k.endswith("/checks.json") for k in plain.storage.fetched)

    lab = _declaring(_private_signed_lab(tmp_path / "declared", replay_root, runner))
    row = _launch(lab, runner)
    key = _first_live_key(runner, "startup/checks.json")
    worker = lab.worker
    plan = worker._plans.pop(row.run_id)
    worker._read_checks(row, plan.repo)
    worker._plans[row.run_id] = plan
    worker._read_checks(replace(row, runner=LOCAL_DOCKER_RUNNER), plan.repo)
    recorder = worker.progress
    assert isinstance(recorder, ProgressRecorder)
    initial = _saved_startup(lab, row)
    for skipped in (replace(initial, checks="not-offered"), replace(initial, startup_offer="omitted:argument-cap"),
                    replace(initial, startup_offer="not-offered")):
        recorder.save(skipped)
        worker._read_checks(row, plan.repo)
    assert not any(k.endswith("/checks.json") for k in lab.storage.fetched)
    recorder.save(LaneProgress(initial.attempt))
    worker._read_checks(row, plan.repo)
    assert key in lab.storage.fetched and _saved_startup(lab, row).checks == "unknown"

    def facts() -> tuple:
        saved = _saved_startup(lab, row)
        raw = {k: v for k, v in _stored_progress(lab).items() if k not in CHECKS_KEYS}
        return (raw, _observation(lab, row), diagnose(saved), start_class(saved), last_evidence_at(saved),
                startup_evidence(saved))

    recorder.save(LaneProgress(
        initial.attempt, startup_offer="requested", heartbeat_at=row.started_at, activity_observable=False,
        uploads={"checkout": qa_lane_progress.Upload(row.started_at, "ok")},
    ))
    before = facts()
    for expected in ("absent", "unavailable", "malformed", "recorded"):
        if expected == "unavailable":
            lab.storage.fail.append(RuntimeError("offline"))
        elif expected == "malformed":
            lab.storage.objects[key] = b"{}"
        elif expected == "recorded":
            lab.storage.objects[key] = _checks_bytes(row)
        worker._read_checks(row, plan.repo)
        assert _saved_startup(lab, row).checks == expected
        assert facts() == before


@pytest.mark.parametrize("runner", RUNNERS)
def test_healthy_npm_lane_boots(tmp_path: Path, runner: str, unused_base_url: str) -> None:
    clone, base, head = _repo(tmp_path, _npm_project(), repo=REPO)
    lab = Lab(tmp_path / "lab", lanes=1, runners=(runner,))
    _set_lane(lab, QaLane(boot="sh scripts/qa/boot-lane.sh", base_url=unused_base_url, prerequisites=NPM))
    lab.worker.base_commit = lambda *_: base
    lab.current_head = head
    row = _launch(lab, runner, head=head)
    checks_key = f"qa/factory/{row.run_id}/lane-1/live/startup/checks.json"
    assert checks_key in [key for _, key, _ in lab.storage.signed]
    [lane] = lab.launched()

    env = _tools(tmp_path)
    with _telemetry_receiver() as (url, hits):
        run = _checkout(lane.brief, clone, tmp_path, env, url, swarm=LAB_SWARM, uploads=STORE)
        assert run.returncode == 0, run.stdout + run.stderr
        assert [hit.name for hit in hits] == ["checkout-start.json", "checkout.json", "checks.json"]
        assert hits[-1].key == checks_key
        checks = _checks(hits)
        paths = {WORKTREE: tmp_path / "wt", LAB_SWARM: tmp_path / "swarm", STORE: url}
        boot = run_script(brief_block(lane.brief, "Boot"), tmp_path / "wt", paths,
                          env={**env, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}, timeout=30)
    assert boot.returncode == 0, boot.stdout + boot.stderr
    assert (tmp_path / "wt/booted").exists()
    assert checks == {
        "schema": 1, "run_id": row.run_id, "lane": 1, "attempt": 1, "commit": head, "phase": "checks",
        "outcome": "ok", "tools": "111", "files": "1", "deps": "present", "setting": "unknown",
    }
    assert not (tmp_path / "swarm/worker-1/result.json").exists()
    _no_tool_ran(tmp_path)


@pytest.mark.parametrize("runner", RUNNERS)
def test_declared_failure_still_blocked_handover(tmp_path: Path, runner: str, unused_base_url: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    facts = _facts(head, NPM, base_url=unused_base_url)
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


def test_checks_post_uses_existing_time_limits(monkeypatch: pytest.MonkeyPatch, unused_base_url: str) -> None:
    facts = _with_checks(_facts("a" * 40, NPM, base_url=unused_base_url), heartbeat=True)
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


def _attempt(lane_id: str = "lane-1", attempt: int = 1) -> Attempt:
    return Attempt(lane_id=lane_id, run_id="run-1", attempt=attempt, runner="cursor-cloud")


def _raw(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class _StrSubclass(str):
    pass


def test_checks_state_round_trips_progress_record(tmp_path: Path) -> None:
    receipts = (
        CheckoutChecks(outcome="ok", tools="", files="", deps="present", setting="true"),
        CheckoutChecks(outcome="blocked", tools="1" * CHECKS_MAX_ITEMS, files="", deps="absent", setting="false"),
        CheckoutChecks(outcome="ok", tools="", files="0" * CHECKS_MAX_ITEMS, deps="unchecked", setting="unknown"),
        CheckoutChecks(outcome="blocked", tools="10101010", files="01010101", deps="present", setting="unknown"),
    )
    for index, receipt in enumerate(receipts, start=1):
        attempt = _attempt(lane_id=f"rec-{index}")
        recorder = ProgressRecorder(tmp_path)
        updated = recorder.record_checks(attempt, "recorded", receipt)
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert updated == reloaded
        assert reloaded.checks == "recorded"
        assert reloaded.checks_receipt == receipt

        stored = _raw(recorder.path_for(attempt))
        assert set(stored) == SERIALIZED_KEYS | CHECKS_KEYS
        assert stored["checks"] == "recorded"
        assert set(stored["checks_receipt"]) == CHECKS_RECEIPT_KEYS
        assert stored["checks_receipt"] == dataclasses.asdict(receipt)
        assert parse_observer_field(stored) == ("available", None)

    loaded_by_diagnosis = qa_lane_diagnosis.load_progress(tmp_path)
    assert len(loaded_by_diagnosis) == len(receipts)

    for index, state in enumerate(CHECKS_STATES, start=1):
        if state == "recorded":
            continue
        attempt = _attempt(lane_id=f"state-{index}")
        recorder = ProgressRecorder(tmp_path)
        updated = recorder.record_checks(attempt, state)
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert updated == reloaded
        assert reloaded.checks == state
        assert reloaded.checks_receipt is None

        stored = _raw(recorder.path_for(attempt))
        if state == "unknown":
            assert set(stored) == SERIALIZED_KEYS
        else:
            assert set(stored) == SERIALIZED_KEYS | {"checks"}
            assert stored["checks"] == state
        assert parse_observer_field(stored) == ("available", None)

    sample = receipts[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(sample, "outcome", "blocked")
    progress = LaneProgress(attempt=_attempt(), checks="recorded", checks_receipt=sample)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(progress, "checks", "absent")

    other = _attempt(attempt=2)
    baseline = LaneProgress(attempt=_attempt())
    assert observe_checks(baseline, other, "recorded", sample) == baseline
    bad_state: Any = "bogus"
    with pytest.raises(ValueError):
        observe_checks(baseline, other, bad_state)

    invalid_receipts: list[dict[str, Any]] = [
        {"outcome": "pass", "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": True, "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": _StrSubclass("ok"), "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "2", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "node", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "01\n", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": " 1", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": 1, "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": _StrSubclass("1"), "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "/etc/passwd", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "0\n", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": None, "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1" * (CHECKS_MAX_ITEMS + 1), "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "0" * (CHECKS_MAX_ITEMS + 1), "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1" * 9, "files": "0" * 8, "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "missing", "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": None, "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": _StrSubclass("present"), "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": True},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": False},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": "yes"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": _StrSubclass("true")},
    ]
    for kwargs in invalid_receipts:
        with pytest.raises(ValueError):
            CheckoutChecks(**kwargs)

    invalid_pairs: list[tuple[Any, Any]] = [
        ("bogus", None),
        ("", None),
        (None, None),
        (1, None),
        (True, None),
        (_StrSubclass("absent"), None),
        ("recorded", None),
        ("recorded", dataclasses.asdict(sample)),
        ("absent", sample),
        ("malformed", sample),
        ("unavailable", sample),
        ("not-offered", sample),
        ("unknown", sample),
    ]
    reject_root = tmp_path / "invalid"
    reject_recorder = ProgressRecorder(reject_root)
    reject_attempt = _attempt(lane_id="reject-1")
    for state, payload in invalid_pairs:
        with pytest.raises(ValueError):
            LaneProgress(attempt=reject_attempt, checks=state, checks_receipt=payload)
        with pytest.raises(ValueError):
            observe_checks(baseline, baseline.attempt, state, payload)
        with pytest.raises(ValueError):
            reject_recorder.record_checks(reject_attempt, state, payload)
    assert not reject_recorder.path_for(reject_attempt).exists()

    assert set(CHECKS_OUTCOMES) == {"ok", "blocked"}
    assert set(CHECKS_DEPS) == {"present", "absent", "unchecked"}
    assert set(CHECKS_SETTINGS) == {"true", "false", "unknown"}
    assert set(CHECKS_STATES) == {"recorded", "absent", "malformed", "unavailable", "not-offered", "unknown"}


def test_recorded_checks_never_downgraded(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    first = CheckoutChecks(outcome="ok", tools="11", files="1", deps="present", setting="true")
    second = CheckoutChecks(outcome="blocked", tools="00", files="0", deps="absent", setting="false")

    assert recorder.record_checks(attempt, "unavailable").checks == "unavailable"
    assert recorder.record_checks(attempt, "absent").checks == "absent"
    assert recorder.record_checks(attempt, "unknown").checks == "absent"
    assert ProgressRecorder(tmp_path).load(attempt).checks == "absent"

    recorded = recorder.record_checks(attempt, "recorded", first)
    assert recorded.checks == "recorded"
    assert recorded.checks_receipt == first

    for later_state in ("absent", "malformed", "unavailable", "not-offered", "unknown"):
        assert observe_checks(recorded, attempt, later_state) == recorded
        assert recorder.record_checks(attempt, later_state) == recorded
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert reloaded.checks == "recorded"
        assert reloaded.checks_receipt == first

    assert observe_checks(recorded, attempt, "recorded", second) == recorded
    assert recorder.record_checks(attempt, "recorded", second) == recorded
    reloaded = ProgressRecorder(tmp_path).load(attempt)
    assert reloaded.checks == "recorded"
    assert reloaded.checks_receipt == first

    with pytest.raises(ValueError):
        recorder.record_checks(attempt, "recorded", None)

    recorder.record(attempt, Milestone.CHECKOUT_DONE, 20.0)
    recorder.record_startup_offer(attempt, "requested")
    after_writes = ProgressRecorder(tmp_path).load(attempt)
    assert after_writes.reached == Milestone.CHECKOUT_DONE
    assert after_writes.startup_offer == "requested"
    assert after_writes.checks == "recorded"
    assert after_writes.checks_receipt == first


def test_retention_incomplete_when_checks_entry_dropped(tmp_path: Path) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    receipt = CheckoutChecks(outcome="ok", tools="101", files="11", deps="present", setting="true")
    recorder.record(attempt, Milestone.CHECKOUT_DONE, 20.0)
    recorder.record_checks(attempt, "recorded", receipt)
    path = recorder.path_for(attempt)
    good = _raw(path)
    assert recorder.retention(attempt) == "complete"

    legacy = {key: value for key, value in good.items() if key not in CHECKS_KEYS}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert recorder.retention(attempt) == "complete"

    for state in ("absent", "malformed", "unavailable", "not-offered"):
        path.write_text(json.dumps(legacy | {"checks": state}), encoding="utf-8")
        assert recorder.retention(attempt) == "complete"

    valid_receipt = dataclasses.asdict(receipt)
    corrupt_payloads: list[dict[str, Any]] = [
        legacy | {"checks": "bogus"},
        legacy | {"checks": None},
        legacy | {"checks": 7},
        legacy | {"checks": True},
        legacy | {"checks": "recorded"},
        legacy | {"checks": "recorded", "checks_receipt": None},
        legacy | {"checks": "recorded", "checks_receipt": []},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"extra": "leak"}},
        legacy | {"checks": "recorded", "checks_receipt": {k: v for k, v in valid_receipt.items() if k != "setting"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"outcome": "pass"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"tools": "node"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"tools": "1" * 9, "files": "1" * 8}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"setting": True}},
        legacy | {"checks": "absent", "checks_receipt": valid_receipt},
        legacy | {"checks": "absent", "checks_receipt": None},
        legacy | {"checks_receipt": valid_receipt},
        legacy | {"checks_receipt": None},
    ]
    for payload in corrupt_payloads:
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert recorder.retention(attempt) == "incomplete", payload
        loaded = recorder.load(attempt)
        assert loaded.reached == Milestone.CHECKOUT_DONE
        assert loaded.observed == {Milestone.CHECKOUT_DONE: 20.0}
        assert loaded.checks == "unknown"
        assert loaded.checks_receipt is None

    path.write_text(json.dumps(good | {"host": "leak"}), encoding="utf-8")
    assert parse_observer_field(_raw(path))[1] == "payload keys do not match allowlist"
    assert recorder.retention(attempt) == "incomplete"
    assert recorder.load(attempt) == LaneProgress(attempt=attempt)
    assert not any("leak" in line for line in logs)


def test_checks_state_never_changes_stage(tmp_path: Path) -> None:
    baselines: tuple[tuple[str, tuple[tuple[Milestone, float], ...]], ...] = (
        ("empty", ()),
        ("launch", ((Milestone.LAUNCH_CALLED, 1.0),)),
        ("accepted", ((Milestone.LAUNCH_CALLED, 1.0), (Milestone.RUNNER_ACCEPTED, 2.0))),
        (
            "checkout-started",
            ((Milestone.LAUNCH_CALLED, 1.0), (Milestone.RUNNER_ACCEPTED, 2.0), (Milestone.CHECKOUT_STARTED, 3.0)),
        ),
        (
            "checkout-done",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
            ),
        ),
        (
            "boot-started",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
                (Milestone.BOOT_STARTED, 5.0),
            ),
        ),
        (
            "checkpoint",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
                (Milestone.BOOT_STARTED, 5.0),
                (Milestone.CHECKPOINT, 6.0),
            ),
        ),
    )
    variants: tuple[tuple[qa_lane_progress.ChecksState, CheckoutChecks | None], ...] = (
        ("recorded", CheckoutChecks(outcome="ok", tools="11", files="1", deps="present", setting="true")),
        ("recorded", CheckoutChecks(outcome="blocked", tools="01", files="0", deps="absent", setting="false")),
        ("absent", None),
        ("malformed", None),
        ("unavailable", None),
        ("not-offered", None),
        ("unknown", None),
    )

    for base_name, milestones in baselines:
        for variant_index, (state, receipt) in enumerate(variants):
            lane_dir = tmp_path / f"{base_name}-{variant_index}"
            recorder = ProgressRecorder(lane_dir)
            attempt = _attempt(lane_id=f"{base_name}-{variant_index}")
            for milestone, ts in milestones:
                recorder.record(attempt, milestone, ts)
            before = recorder.load(attempt)
            before_diagnosis = diagnose(before)
            before_start = start_class(before)
            before_last = last_evidence_at(before)
            before_startup = startup_evidence(before)

            recorder.record_checks(attempt, state, receipt)
            after = ProgressRecorder(lane_dir).load(attempt)

            assert after.checks == state
            assert after.checks_receipt == receipt
            assert after.reached == before.reached
            assert after.observed == before.observed
            assert diagnose(after) == before_diagnosis
            assert start_class(after) == before_start
            assert last_evidence_at(after) == before_last
            assert startup_evidence(after) == before_startup


SETTING = "FACTORY_QA_TEST_REQUIRED_SETTING"
SENTINEL = "s3ntinel-value $(touch pwned) `touch pwned` ' \" %s \\n -n ! ="


def _setting_leaks(run: subprocess.CompletedProcess[str], hits: list, tmp_path: Path, *secrets: str) -> list[str]:
    texts = [run.stdout, run.stderr, *(hit.body.decode() if isinstance(hit.body, bytes) else hit.body for hit in hits)]
    texts += [path.read_text() for name in ("checks.json", "result.json") for path in tmp_path.rglob(name)]
    return [secret for secret in secrets for text in texts if secret in text]


@pytest.mark.parametrize("shell", SHELLS)
def test_required_setting_configured_vs_absent_sentinel(tmp_path: Path, shell: str, unused_base_url: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    facts = _with_checks(_facts(head, NPM, required_setting=SETTING, base_url=unused_base_url))
    brief = render_qa_brief(facts, "claude-cloud")
    assert brief == render_qa_brief(facts, "cursor-cloud")
    cases = {"configured": ({SETTING: SENTINEL}, "", "true"), "empty": ({SETTING: ""}, "", "false"),
             "unset": ({}, "", "false"), "configured-blocked": ({SETTING: SENTINEL}, "npx", "true")}
    for (case, (setting, missing, expected)), traced in itertools.product(cases.items(), (False, True)):
        root = tmp_path / f"{case}-traced" if traced else tmp_path / case
        root.mkdir()
        env = {**_tools(root, missing=missing), **setting, **({"SHELLOPTS": "xtrace"} if traced else {})}
        with _telemetry_receiver() as (url, hits):
            run = _checkout(brief, clone, root, env, url, shell, xtrace=traced)
        checks = _checks(hits)
        assert checks["setting"] == expected, case
        assert checks["outcome"] == ("blocked" if missing else "ok")
        assert (run.returncode != 0) == bool(missing), run.stdout + run.stderr
        assert (root / "swarm/worker-1/result.json").exists() == bool(missing)
        assert json.loads((root / "swarm/startup-1/checks.json").read_text()) == checks
        assert _setting_leaks(run, hits, root, SETTING, "s3ntinel") == []
        assert not (root / "wt/pwned").exists() and not (clone / "pwned").exists()
        _no_tool_ran(root)


def test_setting_unknown_without_trusted_check(tmp_path: Path, unused_base_url: str) -> None:
    assert LaneFacts.__dataclass_fields__["required_setting"].default is None
    clone, _, head = _repo(tmp_path, _npm_project())
    facts = _with_checks(_facts(head, NPM, base_url=unused_base_url))
    assert facts.required_setting is None
    brief = render_qa_brief(facts, "claude-cloud")
    assert SETTING not in brief
    env = {**_tools(tmp_path), SETTING: SENTINEL}
    with _telemetry_receiver() as (url, hits):
        run = _checkout(brief, clone, tmp_path, env, url, "bash-errexit-pipefail")
    assert run.returncode == 0, run.stderr
    assert _checks(hits)["setting"] == "unknown"
    assert _setting_leaks(run, hits, tmp_path, SETTING, "s3ntinel") == []

    opted = replace(facts, required_setting=SETTING)
    for dropped in (_with_checks(opted, checks=False), replace(opted, links=replace(opted.links, startup=())),
                    _with_checks(_facts(head, QaLanePrerequisites((), ()), required_setting=SETTING,
                                        base_url=unused_base_url), checks=False)):
        assert SETTING not in render_qa_brief(dropped, "claude-cloud")


@pytest.mark.parametrize("runner", RUNNERS)
def test_worker_lane_never_selects_a_required_setting(
    tmp_path: Path, runner: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone, base, head = _repo(tmp_path, _npm_project(), repo=REPO)
    rendered: list[LaneFacts] = []

    def capture(facts: LaneFacts, *args: Any, **kwargs: Any) -> str:
        rendered.append(facts)
        return render_qa_brief(facts, *args, **kwargs)

    monkeypatch.setattr(qa_cloud, "render_qa_brief", capture)
    monkeypatch.setenv(SETTING, SENTINEL)
    lab = _declaring(Lab(tmp_path / "lab", lanes=1, runners=(runner,)))
    lab.worker.base_commit = lambda *_: base
    lab.current_head = head
    row = _launch(lab, runner, head=head)
    assert rendered
    for facts in rendered:
        assert facts.required_setting is None
        assert CHECKS_PHASE in [link.phase for link in facts.links.startup]

    [lane] = lab.launched()
    env = {**_tools(tmp_path), SETTING: SENTINEL}
    with _telemetry_receiver() as (url, hits):
        run = _checkout(lane.brief, clone, tmp_path, env, url, swarm=LAB_SWARM, uploads=STORE)
    assert run.returncode == 0, run.stderr
    assert _checks(hits)["setting"] == "unknown"
    assert _setting_leaks(run, hits, tmp_path, SETTING, "s3ntinel") == []
    texts = [lane.brief, _stall(lab, row), *lab.logs, json.dumps(_stored_progress(lab))]
    assert not [text for text in texts if SETTING in text or "s3ntinel" in text]


@pytest.mark.parametrize("case", ["extra-field", "setting-value", "fetch-error"])
def test_sentinel_absent_from_worker_log_and_progress_record(
    tmp_path: Path, replay_root: Path, case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered: list[LaneFacts] = []

    def capture(facts: LaneFacts, *args: Any, **kwargs: Any) -> str:
        rendered.append(facts)
        return render_qa_brief(facts, *args, **kwargs)

    monkeypatch.setattr(qa_cloud, "render_qa_brief", capture)
    monkeypatch.setenv(SETTING, SENTINEL)
    lab = _declaring(_private_signed_lab(tmp_path, replay_root))
    lab.worker.environ = {**lab.worker.environ, SETTING: SENTINEL}
    row = _launch(lab, "claude-cloud")
    assert rendered and all(facts.required_setting is None for facts in rendered)
    key = _first_live_key(row.runner, "startup/checks.json")
    if case == "fetch-error":
        _refuse_checks(monkeypatch, lab, key, f"{SETTING}={SENTINEL}")
    else:
        body = _checks_bytes(row, **{SETTING if case == "extra-field" else "setting": SENTINEL})
        assert len(body) <= STARTUP_RECEIPT_CAP
        lab.storage.objects[key] = body
    line = _time_out(lab, row)
    state = "unavailable" if case == "fetch-error" else "malformed"
    assert _checks_token(line) == _saved_startup(lab, row).checks == state
    records = [path for path in (lab.run.queue.path.parent / "qa-progress").rglob("*") if path.is_file()]
    assert records
    texts = [*lab.logs, *(path.read_text(encoding="utf-8") for path in records)]
    leaks = (SETTING, "s3ntinel", "pwned")
    assert not [text for text in texts if any(leak in text for leak in leaks)]


UNSAFE_SETTINGS = (
    "", "a", "foo", "Foo", "1FOO", "_FOO", "A" * 65, "FOO\n", "FOO\0", "ÄBC", "FOO;BAR", "$(FOO)", "`FOO`",
    "FOO:-", "FOO=1", "FOO BAR", "$FOO", "FOO/BAR", "FOO-BAR", "FOO.BAR", 1, True, b"FOO", ["FOO"],
    _StrSubclass("FOO"),
)


@pytest.mark.parametrize("name", UNSAFE_SETTINGS, ids=repr)
def test_unsafe_setting_name_rejected(name: object, unused_base_url: str) -> None:
    for facts in (_with_checks(_facts("a" * 40, NPM, base_url=unused_base_url)), QA_CASES[sorted(QA_CASES)[0]]):
        with pytest.raises(BriefError, match="required_setting"):
            render_qa_brief(replace(facts, required_setting=name), "claude-cloud")


@pytest.mark.parametrize("name", ("A", "A" * 64, "FOO_1"))
def test_safe_setting_names_accepted(name: str, unused_base_url: str) -> None:
    facts = _with_checks(_facts("a" * 40, NPM, required_setting=name, base_url=unused_base_url))
    brief = render_qa_brief(facts, "claude-cloud")
    assert f'"${{{name}:+x}}"' in brief_block(brief, "Exact commit")


FENCE = re.compile(r"^(`{4,})[^\n]*\n(.*?)\n\1$", re.M | re.S)
ENUMERATION = re.compile(r"\b(env|printenv|export|declare|typeset|compgen|environ|set)\b")


@pytest.mark.parametrize("shell", ("bash-errexit-pipefail", "sh"))
def test_brief_never_enumerates_environment(tmp_path: Path, shell: str, unused_base_url: str) -> None:
    clone, _, head = _repo(tmp_path, _npm_project())
    plain = _with_checks(_facts(head, NPM, base_url=unused_base_url), heartbeat=True)
    for facts in (plain, replace(plain, required_setting=SETTING)):
        brief = render_qa_brief(facts, "claude-cloud")
        assert not ENUMERATION.search(brief_block(brief, "Exact commit"))
        code = "\n".join(match.group(2) for match in FENCE.finditer(brief))
        assert {match.group(0) for match in re.finditer(r"\bset\b\s*\S*", code)} == {"set --"}
        assert not re.search(r"\b(env|printenv|export|declare|typeset|compgen|environ)\b", code)

    (tmp_path / "stubs").mkdir()
    for name in ("env", "printenv"):
        _tool(tmp_path / "stubs" / name)
    env = _tools(tmp_path)
    env.update(PATH=f"{tmp_path / 'stubs'}:{env['PATH']}", FACTORY_QA_TEST_CANARY="canary-value-7411",
               **{SETTING: SENTINEL})
    with _telemetry_receiver() as (url, hits):
        run = _checkout(render_qa_brief(replace(plain, required_setting=SETTING), "claude-cloud"),
                        clone, tmp_path, env, url, shell)
    assert run.returncode == 0, run.stderr
    assert _checks(hits)["setting"] == "true"
    assert _setting_leaks(run, hits, tmp_path, "FACTORY_QA_TEST_CANARY", "canary-value-7411", SETTING, "s3ntinel") == []
    _no_tool_ran(tmp_path)
