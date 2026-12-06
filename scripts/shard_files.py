#!/usr/bin/env python3
"""Pre-collection size-balanced test file sharding.

Partitions `tests/**/test_*.py` into `N` deterministic buckets using greedy
longest-processing-time bin packing weighted by file byte size so each shard
collects only its ~1/N slice instead of importing all 540+ test files.
"""

from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def parse_shard(spec: str) -> tuple[int, int]:
    index, sep, total = spec.partition("/")
    try:
        k, n = int(index), int(total)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected K/N, got {spec!r}") from None
    if not sep or not 1 <= k <= n:
        raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, got {spec!r}")
    return k, n


def discover_test_files(root: Path = ROOT) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in (root / "tests").rglob("test_*.py")
        if p.is_file()
    )


def shard_files(files: list[str], k: int, n: int, *, root: Path = ROOT) -> list[str]:
    if not 1 <= k <= n:
        raise ValueError(f"invalid shard {k}/{n}")
    weighted = sorted(
        ((max(1, (root / rel).stat().st_size), rel) for rel in files),
        key=lambda item: (-item[0], item[1]),
    )
    loads = [0] * n
    buckets: list[list[str]] = [[] for _ in range(n)]
    for weight, rel in weighted:
        target = min(range(n), key=lambda idx: (loads[idx], idx))
        buckets[target].append(rel)
        loads[target] += weight
    return sorted(buckets[k - 1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List test files for shard K/N.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--shard", required=True, type=parse_shard, metavar="K/N")
    args = parser.parse_args(argv)
    k, n = args.shard
    files = discover_test_files(args.root)
    for rel in shard_files(files, k, n, root=args.root):
        print(rel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
