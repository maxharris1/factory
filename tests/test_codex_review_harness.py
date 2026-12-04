"""deploy/codex-review-harness names the checkout's git dir as a writable root.

Codex's workspace-write sandbox mounts a workspace root's .git read-only
unless an explicit writable root names that exact path, which broke fetch,
switch, commit, rebase and push in Codex build and fix jobs (Dec 3, 2026).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "codex-review-harness"


def _fake_codex(tmp: Path) -> Path:
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "$ARGV_OUT"\n')
    fake.chmod(0o755)
    return bin_dir


def _run(cwd: Path, tmp: Path, home: Path) -> list[str]:
    out = tmp / "argv.txt"
    env = {
        **os.environ,
        "PATH": f"{_fake_codex(tmp)}:{os.environ['PATH']}",
        "ARGV_OUT": str(out),
        "HOME": str(home),
        "TMPDIR": str(tmp),
    }
    subprocess.run(["sh", str(SCRIPT), "exec", "-m", "x", "-"], cwd=cwd, env=env, check=True)
    return out.read_text().splitlines()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def test_clone_git_dir_is_a_writable_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    argv = _run(repo, tmp_path, tmp_path / "home")
    git_dir = os.path.realpath(repo / ".git")
    assert argv[0] == "exec"
    assert f'sandbox_workspace_write.writable_roots=["{git_dir}"]' in argv
    assert argv[-3:] == ["-m", "x", "-"]


def test_worktree_names_its_git_dir_and_the_common_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt"))
    argv = _run(tmp_path / "wt", tmp_path, tmp_path / "home")
    common = os.path.realpath(repo / ".git")
    roots = next(a for a in argv if a.startswith("sandbox_workspace_write.writable_roots="))
    assert f'"{common}/worktrees/wt"' in roots
    assert f'"{common}"' in roots


def test_outside_git_adds_no_writable_root_and_keeps_state_dir(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    home = tmp_path / "home"
    (home / ".local" / "state" / "factory").mkdir(parents=True)
    env_ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
    os.environ["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    try:
        argv = _run(plain, tmp_path, home)
    finally:
        if env_ceiling is None:
            os.environ.pop("GIT_CEILING_DIRECTORIES", None)
        else:
            os.environ["GIT_CEILING_DIRECTORIES"] = env_ceiling
    assert not any(a.startswith("sandbox_workspace_write.writable_roots=") for a in argv)
    assert argv[:3] == ["exec", "--add-dir", str(home / ".local" / "state" / "factory")]
