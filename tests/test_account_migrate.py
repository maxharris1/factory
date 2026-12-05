"""Tests for lib/account_migrate.py: promoting implicit <harness>-default logins to explicit accounts."""

from __future__ import annotations

from pathlib import Path

from lib import account_migrate
from lib.machines_yml import load_machines_yml


LEGACY_MACHINES = """\
orch_host: box
devices:
  - name: box
    local: true
    slot_max: 2
    harnesses: {claude: claude-bot, cursor: cursor-bot}
    home: /home/{bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot, cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: nohome
    tailscale_name: nohome.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: nohome-{bot}
    factory_root: /srv/factory
"""


def test_plan_migrate_defaults_creates_explicit_accounts_and_valid_yaml(tmp_path: Path) -> None:
    p = tmp_path / "machines.yml"
    p.write_text(LEGACY_MACHINES, encoding="utf-8")
    cfg, findings = load_machines_yml(p)
    assert cfg is not None and [f for f in findings if f.severity == "error"] == []

    plan = account_migrate.plan_migrate_defaults(cfg, LEGACY_MACHINES)
    assert [(a.id, a.harness, sorted(a.signed_in_on)) for a in plan.added] == [
        ("claude-primary", "claude", ["box", "pc"]),
        ("cursor-primary", "cursor", ["box", "pc"]),
    ]

    p.write_text(plan.updated_text, encoding="utf-8")
    cfg2, findings2 = load_machines_yml(p)
    assert cfg2 is not None and [f for f in findings2 if f.severity == "error"] == []
    assert cfg2.account("claude-primary") is not None
    assert cfg2.account("cursor-primary") is not None
    # Skips device without home.
    assert "nohome" not in cfg2.account("claude-primary").signed_in_on

    # Re-running avoids colliding with existing *-primary IDs.
    plan2 = account_migrate.plan_migrate_defaults(cfg2, plan.updated_text)
    assert [a.id for a in plan2.added] == ["claude-primary-2", "cursor-primary-2"]
