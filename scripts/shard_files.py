#!/usr/bin/env python3
"""Pre-collection timing- and size-balanced test file sharding.

Partitions test files into `N` deterministic buckets using greedy longest-
processing-time (LPT) bin packing so each CI shard collects only its ~1/N slice.
With `--pytest-args`, individual mega-files (e.g. `tests/test_dashboard_http.py`)
are automatically split across shards via `--file-shard=FILE:J/M`, and shard 1's
fixed overhead (static checks + serial tests) is credited via `--shard1-overhead`.

Weighting order per test file:
1. Measured per-file duration in `tests/ci_timings.json` (when present).
2. Calibrated byte-size fallback (using the median bytes/sec of measured files,
   or `DEFAULT_BYTES_PER_SECOND` when no timing profile is present).

CLI modes:
- `--shard K/N [--files-from PATH|-]`             Print test files for shard K of N.
- `--shard K/N --pytest-args [...]`               Print pytest args (`--only-file=...`, `--file-shard=...`, `tests`).
- `--plan-shards [--files-from PATH|-]`           Print dynamic shard count 1..max.
- `--emit-timings JUNIT.xml [...]`                Emit `CI_TIMINGS_JSON={...}` from JUnit XML.
- `--update-timings INPUT [...]`                  Merge JUnit XML, JSON, or CI logs into `tests/ci_timings.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TIMINGS_REL = "tests/ci_timings.json"
DEFAULT_BYTES_PER_SECOND = 6800.0
MIN_FILE_SECONDS = 0.5
MIN_SPLIT_THRESHOLD_SECONDS = 60.0
CI_TIMINGS_PREFIX = "CI_TIMINGS_JSON="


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


def discover_test_files(root: Path = ROOT) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in (root / "tests").rglob("test_*.py")
        if p.is_file()
    )


def load_timings(path: Path | None) -> dict[str, float]:
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, (int, float)) and not isinstance(value, bool):
            val = float(value)
            if math.isfinite(val) and val > 0:
                out[key] = val
    return out


def estimate_bytes_per_second(timings: Mapping[str, float], *, root: Path = ROOT) -> float:
    rates: list[float] = []
    for rel, seconds in timings.items():
        if seconds <= 0:
            continue
        path = root / rel
        if path.is_file():
            size = path.stat().st_size
            if size > 0:
                rates.append(size / seconds)
    if len(rates) >= 10:
        return max(100.0, float(statistics.median(rates)))
    return DEFAULT_BYTES_PER_SECOND


def file_weights(
    files: Sequence[str],
    *,
    root: Path = ROOT,
    timings: Mapping[str, float] | None = None,
) -> dict[str, float]:
    resolved_timings = load_timings(root / DEFAULT_TIMINGS_REL) if timings is None else dict(timings)
    bps = estimate_bytes_per_second(resolved_timings, root=root)
    weights: dict[str, float] = {}
    for rel in files:
        recorded = resolved_timings.get(rel)
        if recorded is not None and recorded > 0:
            weights[rel] = float(recorded)
            continue
        path = root / rel
        size = max(1, path.stat().st_size) if path.is_file() else 1
        weights[rel] = max(MIN_FILE_SECONDS, size / bps)
    return weights


def shard_files(
    files: Sequence[str],
    k: int,
    n: int,
    *,
    root: Path = ROOT,
    timings: Mapping[str, float] | None = None,
    shard1_overhead: float = 0.0,
) -> list[str]:
    if not 1 <= k <= n:
        raise ValueError(f"invalid shard {k}/{n}")
    unique = sorted(dict.fromkeys(files))
    weights = file_weights(unique, root=root, timings=timings)
    weighted = sorted(
        ((weights[rel], rel) for rel in unique),
        key=lambda item: (-item[0], item[1]),
    )
    loads = [0.0] * n
    if n > 1 and shard1_overhead > 0:
        loads[0] = float(shard1_overhead)
    buckets: list[list[str]] = [[] for _ in range(n)]
    for weight, rel in weighted:
        target = min(range(n), key=lambda idx: (loads[idx], idx))
        buckets[target].append(rel)
        loads[target] += weight
    return sorted(buckets[k - 1])


def shard_plan(
    files: Sequence[str],
    k: int,
    n: int,
    *,
    root: Path = ROOT,
    timings: Mapping[str, float] | None = None,
    shard1_overhead: float = 0.0,
    split_threshold: float | None = None,
) -> tuple[list[str], list[str]]:
    """Return `(files, file_shard_specs)` for shard `k/n`, splitting mega-files
    whose weight exceeds `split_threshold` across multiple shards using
    `tests/shard.py`'s `--file-shard=FILE:J/M` option."""
    if not 1 <= k <= n:
        raise ValueError(f"invalid shard {k}/{n}")
    unique = sorted(dict.fromkeys(files))
    if n == 1:
        return unique, []
    weights = file_weights(unique, root=root, timings=timings)
    overhead = max(0.0, float(shard1_overhead))
    total = sum(weights.values()) + overhead
    threshold = (
        float(split_threshold)
        if split_threshold is not None
        else max(MIN_SPLIT_THRESHOLD_SECONDS, min(120.0, (total / n) * 0.65))
    )
    items: list[tuple[float, str, int | None, int | None]] = []
    for rel in unique:
        w = weights[rel]
        if threshold > 0 and w > threshold:
            parts = min(n, max(2, math.ceil(w / threshold)))
            slice_w = w / parts
            for j in range(1, parts + 1):
                items.append((slice_w, rel, j, parts))
        else:
            items.append((w, rel, None, None))

    items.sort(key=lambda item: (-item[0], item[1], item[2] or 0))
    loads = [0.0] * n
    loads[0] = overhead
    bucket_files: list[list[str]] = [[] for _ in range(n)]
    bucket_specs: list[list[str]] = [[] for _ in range(n)]
    bucket_seen: list[set[str]] = [set() for _ in range(n)]

    for weight, rel, part_idx, part_total in items:
        candidates = [idx for idx in range(n) if rel not in bucket_seen[idx]] or list(range(n))
        target = min(candidates, key=lambda idx: (loads[idx], idx))
        bucket_files[target].append(rel)
        bucket_seen[target].add(rel)
        if part_idx is not None and part_total is not None:
            bucket_specs[target].append(f"{rel}:{part_idx}/{part_total}")
        loads[target] += weight

    return sorted(bucket_files[k - 1]), sorted(bucket_specs[k - 1])


def plan_shard_count(
    files: Sequence[str],
    *,
    root: Path = ROOT,
    timings: Mapping[str, float] | None = None,
    target_seconds: float = 180.0,
    max_shards: int = 6,
    shard1_overhead: float = 0.0,
    allow_split: bool = False,
) -> int:
    if max_shards < 1:
        raise ValueError(f"max_shards must be >= 1, got {max_shards}")
    if target_seconds <= 0:
        raise ValueError(f"target_seconds must be > 0, got {target_seconds}")
    unique = sorted(dict.fromkeys(files))
    if not unique:
        return 1
    weights = file_weights(unique, root=root, timings=timings)
    total = sum(weights.values())
    overhead = max(0.0, float(shard1_overhead))
    desired = math.ceil((total + overhead) / target_seconds)
    if desired <= 1:
        return 1
    cap = max_shards if allow_split else min(max_shards, len(unique))
    return max(1, min(cap, desired))


def _resolve_testcase_file(
    file_attr: str | None,
    classname: str | None,
    known_files: set[str],
) -> str | None:
    if file_attr:
        normalized = file_attr.replace("\\", "/").lstrip("./")
        if normalized in known_files:
            return normalized
    if classname:
        parts = classname.split(".")
        for end in range(len(parts), 0, -1):
            candidate = "/".join(parts[:end]) + ".py"
            if candidate in known_files:
                return candidate
    return None


def extract_timings_from_junit(
    paths: Sequence[Path],
    *,
    root: Path = ROOT,
    workers: int = 4,
    file_shards: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, float]:
    if workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")
    known_files = set(discover_test_files(root))
    totals: dict[str, float] = {}
    for path in paths:
        tree = ET.parse(path)
        for case in tree.getroot().iter("testcase"):
            rel = _resolve_testcase_file(case.attrib.get("file"), case.attrib.get("classname"), known_files)
            if rel is None:
                continue
            try:
                sec = float(case.attrib.get("time", "0"))
            except ValueError:
                continue
            if math.isfinite(sec) and sec >= 0:
                totals[rel] = totals.get(rel, 0.0) + sec
    multipliers = {rel: total_parts for rel, (_, total_parts) in (file_shards or {}).items()}
    return {
        rel: round(max(MIN_FILE_SECONDS, (total * multipliers.get(rel, 1)) / workers), 2)
        for rel, total in sorted(totals.items())
    }


def extract_timings_from_text(text: str) -> dict[str, float]:
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        try:
            raw = json.loads(stripped)
        except ValueError:
            raw = None
        if isinstance(raw, dict):
            return {
                k: float(v)
                for k, v in raw.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            }
    samples: dict[str, list[float]] = {}
    for line in text.splitlines():
        idx = line.find(CI_TIMINGS_PREFIX)
        if idx < 0:
            continue
        payload = line[idx + len(CI_TIMINGS_PREFIX) :].strip()
        try:
            raw = json.loads(payload)
        except ValueError:
            continue
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                    samples.setdefault(key, []).append(float(value))
    return {key: round(statistics.mean(vals), 2) for key, vals in samples.items()}


def merge_timings(
    existing: Mapping[str, float],
    measured: Mapping[str, float],
    *,
    valid_files: set[str] | None = None,
    alpha: float = 0.5,
) -> dict[str, float]:
    out: dict[str, float] = {}
    keys = set(existing) | set(measured)
    for rel in sorted(keys):
        if valid_files is not None and rel not in valid_files:
            continue
        old = existing.get(rel)
        new = measured.get(rel)
        if old is not None and new is not None:
            val = alpha * new + (1.0 - alpha) * old
        elif new is not None:
            val = new
        else:
            assert old is not None
            val = old
        out[rel] = round(max(MIN_FILE_SECONDS, float(val)), 2)
    return out


def _read_file_list(source: str | None, *, root: Path) -> list[str]:
    if source is None:
        return discover_test_files(root)
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Timing- and size-balanced pytest file sharding.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--timings", type=Path, default=None, help="Path to ci_timings.json (defaults to <root>/tests/ci_timings.json)")
    parser.add_argument("--files-from", default=None, help="Read newline-separated test files from PATH or '-' (stdin)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--shard", type=parse_shard, metavar="K/N", help="List test files (or pytest args) for shard K of N")
    mode.add_argument("--plan-shards", action="store_true", help="Print dynamic shard count for the file list")
    mode.add_argument("--emit-timings", nargs="+", metavar="JUNIT_XML", help="Emit CI_TIMINGS_JSON line from JUnit XML")
    mode.add_argument("--update-timings", nargs="+", metavar="INPUT", help="Merge JUnit XML / JSON / CI logs into ci_timings.json")
    parser.add_argument("--pytest-args", action="store_true", help="With --shard, split mega-files and emit `--file-shard=...` and `--only-file=...` args")
    parser.add_argument("--shard1-overhead", type=float, default=0.0, help="Fixed seconds reserved on shard 1 (static checks + serial tests) when N > 1")
    parser.add_argument("--split-threshold", type=float, default=None, help="Override mega-file split threshold in seconds for --pytest-args")
    parser.add_argument("--allow-split", action="store_true", help="With --plan-shards, allow shard count to exceed file count when mega-files can be split")
    parser.add_argument("--file-shard", action="append", type=parse_file_shard, default=[], metavar="FILE:K/N", help="With --emit-timings, scale split file's JUnit sum by N")
    parser.add_argument("--target-seconds", type=float, default=180.0, help="Target wall seconds per shard for --plan-shards")
    parser.add_argument("--max-shards", type=int, default=6, help="Maximum shard count for --plan-shards")
    parser.add_argument("--workers", type=int, default=4, help="xdist worker count used when converting JUnit durations")
    args = parser.parse_args(argv)

    timings_path = args.timings if args.timings is not None else args.root / DEFAULT_TIMINGS_REL
    timings = load_timings(timings_path)

    if args.shard is not None:
        k, n = args.shard
        files = _read_file_list(args.files_from, root=args.root)
        if args.pytest_args:
            selected_files, specs = shard_plan(
                files,
                k,
                n,
                root=args.root,
                timings=timings,
                shard1_overhead=args.shard1_overhead,
                split_threshold=args.split_threshold,
            )
            for spec in specs:
                print(f"--file-shard={spec}")
            for rel in selected_files:
                print(f"--only-file={rel}")
            if selected_files:
                print("tests")
        else:
            for rel in shard_files(
                files,
                k,
                n,
                root=args.root,
                timings=timings,
                shard1_overhead=args.shard1_overhead,
            ):
                print(rel)
        return 0

    if args.plan_shards:
        files = _read_file_list(args.files_from, root=args.root)
        print(
            plan_shard_count(
                files,
                root=args.root,
                timings=timings,
                target_seconds=args.target_seconds,
                max_shards=args.max_shards,
                shard1_overhead=args.shard1_overhead,
                allow_split=args.allow_split,
            )
        )
        return 0

    if args.emit_timings:
        file_shards = {rel: (fk, fn) for rel, fk, fn in args.file_shard}
        measured = extract_timings_from_junit(
            [Path(p) for p in args.emit_timings],
            root=args.root,
            workers=args.workers,
            file_shards=file_shards,
        )
        print(CI_TIMINGS_PREFIX + json.dumps(measured, sort_keys=True, separators=(",", ":")))
        return 0

    measured_all: dict[str, float] = {}
    junit_paths: list[Path] = []
    for item in args.update_timings:
        if item == "-":
            measured_all.update(extract_timings_from_text(sys.stdin.read()))
            continue
        p = Path(item)
        if p.suffix.lower() == ".xml":
            junit_paths.append(p)
        else:
            measured_all.update(extract_timings_from_text(p.read_text(encoding="utf-8", errors="ignore")))
    if junit_paths:
        measured_all.update(extract_timings_from_junit(junit_paths, root=args.root, workers=args.workers))
    merged = merge_timings(timings, measured_all, valid_files=set(discover_test_files(args.root)))
    timings_path.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Updated {timings_path} with {len(merged)} test file timings ({len(measured_all)} newly measured).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
