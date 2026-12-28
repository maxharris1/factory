"""Tests for lib/account_migrate.py: promoting implicit <harness>-default logins to explicit accounts."""

from __future__ import annotations

from pathlib import Path

import pytest

from lib import account_migrate, cli
from lib.config_overlay import overlay_path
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


def test_migrate_defaults_writes_the_overlay_and_never_the_base_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], local_overlay
) -> None:
    base = tmp_path / "machines.yml"
    base.write_text(LEGACY_MACHINES, encoding="utf-8")
    local = overlay_path(base)
    local.write_text("# mine\n", encoding="utf-8")
    argv = ["accounts", "migrate-defaults", "--machines", str(base)]

    assert cli.main(argv) == 0
    assert "pass --apply to write machines.local.yml" in capsys.readouterr().out
    assert local.read_text(encoding="utf-8") == "# mine\n"

    assert cli.main([*argv, "--apply"]) == 0
    assert base.read_text(encoding="utf-8") == LEGACY_MACHINES
    assert local.read_text(encoding="utf-8").startswith("# mine\naccounts:\n")
    config, _ = load_machines_yml(base)
    assert config.account("claude-primary") and config.account("cursor-primary")

    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", "1")
    assert cli.main([*argv, "--apply"]) == 2
    assert "nothing reads machines.local.yml" in capsys.readouterr().err
