"""Tests for lib/account_sharding.py: explicit, all, and deterministic shard placement."""

from __future__ import annotations

from pathlib import Path

from lib import account_sharding
from lib.machines_yml import load_machines_yml


FLEET = """\
orch_host: d1
accounts:
  - id: claude-explicit
    harness: claude
    placement: explicit
    signed_in_on: [d1]
    max_jobs: 2
  - id: claude-all
    harness: claude
    placement: all
    signed_in_on: [d1]
    max_jobs: 2
  - id: claude-shard-a
    harness: claude
    placement: shard
    shard_count: 2
    signed_in_on: [d2]
    max_jobs: 2
  - id: claude-shard-b
    harness: claude
    placement: shard
    shard_count: 2
    signed_in_on: [d1]
    max_jobs: 2
  - id: claude-paused
    harness: claude
    placement: all
    paused: true
    signed_in_on: [d1]
    max_jobs: 2
devices:
  - name: d1
    local: true
    slot_max: 4
    harnesses: {claude: claude-bot}
    home: /home/{bot}
  - name: d2
    tailscale_name: d2.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: d2-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: d3
    tailscale_name: d3.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: d3-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: d4-disabled
    tailscale_name: d4.example.ts.net
    enabled: false
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: d4-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: d5-nohome
    tailscale_name: d5.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: d5-{bot}
    factory_root: /srv/factory
"""


def _load(tmp_path: Path):
    p = tmp_path / "machines.yml"
    p.write_text(FLEET, encoding="utf-8")
    cfg, findings = load_machines_yml(p)
    assert cfg is not None
    assert [f for f in findings if f.severity == "error"] == []
    return cfg


def test_eligible_devices_excludes_disabled_and_nohome(tmp_path: Path) -> None:
    cfg = _load(tmp_path)
    acc = cfg.account("claude-all")
    assert acc is not None
    assert [d.name for d in account_sharding.eligible_devices(cfg, acc)] == ["d1", "d2", "d3"]


def test_choose_devices_explicit_all_and_shard_minimizes_churn(tmp_path: Path) -> None:
    cfg = _load(tmp_path)
    explicit = cfg.account("claude-explicit")
    all_acc = cfg.account("claude-all")
    shard_a = cfg.account("claude-shard-a")
    assert explicit is not None and all_acc is not None and shard_a is not None

    assert account_sharding.choose_devices(cfg, explicit) == ("d1",)
    assert account_sharding.choose_devices(cfg, all_acc) == ("d1", "d2", "d3")

    # Keeps d2 (already signed in) and adds 1 more eligible device.
    chosen = account_sharding.choose_devices(cfg, shard_a)
    assert len(chosen) == 2
    assert "d2" in chosen
    # Deterministic across repeated calls.
    assert account_sharding.choose_devices(cfg, shard_a) == chosen


def test_rebalance_plan_balances_load_and_ignores_explicit_and_paused(tmp_path: Path) -> None:
    cfg = _load(tmp_path)
    plan = account_sharding.rebalance_plan(cfg)
    assert "claude-explicit" not in plan
    assert "claude-paused" not in plan
    assert plan["claude-all"] == ("d1", "d2", "d3")
    assert len(plan["claude-shard-a"]) == 2 and "d2" in plan["claude-shard-a"]
    assert len(plan["claude-shard-b"]) == 2
    # Shard B should prefer least-loaded devices (d3 must be covered across the two shards).
    assert "d3" in set(plan["claude-shard-a"]) | set(plan["claude-shard-b"])
