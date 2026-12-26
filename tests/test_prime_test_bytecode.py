from __future__ import annotations

import sys
from pathlib import Path

import pytest

from scripts import prime_test_bytecode as prime


def test_files_in_reads_both_forms_of_shard_args() -> None:
    args = ["--file-shard=tests/test_big.py:1/2", "tests/test_big.py", "--only-file=tests/test_a.py", "tests"]
    assert prime.files_in(args) == ["tests/test_a.py", "tests/test_big.py"]


def test_partition_covers_every_file_once_and_balances_bytes(tmp_path: Path) -> None:
    sizes = {"a.py": 90, "b.py": 50, "c.py": 40, "d.py": 10}
    for rel, size in sizes.items():
        (tmp_path / rel).write_text("x" * size, encoding="utf-8")
    parts = prime.partition([*sizes, "gone.py"], 2, tmp_path)
    assert sorted(rel for part in parts for rel in part) == sorted(sizes)
    assert [sum(sizes[rel] for rel in part) for part in parts] == [100, 90]
    assert prime.partition(["a.py"], 4, tmp_path) == [["a.py"]]


def test_priming_writes_the_bytecode_pytest_loads_and_never_fails_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(prime, "ROOT", tmp_path)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    (tmp_path / "test_good.py").write_text("def test_one():\n    assert 1 == 1\n", encoding="utf-8")
    (tmp_path / "test_broken.py").write_text("def test_two(:\n", encoding="utf-8")

    assert prime.main(["test_good.py", "test_broken.py"]) == 0

    tag = f"{sys.implementation.cache_tag}-pytest-{pytest.__version__}.pyc"
    assert (tmp_path / "__pycache__" / f"test_good.{tag}").is_file()
    assert "2 test files" in capsys.readouterr().out
