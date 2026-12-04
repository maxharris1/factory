"""Git repository fixture helper for stack retarget and delta tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

LINES = [f"line {n}" for n in range(1, 61)]


def _edit(lines: list[str], number: int, owner: str) -> list[str]:
    return [f"{owner} {line}" if n == number else line for n, line in enumerate(lines, 1)]


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        self.git("-c", "init.defaultBranch=main", "init", "-q")
        for key, value in (
            ("user.name", "Spec Test"),
            ("user.email", "spec-test@example.invalid"),
            ("commit.gpgsign", "false"),
        ):
            self.git("config", key, value)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=self.path, capture_output=True, text=True)

    def commit(self, subject: str, name: str, lines: list[str]) -> str:
        (self.path / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", subject)
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def is_ancestor(self, older: str, newer: str) -> bool:
        return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=self.path).returncode == 0

    def squash_into_main(self, branch: str) -> str:
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--squash", branch)
        self.git("commit", "-q", "-m", f"squash {branch}")
        return self.head()
