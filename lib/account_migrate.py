"""Migrate legacy bare-HOME / default accounts to explicit isolated accounts in machines.yml."""

from __future__ import annotations

from dataclasses import dataclass

from lib import account_settings
from lib.machines_yml import (
    DEFAULT_ACCOUNT_IDS,
    Account,
    MachinesConfig,
    default_account,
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
