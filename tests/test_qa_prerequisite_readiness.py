from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_qa_brief
from lib.brief.qa import WORKTREE, LaneFacts
from lib.factory_md import QaLane, QaLanePrerequisites
from lib.qa_cloud import rejection
from tests.loopback import port_of, reserved_port
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_qa_brief import (
    _BOOT_FILE, GIT_ENV, RUNNERS, _git, _hand_over, _lane_row, _telemetry_receiver, bind_clone, brief_block,
    run_script,
)

SHELLS = {"bash": ("bash", False, False), "bash-errexit-pipefail": ("bash", True, True), "sh": ("sh", False, False)}
CLI = "stripe"
SWARM = "/tmp/swarm-42"


def _repo(tmp_path: Path, build: Callable[[Path], None]) -> tuple[Path, str, str]:
    clone = tmp_path / "clone"
    _git("init", "-b", "main", clone, cwd=tmp_path)
    (clone / "README.md").write_text("base\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "base", cwd=clone)
    base = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "--detach", cwd=clone)
    build(clone)
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "head", cwd=clone)
    head = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "main", cwd=clone)
    bind_clone(clone)
    return clone, base, head


def _boot_script(clone: Path, path: str = _BOOT_FILE) -> None:
    (clone / path).parent.mkdir(parents=True, exist_ok=True)
    (clone / path).write_text("touch ran-script\n")


@pytest.fixture(autouse=True)
def unused_base_url() -> Iterator[str]:
    with reserved_port() as sock:
        yield f"http://127.0.0.1:{port_of(sock)}/"


def _facts(
    sha: str, prerequisites: QaLanePrerequisites, *, boot: str = "touch booted", base_url: str, **changes: object
) -> LaneFacts:
    lane = QaLane(boot=boot, base_url=base_url, prerequisites=prerequisites)
    return replace(QA_FACTS, commit=sha, lane_config=lane, **changes)


def _checkout(
    brief: str, clone: Path, worktree: Path, swarm: Path, env: dict[str, str], shell: str,
) -> subprocess.CompletedProcess[str]:
    name, errexit, pipefail = SHELLS[shell]
    return run_script(brief_block(brief, "Exact commit"), clone, {WORKTREE: worktree, SWARM: swarm},
                      env=env, shell=name, errexit=errexit, pipefail=pipefail, timeout=15)


def _boot(brief: str, worktree: Path, swarm: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return run_script(brief_block(brief, "Boot"), worktree, {WORKTREE: worktree, SWARM: swarm}, env=env, timeout=15)


def _assert_blocked_handover(brief: str, facts: LaneFacts, run: subprocess.CompletedProcess[str], missing: str,
                             tmp_path: Path, runner: str) -> None:
    assert run.returncode != 0
    assert run.stdout == f"Missing prerequisites: {missing}\n"
    result = tmp_path / "swarm/worker-1/result.json"
    blocked = json.loads(result.read_bytes())
    assert blocked["status"] == "BLOCKED" and blocked["missing"] == [missing]
    with _telemetry_receiver() as (url, hits):
        (post,), _ = _hand_over(brief, tmp_path, url)
    assert post.returncode == 0, post.stderr
    assert [(h.name, h.status) for h in hits] == [("result.json", 204), ("bundle-1.tar.gz", 204)]
    assert hits[0].body == result.read_bytes()
    assert rejection(_lane_row(facts, runner), blocked, facts.verify) is None


def _tool(path: Path, *, mode: int = 0o755, body: str = 'touch "$0.ran"') -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(mode)


def _unusable_cli(case: str, tools: Path, store: Path) -> None:
    if case == "non-executable":
        _tool(tools / CLI, mode=0o644)
    elif case == "symlink-to-non-executable":
        _tool(store / CLI, mode=0o644)
        (tools / CLI).symlink_to(store / CLI)
    elif case == "broken-symlink":
        (tools / CLI).symlink_to(store / "gone")
    elif case == "directory":
        (tools / CLI).mkdir()


def _usable_cli(case: str, tools: Path, store: Path) -> None:
    if case == "executable":
        _tool(tools / CLI)
    elif case == "absolute-symlink-shim":
        _tool(store / CLI)
        (tools / CLI).symlink_to(store / CLI)
    elif case == "relative-symlink-shim":
        _tool(store / CLI)
        (tools / CLI).symlink_to(Path("..") / store.name / CLI)
    elif case == "wrapper-shim":
        _tool(store / CLI)
        _tool(tools / CLI, body=f'touch "$0.ran"; exec {store / CLI} "$@"')
    elif case == "shadowed-by-non-executable":
        _tool(store / CLI, mode=0o644)
        _tool(tools / CLI)


def _tools_env(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    tools, store = tmp_path / "bin", tmp_path / "store"
    tools.mkdir()
    store.mkdir()
    return tools, store, {**GIT_ENV, "PATH": f"{store}:{tools}:/usr/bin:/bin"}


def _no_tool_ran(tmp_path: Path) -> None:
    assert not list(tmp_path.rglob("*.ran"))
    assert not list(tmp_path.rglob("ran-script"))


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", ["non-executable", "symlink-to-non-executable", "broken-symlink", "directory"])
def test_non_executable_cli_blocks_handover_across_shells(
    tmp_path: Path, runner: str, shell: str, case: str, unused_base_url: str,
) -> None:
    clone, _, sha = _repo(tmp_path, _boot_script)
    tools, store, env = _tools_env(tmp_path)
    env["PATH"] = f"{tools}:/usr/bin:/bin"
    _unusable_cli(case, tools, store)
    facts = _facts(sha, QaLanePrerequisites((CLI,), (_BOOT_FILE,)), base_url=unused_base_url)
    brief = render_qa_brief(facts, runner)
    assert brief == render_qa_brief(facts, "claude-cloud")
    worktree = tmp_path / "wt"
    run = _checkout(brief, clone, worktree, tmp_path / "swarm", env, shell)
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    _assert_blocked_handover(brief, facts, run, CLI, tmp_path, runner)
    assert not (worktree / "booted").exists()
    _no_tool_ran(tmp_path)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", [
    "executable", "absolute-symlink-shim", "relative-symlink-shim", "wrapper-shim", "shadowed-by-non-executable",
])
def test_valid_executable_and_shims_pass_across_shells(
    tmp_path: Path, shell: str, case: str, unused_base_url: str,
) -> None:
    clone, _, sha = _repo(tmp_path, _boot_script)
    tools, store, env = _tools_env(tmp_path)
    if case != "shadowed-by-non-executable":
        env["PATH"] = f"{tools}:/usr/bin:/bin"
    _usable_cli(case, tools, store)
    brief = render_qa_brief(
        _facts(sha, QaLanePrerequisites((CLI,), (_BOOT_FILE,)), base_url=unused_base_url), "cursor-cloud",
    )
    worktree = tmp_path / "wt"
    run = _checkout(brief, clone, worktree, tmp_path / "swarm", env, shell)
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (tmp_path / "swarm/worker-1/result.json").exists()
    _no_tool_ran(tmp_path)
    booted = _boot(brief, worktree, tmp_path / "swarm", env)
    assert booted.returncode == 0, booted.stderr
    assert (worktree / "booted").exists()


def _escaping(case: str, outside: Path, sibling: Path) -> Callable[[Path], None]:
    def build(clone: Path) -> None:
        nested = clone / "scripts/qa"
        if case == "symlink-out":
            nested.mkdir(parents=True)
            (nested / "boot-lane.sh").symlink_to(outside / "boot-lane.sh")
        elif case == "symlink-in":
            _boot_script(clone, "real.sh")
            nested.mkdir(parents=True)
            (nested / "boot-lane.sh").symlink_to("../../real.sh")
        elif case == "parent-absolute":
            (clone / "scripts").mkdir()
            nested.symlink_to(outside)
        elif case == "parent-relative":
            (clone / "scripts").mkdir()
            nested.symlink_to(Path("../..") / outside.name)
        elif case == "parent-sibling-prefix":
            (clone / "scripts").symlink_to(sibling / "scripts")
        elif case == "directory":
            (nested / "boot-lane.sh").mkdir(parents=True)
            (nested / "boot-lane.sh/keep").write_text("")
        elif case == "missing":
            (clone / "package.json").write_text("{}")
    return build


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", [
    "symlink-out", "symlink-in", "parent-absolute", "parent-relative", "parent-sibling-prefix", "directory", "missing",
])
def test_unusable_boot_file_fixtures_block_before_boot(
    tmp_path: Path, runner: str, shell: str, case: str, unused_base_url: str,
) -> None:
    outside = tmp_path / "outside"
    _boot_script(outside, "boot-lane.sh")
    sibling = tmp_path / "wt-evil"
    _boot_script(sibling, _BOOT_FILE)
    clone, _, sha = _repo(tmp_path, _escaping(case, outside, sibling))
    env = {**GIT_ENV, "PATH": "/usr/bin:/bin", "CDPATH": str(tmp_path)}
    facts = _facts(
        sha, QaLanePrerequisites(boot_files=(_BOOT_FILE,)), boot=f"bash {_BOOT_FILE} && touch booted",
        base_url=unused_base_url,
    )
    brief = render_qa_brief(facts, runner)
    worktree = tmp_path / "wt"
    run = _checkout(brief, clone, worktree, tmp_path / "swarm", env, shell)
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    _assert_blocked_handover(brief, facts, run, _BOOT_FILE, tmp_path, runner)
    assert not (worktree / "booted").exists()
    _no_tool_ran(tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("shell", SHELLS)
def test_unreadable_boot_file_blocks(tmp_path: Path, shell: str, unused_base_url: str) -> None:
    clone, _, sha = _repo(tmp_path, _boot_script)
    facts = _facts(sha, QaLanePrerequisites(boot_files=(_BOOT_FILE,)), base_url=unused_base_url)
    brief = render_qa_brief(facts, "claude-cloud")
    block = brief_block(brief, "Exact commit")
    worktree = tmp_path / "wt"
    env = {**GIT_ENV, "PATH": "/usr/bin:/bin"}
    assert run_script(block, clone, {WORKTREE: worktree, SWARM: tmp_path / "swarm"}, env=env).returncode == 0
    script = worktree / _BOOT_FILE
    script.chmod(0)
    try:
        name, errexit, pipefail = SHELLS[shell]
        run = run_script(block[block.rindex("\n(\n") + 1:].removesuffix("\n)"), clone, {WORKTREE: worktree, SWARM: tmp_path / "swarm"},
                         env=env, shell=name, errexit=errexit, pipefail=pipefail)
    finally:
        script.chmod(0o644)
    _assert_blocked_handover(brief, facts, run, _BOOT_FILE, tmp_path, "claude-cloud")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", ["nested", "root", "symlinked-ancestor", "in-tree-parent-symlink"])
def test_readable_non_executable_boot_script_passes_and_boots(
    tmp_path: Path, shell: str, case: str, unused_base_url: str,
) -> None:
    path = "boot.sh" if case == "root" else _BOOT_FILE

    def build(clone: Path) -> None:
        real = clone / ("lib/qa/boot-lane.sh" if case == "in-tree-parent-symlink" else path)
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text("touch booted\n")
        if case == "in-tree-parent-symlink":
            (clone / "scripts").mkdir()
            (clone / "scripts/qa").symlink_to("../lib/qa")

    clone, _, sha = _repo(tmp_path, build)
    root = tmp_path
    if case == "symlinked-ancestor":
        (tmp_path / "real").mkdir()
        root = tmp_path / "link"
        root.symlink_to(tmp_path / "real")
    worktree = root / "wt"
    facts = _facts(sha, QaLanePrerequisites(boot_files=(path,)), boot=f"bash {path}", base_url=unused_base_url)
    brief = render_qa_brief(facts, "claude-cloud")
    env = {**GIT_ENV, "PATH": "/usr/bin:/bin", "CDPATH": str(tmp_path)}
    run = _checkout(brief, clone, worktree, tmp_path / "swarm", env, shell)
    assert run.returncode == 0, run.stdout + run.stderr
    assert not os.access(worktree / path, os.X_OK)
    assert not (tmp_path / "swarm/worker-1/result.json").exists()
    assert not (worktree / "booted").exists()
    booted = _boot(brief, worktree, tmp_path / "swarm", env)
    assert booted.returncode == 0, booted.stderr
    assert (worktree / "booted").exists()


@pytest.mark.parametrize("runner", RUNNERS)
def test_head_and_base_controls_check_their_own_tools_and_scripts(
    tmp_path: Path, runner: str, unused_base_url: str,
) -> None:
    outside = tmp_path / "outside"
    _boot_script(outside, "boot-lane.sh")

    def head(clone: Path) -> None:
        (clone / "scripts").mkdir()
        (clone / "scripts/qa").symlink_to(outside)
        (clone / "factory.md").write_text("---\nqa:\n  lane:\n    prerequisites: {}\n---\n")

    clone, _, sha = _repo(tmp_path, head)
    _boot_script(clone)
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "base script", cwd=clone)
    base = _git("rev-parse", "HEAD", cwd=clone)
    tools, _, env = _tools_env(tmp_path)
    _tool(tools / CLI, mode=0o644)
    for kind in ("head", "base-check", "regression"):
        facts = _facts(
            sha, QaLanePrerequisites((CLI,), (_BOOT_FILE,)), base_commit=base, kind=kind, base_url=unused_base_url,
        )
        brief = render_qa_brief(facts, runner)
        assert brief == render_qa_brief(facts, "claude-cloud")
        worktree, swarm = tmp_path / f"wt-{kind}", tmp_path / "swarm"
        run = _checkout(brief, clone, worktree, swarm, env, "sh")
        tested = sha if kind == "head" else base
        assert _git("rev-parse", "HEAD", cwd=worktree) == tested
        missing = f"{CLI}, {_BOOT_FILE}" if kind == "head" else CLI
        assert run.returncode != 0
        assert run.stdout == f"Missing prerequisites: {missing}\n"
        blocked = json.loads((swarm / "worker-1/result.json").read_bytes())
        assert (blocked["kind"], blocked["commit"], blocked["base_commit"]) == (kind, tested, base)
        assert blocked["missing"] == missing.split(", ")
        assert rejection(_lane_row(facts, runner), blocked, facts.verify) is None
        (swarm / "worker-1/result.json").unlink()
    _no_tool_ran(tmp_path)
