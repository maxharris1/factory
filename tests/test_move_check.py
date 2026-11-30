import os
import subprocess
import sys
from pathlib import Path

SCRIPT = str(Path(__file__).resolve().parent.parent / "scripts" / "move_check.py")
ENV = {key: value for key, value in os.environ.items() if not key.startswith("ORCH_")}

BIG = '''import os


def helper(x):
    # keep
    return x + 1


class Box:
    kind = "box"

    def size(self):
        return 3


@staticmethod
def decorated():
    return os.sep


LIMIT = 10
'''

PART_A = '''import os


def helper(x):
    # keep
    return x + 1


@staticmethod
def decorated():
    return os.sep
'''

PART_B = '''from typing import Any

LIMIT = 10


class Box:
    kind = "box"

    def size(self):
        return 3
'''


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def repo(tmp_path: Path, files: dict[str, str]) -> Path:
    write(tmp_path, files)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
        cwd=tmp_path, check=True,
    )
    return tmp_path


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=root, capture_output=True, text=True, env=ENV)


def move(tmp_path: Path, a: str = PART_A, b: str = PART_B, *extra: str) -> subprocess.CompletedProcess[str]:
    root = repo(tmp_path, {"big.py": BIG})
    write(root, {"pkg/a.py": a, "pkg/b.py": b})
    return run(root, "--base", "HEAD", "--from", "big.py", "--to", "pkg", *extra)


def test_unchanged_move_passes(tmp_path):
    result = move(tmp_path)
    assert result.returncode == 0, result.stdout
    lines = result.stdout.splitlines()
    assert [line.split("  ")[:2] for line in lines[:-1]] == [
        ["moved-unchanged", "helper"],
        ["moved-unchanged", "Box"],
        ["moved-unchanged", "Box.size"],
        ["moved-unchanged", "decorated"],
        ["moved-unchanged", "LIMIT"],
    ]
    assert lines[-1] == "moved-unchanged 5, changed 0, missing 0, duplicated 0, allowed 0"


def test_edited_method_is_changed(tmp_path):
    result = move(tmp_path, PART_A, PART_B.replace("return 3", "return 4"))
    assert result.returncode == 1
    assert "changed  Box.size  pkg/b.py" in result.stdout
    assert "moved-unchanged  Box  pkg/b.py" in result.stdout


def test_dropped_def_is_missing(tmp_path):
    result = move(tmp_path, PART_A.split("@staticmethod")[0], PART_B)
    assert result.returncode == 1
    assert "missing  decorated  -" in result.stdout


def test_def_in_two_files_is_duplicated(tmp_path):
    result = move(tmp_path, PART_A, PART_B + "\n\ndef helper(x):\n    # keep\n    return x + 1\n")
    assert result.returncode == 1
    assert "duplicated  helper  pkg/a.py,pkg/b.py" in result.stdout


def test_allowed_key_passes(tmp_path):
    result = move(tmp_path, PART_A, PART_B.replace("return 3", "return 4"), "--allow", "Box.size")
    assert result.returncode == 0, result.stdout
    assert "changed  Box.size  pkg/b.py (allowed)" in result.stdout
    assert result.stdout.splitlines()[-1].endswith("allowed 1")


def test_markdown_move(tmp_path):
    root = repo(tmp_path, {"SPEC.md": "# Spec\n\nIntro line.\n\n## Part\n\nDetail line.\n"})
    write(root, {"guides/one.md": "# Spec\n\nIntro line.\n", "guides/two.md": "## Part\n\nDetail line.\n"})
    assert run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides").returncode == 0
    write(root, {"guides/two.md": "## Part\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 1
    assert "missing line 7: Detail line." in result.stdout
    assert result.stdout.splitlines()[-1] == "missing lines: 1"


def test_unresolved_export_fails(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/mod.py": "a = 1\n",
        "use_from.py": "from lib.mod import a, gone\n",
        "use_attr.py": "from lib import mod\n\nmod.other\n",
    })
    result = run(root, "--exports", "lib.mod")
    assert result.returncode == 1
    assert "unresolved use_from.py:1 lib.mod.gone" in result.stdout
    assert "unresolved use_attr.py:3 lib.mod.other" in result.stdout
    assert "lib.mod.a" not in result.stdout
    write(root, {"lib/mod.py": "a = 1\ngone = 2\nother = 3\n"})
    fixed = run(root, "--exports", "lib.mod")
    assert fixed.returncode == 0, fixed.stdout
    assert fixed.stdout.splitlines()[-1] == "exports: 3 names, 0 unresolved"
