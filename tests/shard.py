"""Node ids hash with crc32, so every process agrees. Every xdist worker
deselects the same set, so their collections still match.
"""

from __future__ import annotations

import argparse
import zlib
from pathlib import Path

import pytest


def parse_shard(spec: str) -> tuple[int, int]:
    index, sep, total = spec.partition("/")
    try:
        k, n = int(index), int(total)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected K/N, got {spec!r}") from None
    if not sep or not 1 <= k <= n:
        raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, got {spec!r}")
    return k, n


def parse_file_shard(spec: str) -> tuple[str, int, int]:
    rel, sep, shard_spec = spec.rpartition(":")
    if not sep or not rel:
        raise argparse.ArgumentTypeError(f"expected FILE:K/N, got {spec!r}")
    k, n = parse_shard(shard_spec)
    return rel.replace("\\", "/").lstrip("./"), k, n


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        type=parse_shard,
        default=None,
        metavar="K/N",
        help="run only slice K of N of the collected tests",
    )
    parser.addoption(
        "--file-shard",
        action="append",
        type=parse_file_shard,
        default=[],
        metavar="FILE:K/N",
        help="run only slice K of N of tests collected from FILE (repeatable)",
    )
    parser.addoption(
        "--only-file",
        action="append",
        default=[],
        metavar="FILE",
        help="collect only these test files from the directories given (repeatable)",
    )


def pytest_configure(config: pytest.Config) -> None:
    files = config.getoption("only_file")
    if files:
        config.pluginmanager.register(OnlyFiles(config.rootpath, files))


class OnlyFiles:
    """pytest builds a collector for every file in `tests/` again for each file
    argument, so a shard of 100 files builds 100 x 830 of them. One directory
    argument with the other files ignored collects the same tests in one pass.
    """

    def __init__(self, rootpath: Path, files: list[str]) -> None:
        self.wanted = {rootpath / rel for rel in files}
        missing = sorted(rel for rel in files if not (rootpath / rel).is_file())
        if missing:
            raise pytest.UsageError(f"--only-file: no such file: {', '.join(missing)}")

    def pytest_ignore_collect(self, collection_path: Path) -> bool | None:
        if collection_path in self.wanted or collection_path.is_dir():
            return None
        return True


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = config.getoption("shard")
    file_shards: dict[str, tuple[int, int]] = {
        rel: (k, n) for rel, k, n in config.getoption("file_shard")
    }
    if shard is None and not file_shards:
        return
    kept, dropped = [], []
    for item in items:
        keep = True
        if shard is not None:
            k, n = shard
            if zlib.crc32(item.nodeid.encode()) % n != k - 1:
                keep = False
        if keep and file_shards:
            rel = item.nodeid.split("::", 1)[0].replace("\\", "/").lstrip("./")
            spec = file_shards.get(rel)
            if spec is not None:
                fk, fn = spec
                if zlib.crc32(item.nodeid.encode()) % fn != fk - 1:
                    keep = False
        (kept if keep else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept
