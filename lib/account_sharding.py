"""Smart account-to-device placement and sharding for medium/large fleets (Phase 4).

Supports three placement policies on Account:
- ``explicit``: keeps the operator-specified ``signed_in_on`` devices unchanged.
- ``all``: assigns the account to every enabled, non-draining device that lists
  the account's harness (and declares ``home`` for non-default accounts).
- ``shard``: deterministically assigns ``shard_count`` devices across the eligible
  fleet, preserving already-assigned healthy devices to minimize re-login churn
  while balancing new placements across the least-loaded machines.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence

from lib.machines_yml import EXTERNAL, Account, Device, MachinesConfig


def eligible_devices(config: MachinesConfig, account: Account) -> list[Device]:
    """Enabled, non-draining, non-placeholder devices that can host account."""
    if account.harness == EXTERNAL:
        return []
    result: list[Device] = []
    for device in config.devices:
        if not device.takes_new(account.harness):
            continue
        if device.account_for(account.harness) == account.id:
            continue
        if device.home is None:
            continue
        result.append(device)
    return result


def _tie_key(account_id: str, device_name: str) -> str:
    return hashlib.sha256(f"{account_id}\0{device_name}".encode("utf-8")).hexdigest()[:12]


def choose_devices(
    config: MachinesConfig,
    account: Account,
    *,
    loads: Mapping[str, int] | None = None,
) -> tuple[str, ...]:
    """Return the desired sorted device names for account under its placement policy."""
    if account.harness == EXTERNAL:
        return ()
    if account.placement == "explicit":
        return tuple(sorted(account.signed_in_on))

    eligible = eligible_devices(config, account)
    eligible_by_name = {device.name: device for device in eligible}
    if account.placement == "all":
        return tuple(sorted(eligible_by_name))

    # placement == "shard"
    target = account.shard_count or 1
    if target >= len(eligible):
        return tuple(sorted(eligible_by_name))

    counts = dict(loads or {})
    # Keep currently assigned eligible devices first to minimize sign-in churn.
    kept = sorted(
        (name for name in account.signed_in_on if name in eligible_by_name),
        key=lambda name: (counts.get(name, 0), -(eligible_by_name[name].slot_max or 0), _tie_key(account.id, name)),
    )
    selected = list(kept[:target])
    if len(selected) < target:
        remaining = [
            device.name
            for device in eligible
            if device.name not in selected
        ]
        remaining.sort(
            key=lambda name: (counts.get(name, 0), -(eligible_by_name[name].slot_max or 0), _tie_key(account.id, name))
        )
        selected.extend(remaining[: target - len(selected)])
    return tuple(sorted(selected))


def rebalance_plan(config: MachinesConfig) -> dict[str, tuple[str, ...]]:
    """Compute desired ``signed_in_on`` updates for every account with placement != 'explicit'."""
    by_harness: dict[str, Counter[str]] = {}
    for account in config.accounts:
        if account.harness == EXTERNAL or account.paused:
            continue
        counts = by_harness.setdefault(account.harness, Counter())
        if account.placement == "explicit":
            for device_name in account.signed_in_on:
                counts[device_name] += 1

    updates: dict[str, tuple[str, ...]] = {}
    for account in config.accounts:
        if account.harness == EXTERNAL or account.paused or account.placement == "explicit":
            continue
        counts = by_harness.setdefault(account.harness, Counter())
        desired = choose_devices(config, account, loads=counts)
        for device_name in desired:
            counts[device_name] += 1
        if frozenset(desired) != account.signed_in_on:
            updates[account.id] = desired
    return updates
