from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.shard_files import (
    CI_TIMINGS_PREFIX,
    discover_test_files,
    extract_timings_from_junit,
    extract_timings_from_text,
    main,
    merge_timings,
    parse_shard,
    plan_shard_count,
    shard_files,
)

ROOT = Path(__file__).resolve().parents[1]


def test_file_shards_cover_every_test_file_exactly_once() -> None:
    all_files = discover_test_files(ROOT)
    assert len(all_files) > 100
    shards = [shard_files(all_files, k, 6, root=ROOT) for k in range(1, 7)]
    flattened = [rel for shard in shards for rel in shard]
    assert len(flattened) == len(all_files)
    assert set(flattened) == set(all_files)


def test_file_shards_balance_total_bytes_closely_without_timings() -> None:
    all_files = discover_test_files(ROOT)
    sizes = [
        sum((ROOT / rel).stat().st_size for rel in shard_files(all_files, k, 6, root=ROOT, timings={}))
        for k in range(1, 7)
    ]
    assert max(sizes) / min(sizes) < 1.05, sizes


def test_file_shards_balance_measured_durations_over_byte_size(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    files: list[str] = []
    timings: dict[str, float] = {}
    # Make small files slow and large files fast to verify timings override byte size.
    for idx in range(12):
        rel = f"tests/test_case_{idx:02d}.py"
        (tmp_path / rel).write_text("x" * (1000 if idx < 4 else 50000), encoding="utf-8")
        files.append(rel)
        timings[rel] = 60.0 if idx < 4 else 5.0

    buckets = [shard_files(files, k, 4, root=tmp_path, timings=timings) for k in range(1, 5)]
    loads = [sum(timings[rel] for rel in bucket) for bucket in buckets]
    assert max(loads) == pytest.approx(70.0)
    assert min(loads) == pytest.approx(70.0)


def test_plan_shard_count_scales_proportionally_and_clamps(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    files = []
    for idx in range(10):
        rel = f"tests/test_mod_{idx}.py"
        (tmp_path / rel).write_text("x" * 100, encoding="utf-8")
        files.append(rel)

    assert plan_shard_count([], root=tmp_path, timings={}) == 1
    assert plan_shard_count(files[:1], root=tmp_path, timings={files[0]: 900.0}, target_seconds=180.0, max_shards=6) == 1
    assert (
        plan_shard_count(files[:3], root=tmp_path, timings={f: 50.0 for f in files[:3]}, target_seconds=180.0, max_shards=6)
        == 1
    )
    assert (
        plan_shard_count(files[:6], root=tmp_path, timings={f: 90.0 for f in files[:6]}, target_seconds=180.0, max_shards=6)
        == 3
    )
    assert (
        plan_shard_count(files, root=tmp_path, timings={f: 200.0 for f in files}, target_seconds=180.0, max_shards=6)
        == 6
    )


def test_junit_extraction_and_ewma_merge_update_timings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_alpha.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "test_beta.py").write_text("def test_b(): pass\n", encoding="utf-8")
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite tests="3">'
        '<testcase classname="tests.test_alpha" name="test_a1" time="12.0"/>'
        '<testcase classname="tests.test_alpha.TestGroup" name="test_a2" time="8.0"/>'
        '<testcase classname="tests.test_beta" file="tests/test_beta.py" name="test_b1" time="40.0"/>'
        '<testcase classname="tests.test_deleted" name="test_old" time="99.0"/>'
        "</testsuite>",
        encoding="utf-8",
    )

    extracted = extract_timings_from_junit([junit], root=tmp_path, workers=4)
    assert extracted == {"tests/test_alpha.py": 5.0, "tests/test_beta.py": 10.0}

    assert main(["--root", str(tmp_path), "--emit-timings", str(junit), "--workers", "4"]) == 0
    emitted = capsys.readouterr().out.strip()
    assert emitted.startswith(CI_TIMINGS_PREFIX)
    assert extract_timings_from_text(f"some prefix {emitted}\n") == extracted

    merged = merge_timings(
        {"tests/test_alpha.py": 15.0, "tests/test_gone.py": 20.0},
        extracted,
        valid_files={"tests/test_alpha.py", "tests/test_beta.py"},
        alpha=0.5,
    )
    assert merged == {"tests/test_alpha.py": 10.0, "tests/test_beta.py": 10.0}

    timings_file = tmp_path / "tests" / "ci_timings.json"
    timings_file.write_text(json.dumps({"tests/test_alpha.py": 15.0, "tests/test_gone.py": 20.0}), encoding="utf-8")
    assert main(["--root", str(tmp_path), "--update-timings", str(junit), "--workers", "4"]) == 0
    assert json.loads(timings_file.read_text(encoding="utf-8")) == {
        "tests/test_alpha.py": 10.0,
        "tests/test_beta.py": 10.0,
    }


def test_cli_files_from_and_plan_shards(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "tests").mkdir()
    subset = []
    for idx in range(4):
        rel = f"tests/test_sub_{idx}.py"
        (tmp_path / rel).write_text("x" * 100, encoding="utf-8")
        subset.append(rel)
    list_file = tmp_path / "selected.txt"
    list_file.write_text("\n".join(subset) + "\n", encoding="utf-8")
    timings_file = tmp_path / "tests" / "ci_timings.json"
    timings_file.write_text(json.dumps({rel: 100.0 for rel in subset}), encoding="utf-8")

    assert main(["--root", str(tmp_path), "--files-from", str(list_file), "--plan-shards", "--target-seconds", "180"]) == 0
    assert capsys.readouterr().out.strip() == "3"

    seen: list[str] = []
    for k in (1, 2, 3):
        assert main(["--root", str(tmp_path), "--files-from", str(list_file), "--shard", f"{k}/3"]) == 0
        seen.extend(line for line in capsys.readouterr().out.splitlines() if line.strip())
    assert sorted(seen) == sorted(subset)


@pytest.mark.parametrize("bad", ["0/3", "4/3", "1", "a/3", "1/0"])
def test_parse_shard_rejects_invalid_specs(bad: str) -> None:
    with pytest.raises(Exception):
        parse_shard(bad)
