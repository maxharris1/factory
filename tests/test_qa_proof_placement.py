from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from lib import qa_proof_placement as proof
from lib.machines_yml import Account, Device, MachinesConfig
from lib.qa_capabilities import MEASURED, UNAVAILABLE, UNVERIFIED


def _config(
    *,
    device_name: str = "mac",
    local: bool = False,
    ssh_alias: str | None = "factory-{bot}",
    bot: str = "claude-bot",
    ssh_user: str | None = "claude-bot",
    workdir_root: str | None = "/Users/{bot}/work",
    factory_root: str | None = "/Users/{bot}/factory",
    home: str | None = "/Users/{bot}",
    accounts: tuple[Account, ...] | None = None,
) -> tuple[MachinesConfig, Device]:
    device = Device(
        name=device_name,
        slot_max=2,
        harnesses={"claude": bot, "codex": "codex-bot"},
        local=local,
        workdir_root=workdir_root,
        ssh_alias=ssh_alias,
        factory_root=factory_root,
        ssh_user=ssh_user,
        home=home,
    )
    if accounts is None:
        accounts = (Account("claude-b", "claude", signed_in_on=(device_name,)),)
    return MachinesConfig(devices=(device,), accounts=accounts), device


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()
    return [row[0] for row in rows]


def _probes() -> dict[str, tuple[str, ...]]:
    return {"browser": ("playwright", "--version"), "docker": ("docker", "info")}


def _passing_receipt(
    requirement: proof.Requirement,
    environment: str,
    *,
    repo: str | None = None,
    harness: str = "claude",
    account: str = "claude-default",
    device: str = "mac",
    probe_digest: str | None = None,
    capabilities: dict[str, proof.CapabilityResult] | None = None,
    observed_at: float = 1000.0,
) -> proof.Receipt:
    return proof.Receipt(
        repo=requirement.repo if repo is None else repo,
        harness=harness,
        account=account,
        device=device,
        environment_digest=environment,
        probe_digest=requirement.probe_digest if probe_digest is None else probe_digest,
        capabilities=(
            {name: proof.CapabilityResult(MEASURED, 0) for name in requirement.probes}
            if capabilities is None
            else capabilities
        ),
        observed_at=observed_at,
    )


def test_receipt_is_bound_to_repo_runner_account_and_environment() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        assert _tables(conn) == []
        assert proof.get_requirement(conn, "MaxHarris1/Factory", "build") is None
        assert proof.load_requirements(conn) == {}
        assert proof.get_receipt(conn, "MaxHarris1/Factory", "claude", "claude-default", "mac") is None
        assert proof.withdraw(conn, "MaxHarris1/Factory", "build") is False
        assert _tables(conn) == []

        for bad_call in (
            lambda: proof.require(conn, "bad-repo", "build", _probes(), 60.0, "max", 100.0),
            lambda: proof.require(conn, "owner/repo", "qa", _probes(), 60.0, "max", 100.0),
            lambda: proof.require(conn, "owner/repo", "build", _probes(), 0.0, "max", 100.0),
            lambda: proof.require(conn, "owner/repo", "build", _probes(), 86401.0, "max", 100.0),
            lambda: proof.require(conn, "owner/repo", "build", _probes(), True, "max", 100.0),
            lambda: proof.probe_digest({}),
            lambda: proof.probe_digest({"browser": "playwright"}),
            lambda: proof.probe_digest({"browser": ("playwright", "a\x00b")}),
            lambda: proof.CapabilityResult("unknown"),
            lambda: proof.CapabilityResult(MEASURED, True),
        ):
            with pytest.raises(ValueError):
                bad_call()
        assert _tables(conn) == []

        conn.execute("BEGIN IMMEDIATE")
        proof.require(conn, "MaxHarris1/Factory", "build", _probes(), 300.0, "max", 100.0)
        conn.execute("ROLLBACK")
        assert _tables(conn) == []

        assert proof.probe_digest({"docker": ["docker", "info"], "browser": ["playwright", "--version"]}) == (
            proof.probe_digest(_probes())
        )

        req = proof.require(conn, "MaxHarris1/Factory", "build", _probes(), 300.0, "max", 100.0)
        assert _tables(conn) == [proof.REQUIREMENTS_TABLE]
        assert req.repo == "maxharris1/factory"
        assert proof.get_requirement(conn, "maxharris1/factory", "build") == req
        assert proof.load_requirements(conn) == {("maxharris1/factory", "build"): req}

        config, device = _config()
        env_default = proof.environment_digest(config, device, "claude", "claude-default")
        env_b = proof.environment_digest(config, device, "claude", "claude-b")
        assert env_default != env_b
        assert "/Users/" not in env_default and "/Users/" not in env_b

        for label, mutated_cfg, mutated_dev in [
            ("device", *_config(device_name="mac-2")),
            ("local", *_config(local=True)),
            ("ssh_alias", *_config(ssh_alias="other-{bot}")),
            ("bot", *_config(bot="claude-bot-2")),
            ("login", *_config(ssh_user="other-user")),
            ("workdir_root", *_config(workdir_root="/srv/{bot}/work")),
            ("factory_root", *_config(factory_root="/srv/{bot}/factory")),
            ("home", *_config(home="/srv/{bot}")),
        ]:
            assert proof.environment_digest(mutated_cfg, mutated_dev, "claude", "claude-default") != env_default, label

        with pytest.raises(ValueError):
            proof.environment_digest(config, device, "claude", "claude-missing")
        with pytest.raises(ValueError):
            proof.environment_digest(config, replace(device, home="/other/{bot}"), "claude", "claude-default")
        placeholder_cfg, placeholder_dev = _config(home=None)
        with pytest.raises(ValueError):
            proof.environment_digest(placeholder_cfg, placeholder_dev, "claude", "claude-b")

        r_default = _passing_receipt(
            req, env_default, repo="MaxHarris1/Factory", account="claude-default", observed_at=1000.0
        )
        r_b = _passing_receipt(req, env_b, repo="maxharris1/factory", account="claude-b", observed_at=1000.0)
        assert proof.store(conn, r_default) is True
        assert proof.store(conn, r_b) is True
        assert _tables(conn) == sorted([proof.REQUIREMENTS_TABLE, proof.RECEIPTS_TABLE])
        assert proof.get_receipt(conn, "MAXHARRIS1/FACTORY", "claude", "claude-default", "mac") == r_default
        assert proof.get_receipt(conn, "maxharris1/factory", "claude", "claude-b", "mac") == r_b
        assert proof.get_receipt(conn, "maxharris1/factory", "codex", "claude-default", "mac") is None

        older = _passing_receipt(req, env_default, account="claude-default", observed_at=999.0)
        assert proof.store(conn, older) is False
        assert proof.get_receipt(conn, "maxharris1/factory", "claude", "claude-default", "mac") == r_default

        revoked = _passing_receipt(
            req,
            env_default,
            account="claude-default",
            capabilities={
                "browser": proof.CapabilityResult(UNAVAILABLE, 1),
                "docker": proof.CapabilityResult(MEASURED, 0),
            },
            observed_at=1000.0,
        )
        assert proof.store(conn, revoked) is True
        assert proof.get_receipt(conn, "maxharris1/factory", "claude", "claude-default", "mac") == revoked
        assert proof.get_receipt(conn, "maxharris1/factory", "claude", "claude-b", "mac") == r_b

        assert proof.withdraw(conn, "MaxHarris1/Factory", "build") is True
        assert proof.withdraw(conn, "maxharris1/factory", "build") is False
        assert proof.get_requirement(conn, "maxharris1/factory", "build") is None
    finally:
        conn.close()


def test_assess_refuses_wrong_account_and_wrong_environment() -> None:
    config, device = _config()
    env_default = proof.environment_digest(config, device, "claude", "claude-default")
    env_b = proof.environment_digest(config, device, "claude", "claude-b")
    req = proof.Requirement("owner/repo", "build", _probes(), 300.0, "max", 100.0)
    receipt = _passing_receipt(req, env_default, account="claude-default", observed_at=1000.0)
    target = dict(harness="claude", account="claude-default", device="mac", environment=env_default, now=1000.0)

    assert proof.assess(req, receipt, **target) == proof.Verdict(True)
    assert proof.assess(req, None, **target) == proof.Verdict(False, reason="no receipt")
    assert proof.assess(req, _passing_receipt(req, env_default, repo="other/repo"), **target) == proof.Verdict(
        False, reason="wrong repo"
    )
    assert proof.assess(req, receipt, **{**target, "harness": "codex"}) == proof.Verdict(
        False, reason="wrong runner"
    )
    assert proof.assess(req, receipt, **{**target, "account": "claude-b", "environment": env_b}) == proof.Verdict(
        False, reason="wrong account"
    )
    assert proof.assess(req, receipt, **{**target, "device": "linux"}) == proof.Verdict(
        False, reason="wrong environment"
    )
    for mutated_cfg, mutated_dev in (
        _config(local=True),
        _config(ssh_alias="other-{bot}"),
        _config(bot="claude-bot-2"),
        _config(ssh_user="other-user"),
        _config(workdir_root="/srv/{bot}/work"),
        _config(factory_root="/srv/{bot}/factory"),
        _config(home="/srv/{bot}"),
    ):
        mutated_env = proof.environment_digest(mutated_cfg, mutated_dev, "claude", "claude-default")
        assert proof.assess(req, receipt, **{**target, "environment": mutated_env}) == proof.Verdict(
            False, reason="wrong environment"
        )
    assert proof.assess(req, receipt, **{**target, "environment": env_b}) == proof.Verdict(
        False, reason="wrong environment"
    )


def test_assess_refuses_stale_future_dated_and_changed_probe() -> None:
    config, device = _config()
    env_default = proof.environment_digest(config, device, "claude", "claude-default")
    req = proof.Requirement("owner/repo", "build", _probes(), 300.0, "max", 100.0)
    receipt = _passing_receipt(req, env_default, observed_at=1000.0)
    target = dict(harness="claude", account="claude-default", device="mac", environment=env_default, now=1000.0)

    assert proof.assess(req, receipt, **{**target, "now": 1300.0}) == proof.Verdict(True)
    assert proof.assess(req, receipt, **{**target, "now": 1301.0}) == proof.Verdict(False, reason="stale")
    for future_now in (999.9, float("nan"), float("inf"), float("-inf"), True):
        assert proof.assess(req, receipt, **{**target, "now": future_now}) == proof.Verdict(
            False, reason="dated in the future"
        )

    changed_argv = proof.Requirement(
        "owner/repo", "build", {"browser": ("playwright", "--help"), "docker": ("docker", "info")}, 300.0, "max", 101.0
    )
    changed_set = proof.Requirement(
        "owner/repo", "build", {"browser": ("playwright", "--version")}, 300.0, "max", 101.0
    )
    assert proof.assess(changed_argv, receipt, **target) == proof.Verdict(False, reason="probe changed")
    assert proof.assess(changed_set, receipt, **target) == proof.Verdict(False, reason="probe changed")

    unverified = _passing_receipt(req, env_default, capabilities={"docker": proof.CapabilityResult(UNVERIFIED)})
    assert proof.assess(req, unverified, **target) == proof.Verdict(
        False, missing=("browser", "docker"), reason="capability unverified"
    )
    unavailable = _passing_receipt(
        req,
        env_default,
        capabilities={"browser": proof.CapabilityResult(UNAVAILABLE, 1), "docker": proof.CapabilityResult(UNVERIFIED)},
    )
    assert proof.assess(req, unavailable, **target) == proof.Verdict(
        False, missing=("browser", "docker"), reason="capability unavailable"
    )
