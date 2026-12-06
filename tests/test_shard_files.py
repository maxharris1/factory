from __future__ import annotations

from pathlib import Path

import pytest

from scripts.shard_files import discover_test_files, parse_shard, shard_files

ROOT = Path(__file__).resolve().parents[1]


def test_file_shards_cover_every_test_file_exactly_once() -> None:
    all_files = discover_test_files(ROOT)
    assert len(all_files) > 100
    shards = [shard_files(all_files, k, 3, root=ROOT) for k in (1, 2, 3)]
    flattened = [rel for shard in shards for rel in shard]
    assert len(flattened) == len(all_files)
    assert set(flattened) == set(all_files)


def test_file_shards_balance_total_bytes_closely() -> None:
    all_files = discover_test_files(ROOT)
    sizes = [sum((ROOT / rel).stat().st_size for rel in shard_files(all_files, k, 3, root=ROOT)) for k in (1, 2, 3)]
    assert max(sizes) / min(sizes) < 1.05, sizes


@pytest.mark.parametrize("bad", ["0/3", "4/3", "1", "a/3", "1/0"])
def test_parse_shard_rejects_invalid_specs(bad: str) -> None:
    with pytest.raises(Exception):
        parse_shard(bad)
