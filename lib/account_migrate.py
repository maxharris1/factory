"""Migrate legacy bare-HOME / default accounts to explicit isolated accounts in machines.yml."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from lib import account_settings, config_home
from lib.config_overlay import overlay_enabled, overlay_path, trial
from lib.machines_yml import (
    DEFAULT_ACCOUNT_IDS,
    Account,
    MachinesConfig,
    default_account,
    load_machines_yml,
)
from lib.schema import HARNESSES


@dataclass(frozen=True)
class MigrationPlan:
    added: tuple[Account, ...]
    updated_text: str


def plan_migrate_defaults(config: MachinesConfig, text: str) -> MigrationPlan:
    """Create explicit declared accounts for any implicit <harness>-default login on devices with `home`.

    Devices without `home` are skipped so the resulting machines.yml stays valid.
    """
    declared_ids = {account.id for account in config.accounts}
    by_harness: dict[str, list[str]] = {}
    for device in config.devices:
        if device.placeholder or device.home is None:
            continue
        for harness in HARNESSES:
            if harness not in device.harnesses:
                continue
            login = device.account_for(harness)
            if login == default_account(harness) and login not in declared_ids:
                by_harness.setdefault(harness, []).append(device.name)

    added: list[Account] = []
    new_text = text
    for harness, devices in sorted(by_harness.items()):
        account_id = f"{harness}-primary"
        suffix = 1
        while account_id in declared_ids or account_id in DEFAULT_ACCOUNT_IDS:
            suffix += 1
            account_id = f"{harness}-primary-{suffix}"
        declared_ids.add(account_id)
        account = Account(
            id=account_id,
            harness=harness,
            signed_in_on=frozenset(devices),
            max_jobs=2,
        )
        edited = account_settings.add_account(new_text, account)
        if edited is not None:
            new_text = edited
            added.append(account)
    return MigrationPlan(tuple(added), new_text)


def write(plan: MigrationPlan, machines: Path) -> Path:
    """Put `updated_text` in the overlay of `machines`, once the two load as
    one valid file. The caller holds config_move.settings_lock."""
    if not overlay_enabled():
        raise ValueError(f"{config_home.DISABLE_ENV} is set, so nothing reads {overlay_path(machines).name}")
    with trial(machines, plan.updated_text) as copy:
        config, findings = load_machines_yml(copy)
    if config is None:
        error = next((f.message for f in findings if f.severity == "error"), "invalid")
        raise ValueError(f"nothing written: with the new accounts, {error}")
    local = overlay_path(machines)
    mode = (local if local.is_file() else machines).stat().st_mode & 0o777
    config_home.write_file(local, plan.updated_text.encode("utf-8"), mode)
    return local
