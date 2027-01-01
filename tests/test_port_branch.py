from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

PORT_BRANCH = Path(__file__).resolve().parents[1] / "bin" / "port-branch"
LINES = [f"line {n}\n" for n in range(1, 21)]


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, message: str, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.root / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def port(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [PORT_BRANCH, *args], cwd=self.root, env=self.env, capture_output=True, text=True
        )

    def read(self, name: str) -> str:
        return (self.root / name).read_text()

    def commits(self, branch: str) -> set[str]:
        return set(self.git("rev-list", f"main..{branch}").split())


def edited(line: int, text: str, lines: list[str] = LINES) -> list[str]:
    return [*lines[: line - 1], f"{text}\n", *lines[line:]]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    repo.commit("base", {"shared.txt": "".join(LINES), "base.txt": "one\n"})
    repo.git("checkout", "-q", "-b", "old")
    repo.commit("old edit", {"shared.txt": "".join(edited(2, "old edit"))})
    repo.git("checkout", "-q", "main")
    repo.commit("main midway", {"base.txt": "two\n"})
    repo.git("checkout", "-q", "old")
    repo.git("merge", "-q", "--no-edit", "main")
    repo.commit("old extra", {"extra.txt": "extra\n"})
    repo.git("checkout", "-q", "main")
    repo.commit("main later", {"shared.txt": "".join(edited(19, "main edit")), "base.txt": "three\n"})
    repo.git("checkout", "-q", "-B", "new", "main")
    return repo


def refused(repo: Repo, *args: str) -> str:
    start = repo.git("rev-parse", "HEAD")
    result = repo.port(*args)
    assert result.returncode == 1, result
    assert repo.git("rev-parse", "HEAD") == start
    return result.stderr


def test_port_keeps_requested_changes_and_later_base_changes_and_shares_no_commits(repo: Repo) -> None:
    result = repo.port("main", "old")

    assert result.returncode == 0, result.stderr
    assert repo.read("shared.txt") == "".join(edited(19, "main edit", edited(2, "old edit")))
    assert repo.read("extra.txt") == "extra\n"
    assert repo.read("base.txt") == "three\n"
    assert len(repo.commits("new")) == 1
    assert repo.commits("new").isdisjoint(repo.commits("old"))
    assert repo.git("rev-list", "--merges", "main..new") == ""
    assert repo.git("status", "--porcelain") == ""


def test_port_limits_to_requested_paths(repo: Repo) -> None:
    result = repo.port("main", "old", "extra.txt")

    assert result.returncode == 0, result.stderr
    assert repo.git("diff", "--name-only", "main", "new") == "extra.txt"


def test_port_refuses_a_requested_path_the_source_does_not_change(repo: Repo) -> None:
    assert "nothing to port in missing.txt" in refused(repo, "main", "old", "extra.txt", "missing.txt")
    assert repo.git("status", "--porcelain") == ""


def test_port_refuses_a_head_that_already_carries_the_source(repo: Repo) -> None:
    repo.git("merge", "-q", "--no-edit", "old")
    assert "already carries commits" in refused(repo, "main", "old")


def test_port_refuses_a_dirty_tree(repo: Repo) -> None:
    (repo.root / "base.txt").write_text("uncommitted\n")
    assert "uncommitted" in refused(repo, "main", "old")
    assert repo.read("base.txt") == "uncommitted\n"


def test_port_refuses_an_unknown_ref(repo: Repo) -> None:
    assert "fetch" in refused(repo, "main", "gone")


def test_port_twice_has_nothing_to_port(repo: Repo) -> None:
    assert repo.port("main", "old").returncode == 0
    assert "nothing to port" in refused(repo, "main", "old")


def test_conflict_exits_nonzero_and_leaves_head(repo: Repo) -> None:
    repo.commit("new conflicts", {"shared.txt": "".join(edited(2, "new edit"))})
    assert "does not apply cleanly" in refused(repo, "main", "old")
    assert repo.git("status", "--porcelain") == ""
    assert repo.read("shared.txt") == "".join(edited(2, "new edit"))
