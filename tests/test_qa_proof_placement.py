from __future__ import annotations

import os
import pwd
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from lib import account_doctor, cloud_dev, dashboard, job_state, placed_run, process_tree
from lib import qa_proof_placement as proof
from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool, link_drop_detail, orphan_slot
from lib.dispatcher import BASE_UPDATE_GRACE_SECONDS
from lib.factory_md import HOST_CAPABILITIES
from lib.machines_yml import Account, Device, MachinesConfig, load_machines_yml
from lib.qa_capabilities import MEASURED, UNAVAILABLE, UNVERIFIED
from lib.queue import JobRequest, QueueError, SQLiteJobQueue
from lib.remote import SSH_UNREACHABLE, Exchanged
from tests import test_cloud_dev as cloud
from tests import test_dispatch_failover as failover
from tests.merge_queue_support import REPO, Board, sha
from tests.test_dispatcher import READY, comment
from tests.test_pinned_placement import FREE, PINNED, dispatcher_for, enqueue, state
from tests.test_remote_start import FakeTransport, config_of, machines_file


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


ME = pwd.getpwuid(os.geteuid()).pw_name


class _LocalShellTransport:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[list[str]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        raise AssertionError("measure must use exchange")

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.calls.append(list(argv))
        done = subprocess.run(
            ["bash", "-c", argv[-1]],
            env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
            input=input,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return Exchanged(done.returncode, done.stdout, done.stderr.decode())


class _CannedTransport(_LocalShellTransport):
    def __init__(self, reply: Exchanged) -> None:
        super().__init__(Path("/"))
        self.reply = reply

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.calls.append(list(argv))
        return self.reply


def _target(home: Path | str, login: str = ME, **changes: object) -> tuple[MachinesConfig, Device]:
    _, device = _config(ssh_user=login, home=str(home))
    names = ("claude", "codex", "cursor", "gemini")
    device = replace(device, harnesses={name: f"{name}-bot" for name in names}, **changes)
    accounts = tuple(Account(f"{name}-b", name, signed_in_on=("mac",)) for name in names)
    return MachinesConfig(devices=(device,), accounts=accounts), device


def _requirement(probes: Mapping[str, tuple[str, ...]] | None = None) -> proof.Requirement:
    return proof.Requirement("owner/repo", "build", probes or _probes(), 300.0, "max", 100.0)


def _recording_probes(seen: Path) -> dict[str, tuple[str, ...]]:
    names = "HOME CLAUDE_CONFIG_DIR ANTHROPIC_API_KEY GEMINI_API_KEY GEMINI_CLI_HOME"
    record = f'echo s3cret; echo s3cret >&2; for n in {names}; do echo "$n=${{!n-unset}}"; done > "$1"'
    return {"it's a browser": ("bash", "-c", record, "x", str(seen)), "docker": ("bash", "-c", "echo s3cret; exit 7")}


UNPROVEN = {name: proof.CapabilityResult(UNVERIFIED) for name in _probes()}


def test_measure_runs_as_the_account_and_rejects_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_home, gemini_home = (f"{tmp_path}/.factory-accounts/{name}-b" for name in ("claude", "gemini"))
    tokens = {
        "ANTHROPIC_API_KEY": "s3cret",
        "GEMINI_API_KEY": "s3cret",
        "GEMINI_CLI_HOME": "/elsewhere",
        "CLAUDE_CONFIG_DIR": claude_home,
    }
    (tmp_path / ".bash_profile").write_text(
        "echo profile noise\n" + "".join(f"export {name}={value}\n" for name, value in tokens.items())
    )
    for name, value in tokens.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = tmp_path / "seen"
    req = _requirement(_recording_probes(seen))
    measured = {"it's a browser": proof.CapabilityResult(MEASURED, 0), "docker": proof.CapabilityResult(UNAVAILABLE, 7)}
    expected = {
        ("claude", "claude-b"): {"CLAUDE_CONFIG_DIR": claude_home, "ANTHROPIC_API_KEY": "unset", "HOME": str(tmp_path)},
        ("gemini", "gemini-b"): {"HOME": gemini_home, "GEMINI_API_KEY": "unset", "GEMINI_CLI_HOME": "unset"},
        ("claude", "claude-default"): {"CLAUDE_CONFIG_DIR": "unset", "ANTHROPIC_API_KEY": "unset", "HOME": str(tmp_path)},
    }

    for route in ("ssh", "local"):
        changes = {"local": True, "ssh_alias": None} if route == "local" else {}
        for (harness, account), environment in expected.items():
            shell = _LocalShellTransport(tmp_path)
            config, device = _target(tmp_path, **changes)
            receipt = proof.measure(shell, config, req, harness, account, device, 1000.0)
            digest = proof.environment_digest(config, device, harness, account)
            assert receipt == proof.Receipt(
                "owner/repo", harness, account, "mac", digest, req.probe_digest, measured, 1000.0
            )
            assert "s3cret" not in repr(receipt)
            recorded = dict(line.split("=", 1) for line in seen.read_text().splitlines())
            assert environment.items() <= recorded.items(), (route, account)
            seen.unlink()
            if route == "local":
                assert shell.calls == []
            else:
                [argv] = shell.calls
                assert argv[argv.index("-l") + 1 : -1] == [ME, "--", f"factory-{harness}-bot"]

            config, device = _target(tmp_path, "someone-else", **changes)
            refused = proof.measure(shell, config, req, harness, account, device, 1000.0)
            assert set(refused.capabilities.values()) == {proof.CapabilityResult(UNVERIFIED)}
            assert not seen.exists()

    config, device = _target(tmp_path)
    passing = _requirement({"browser": ("true",)})
    receipt = proof.measure(_LocalShellTransport(tmp_path), config, passing, "claude", "claude-b", device, 1000.0)
    for account, verdict in (
        ("claude-b", proof.Verdict(True)),
        ("claude-default", proof.Verdict(False, reason="wrong account")),
    ):
        environment = proof.environment_digest(config, device, "claude", account)
        assert verdict == proof.assess(
            passing, receipt, harness="claude", account=account, device="mac", environment=environment, now=1000.0
        )


@pytest.mark.parametrize("route", ["ssh", "local"])
@pytest.mark.parametrize(
    ("harness", "leaked"),
    [
        ("claude", "CLAUDE_CONFIG_DIR"),
        ("claude", "HOME"),
        ("claude", "XDG_CONFIG_HOME"),
        ("claude", "ANTHROPIC_API_KEY"),
        ("codex", "CODEX_HOME"),
        ("cursor", "CURSOR_CONFIG_DIR"),
        ("gemini", "HOME"),
        ("gemini", "GEMINI_CLI_HOME"),
        ("gemini", "XDG_CONFIG_HOME"),
    ],
)
def test_measure_never_credits_the_default_login_with_another_accounts_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, harness: str, leaked: str
) -> None:
    config, device = _target(tmp_path, **({"local": True, "ssh_alias": None} if route == "local" else {}))
    other = Path(config.account_home("mac", harness, f"{harness}-b") or "")
    other.mkdir(parents=True)
    (other / "browser-ok").touch()
    if route == "local":
        monkeypatch.setenv(leaked, str(other))
    else:
        (tmp_path / ".bash_profile").write_text(f"export {leaked}='{other}'\n")
    req = _requirement({"browser": ("/bin/sh", "-c", f'test -f "${{{leaked}:-$HOME}}/browser-ok"')})
    account = f"{harness}-default"
    environment = proof.environment_digest(config, device, harness, account)

    def verdict() -> tuple[proof.CapabilityResult, bool]:
        receipt = proof.measure(_LocalShellTransport(tmp_path), config, req, harness, account, device, 1000.0)
        assessed = proof.assess(
            req, receipt, harness=harness, account=account, device="mac", environment=environment, now=1000.0
        )
        return receipt.capabilities["browser"], assessed.ok

    assert verdict() == (proof.CapabilityResult(UNAVAILABLE, 1), False)
    (tmp_path / "browser-ok").touch()
    assert verdict() == (proof.CapabilityResult(MEASURED, 0), True)


@pytest.mark.parametrize("route", ["ssh", "local"])
def test_measure_binds_each_account_to_its_own_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    config, device = _target(tmp_path, **({"local": True, "ssh_alias": None} if route == "local" else {}))
    stray = tmp_path / ".factory-accounts" / "gemini-b"
    stray.mkdir(parents=True)
    if route == "local":
        monkeypatch.setenv("HOME", str(stray))
    else:
        (tmp_path / ".bash_profile").write_text(f"export HOME='{stray}'\n")
    seen = tmp_path / "seen"
    record = 'echo "$HOME ${CLAUDE_CONFIG_DIR-unset}" > "$1"'
    req = _requirement({"browser": ("/bin/sh", "-c", record, "x", str(seen))})
    for account, bound in (("claude-default", "unset"), ("claude-b", f"{tmp_path}/.factory-accounts/claude-b")):
        receipt = proof.measure(_LocalShellTransport(tmp_path), config, req, "claude", account, device, 1000.0)
        assert receipt.capabilities == {"browser": proof.CapabilityResult(MEASURED, 0)}
        assert seen.read_text() == f"{tmp_path} {bound}\n"

    login_home = pwd.getpwuid(os.geteuid()).pw_dir
    device = replace(device, home=None)
    config = replace(config, devices=(device,))
    proof.measure(_LocalShellTransport(tmp_path), config, req, "claude", "claude-default", device, 1000.0)
    assert seen.read_text() == f"{login_home} unset\n"


def test_measure_treats_awkward_probe_words_as_a_program_name(tmp_path: Path) -> None:
    config, device = _target(tmp_path)
    req = _requirement({word: (word,) for word in ("A=b", "then", "it's", "true; true")})
    receipt = proof.measure(_LocalShellTransport(tmp_path), config, req, "claude", "claude-b", device, 1000.0)
    assert receipt.capabilities == dict.fromkeys(req.probes, proof.CapabilityResult(UNAVAILABLE, 127))


def test_measure_refuses_when_the_profile_pins_a_token(tmp_path: Path) -> None:
    (tmp_path / ".bash_profile").write_text("readonly ANTHROPIC_API_KEY=other\n")
    config, device = _target(tmp_path)
    seen = tmp_path / "seen"
    req = _requirement({"browser": ("touch", str(seen)), "docker": ("true",)})
    receipt = proof.measure(_LocalShellTransport(tmp_path), config, req, "claude", "claude-b", device, 1000.0)
    assert receipt.capabilities == UNPROVEN
    assert not seen.exists()


GOOD = b"noise\nORCH-PROOF-BEGIN\nORCH-PROOF-USER bot\nORCH-PROOF-CAP 0 0\nORCH-PROOF-CAP 1 0\nORCH-PROOF-END\n"


def test_measure_reads_only_a_whole_frame_from_the_right_user() -> None:
    config, device = _target("/home/bot", "bot")

    def capabilities(reply: Exchanged) -> Mapping[str, proof.CapabilityResult]:
        return proof.measure(
            _CannedTransport(reply), config, _requirement(), "claude", "claude-b", device, 1000.0
        ).capabilities

    both = dict.fromkeys(_probes(), proof.CapabilityResult(MEASURED, 0))
    assert capabilities(Exchanged(0, GOOD, "")) == both
    assert capabilities(Exchanged(0, GOOD.replace(b"\n", b"\r\n"), "")) == both
    for label, reply in {
        "timed out": Exchanged(0, GOOD, "", timed_out=True),
        "unreachable": Exchanged(SSH_UNREACHABLE, GOOD, ""),
        "isolation failed": Exchanged(125, GOOD, ""),
        "empty": Exchanged(0, b"", ""),
        "other user": Exchanged(0, GOOD.replace(b"USER bot", b"USER other"), ""),
        "user prefix": Exchanged(0, GOOD.replace(b"USER bot", b"USER bot2"), ""),
        "no user": Exchanged(0, GOOD.replace(b"ORCH-PROOF-USER bot\n", b""), ""),
        "two users": Exchanged(0, GOOD.replace(b"USER bot\n", b"USER bot\nORCH-PROOF-USER bot\n"), ""),
        "no begin": Exchanged(0, GOOD.replace(b"ORCH-PROOF-BEGIN\n", b""), ""),
        "no end": Exchanged(0, GOOD.replace(b"ORCH-PROOF-END\n", b""), ""),
        "two frames": Exchanged(0, GOOD + GOOD, ""),
        "end first": Exchanged(0, b"ORCH-PROOF-END\n" + GOOD.replace(b"ORCH-PROOF-END\n", b""), ""),
        "missing result": Exchanged(0, GOOD.replace(b"ORCH-PROOF-CAP 1 0\n", b""), ""),
        "repeated result": Exchanged(0, GOOD.replace(b"CAP 1 0", b"CAP 0 0"), ""),
        "extra result": Exchanged(0, GOOD.replace(b"CAP 1 0\n", b"CAP 1 0\nORCH-PROOF-CAP 2 0\n"), ""),
        "bad code": Exchanged(0, GOOD.replace(b"CAP 1 0", b"CAP 1 x"), ""),
        "stray line": Exchanged(0, GOOD.replace(b"ORCH-PROOF-END", b"stray\nORCH-PROOF-END"), ""),
    }.items():
        assert capabilities(reply) == UNPROVEN, label


def test_measure_without_a_usable_route_or_input_runs_nothing() -> None:
    req = _requirement()
    shell = _CannedTransport(Exchanged(0, GOOD, ""))
    for changes in ({"ssh_alias": None}, {"placeholders": ("ssh_alias",)}, {"placeholders": ("home",), "local": True}):
        config, device = _target("/home/bot", "bot", **changes)
        receipt = proof.measure(shell, config, req, "claude", "claude-b", device, 1000.0, current_user=lambda: "bot")
        assert receipt.capabilities == UNPROVEN
    config, device = _target("/home/bot", "bot")
    for bad in (True, 0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            proof.measure(shell, config, req, "claude", "claude-b", device, 1000.0, timeout=bad)
    with pytest.raises(ValueError):
        proof.measure(shell, config, req, "claude", "claude-b", device, float("nan"))
    with pytest.raises(ValueError):
        proof.measure(shell, config, req, "claude", "claude-missing", device, 1000.0)
    with pytest.raises(TypeError):
        proof.measure(shell, config, _probes(), "claude", "claude-b", device, 1000.0)
    assert shell.calls == []
    with pytest.raises(TypeError):
        proof.measure(None, config, req, "claude", "claude-b", device, 1000.0)


def test_measure_maps_local_failures_and_an_unknown_user() -> None:
    config, device = _target("/home/bot", "bot", local=True, ssh_alias=None)
    ran: list[tuple[str, ...]] = []

    def capabilities(outcome: int | Exception, user: str | Exception = "bot") -> set[proof.CapabilityResult]:
        def local_run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> int:
            ran.append(tuple(argv))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def current_user() -> str:
            if isinstance(user, Exception):
                raise user
            return user

        receipt = proof.measure(
            None, config, _requirement(), "claude", "claude-b", device, 1000.0,
            current_user=current_user, local_run=local_run,
        )
        return set(receipt.capabilities.values())

    for unknown in ("other", "", KeyError("uid"), OSError()):
        assert capabilities(0, unknown) == {proof.CapabilityResult(UNVERIFIED)}
    assert ran == []
    for outcome, result in (
        (0, proof.CapabilityResult(MEASURED, 0)),
        (3, proof.CapabilityResult(UNAVAILABLE, 3)),
        (FileNotFoundError(), proof.CapabilityResult(UNAVAILABLE)),
        (PermissionError(), proof.CapabilityResult(UNAVAILABLE)),
        (subprocess.TimeoutExpired("x", 1), proof.CapabilityResult(UNVERIFIED)),
        (OSError(), proof.CapabilityResult(UNVERIFIED)),
    ):
        assert capabilities(outcome) == {result}


def _flags(queue: SQLiteJobQueue) -> list[tuple[str, str, str, float]]:
    with queue.connect() as conn:
        if "needs_attention" not in _tables(conn):
            return []
        return [tuple(row) for row in conn.execute(
            "SELECT repo, ticket_id, detail, raised_at FROM needs_attention "
            "WHERE reason = 'qa-proof-unqualified' ORDER BY ticket_id"
        )]


@pytest.fixture
def placement(tmp_path: Path):
    config, device = _config(accounts=())
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    with queue.connect() as conn:
        req = proof.require(conn, FREE, "build", _probes(), 60, "operator", queue.now())
    env = proof.environment_digest(config, device, "claude", "claude-default")
    return pool, queue, _passing_receipt(req, env)


@pytest.mark.parametrize("required", [False, True])
def test_claim_takes_the_qualified_account_over_a_better_ranked_one(tmp_path: Path, required: bool):
    config, device = _config()
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    enqueue(queue, "Owner/Free", "1")
    if required:
        with queue.connect() as conn:
            req = proof.require(conn, FREE, "build", _probes(), 60, "operator", queue.now())
            env = proof.environment_digest(config, device, "claude", "claude-default")
            proof.store(conn, _passing_receipt(req, env))

    _, placed = pool.claim("claude")
    assert placed.account == ("claude-default" if required else "claude-b")
    with queue.connect() as conn:
        assert "needs_attention" not in _tables(conn)
        if not required:
            assert proof.REQUIREMENTS_TABLE not in _tables(conn)


@pytest.mark.parametrize(("change", "reason"), [
    (None, "no receipt"),
    ({"observed_at": 939.0}, "stale"),
    ({"observed_at": 1001.0}, "dated in the future"),
    ({"probe_digest": "different"}, "probe changed"),
    ({"account": "claude-b"}, "no receipt"),
    ({"environment_digest": "different"}, "wrong environment"),
    ({"capabilities": {}}, "capability unverified"),
])
def test_missing_or_stale_proof_never_places_opted_in_work(placement, change, reason):
    pool, queue, receipt = placement
    job = enqueue(queue, FREE, "1")
    if change is not None:
        with queue.connect() as conn:
            proof.store(conn, replace(receipt, **change))

    assert pool.claim("claude") is None
    assert state(queue, job.id) == "queued"
    (_, _, detail, _), = _flags(queue)
    assert reason in detail and "browser" in detail and "measure" in detail


def test_no_signed_in_account_gives_the_operator_a_next_step(placement):
    pool, queue, _ = placement
    enqueue(queue, FREE, "1")
    with queue.connect() as conn:
        account_doctor.hold(conn, "claude-default", "mac", "doctor", "signed out", queue.now())
    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "browser" in detail and "sign an account in" in detail and "Next owner: operator" in detail


def test_many_missing_capabilities_leave_room_for_the_owner_and_remedy(placement):
    pool, queue, _ = placement
    enqueue(queue, FREE, "1")
    with queue.connect() as conn:
        probes = {f"browser-{i}": ("check",) for i in range(100)}
        proof.require(conn, FREE, "build", probes, 60, "operator", queue.now())
    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "browser-0" in detail and "Next owner: operator" in detail and "measure" in detail


def test_blocked_reason_names_capability_and_next_owner(placement):
    pool, queue, receipt = placement
    enqueue(queue, FREE, "1")
    caps = {"browser": proof.CapabilityResult(UNAVAILABLE, 1), "docker": proof.CapabilityResult(MEASURED, 0)}
    with queue.connect() as conn:
        proof.store(conn, replace(receipt, capabilities=caps))

    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "browser" in detail and "docker" not in detail
    assert "capability unavailable" in detail and "claude/claude-default on mac" in detail
    assert "Next owner: operator" in detail and "then measure" in detail


def test_link_drop_reroute_keeps_the_qualification_check(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = enqueue(queue, FREE, "1")
    pc = pool.config.device("pc")
    with queue.connect() as conn:
        req = proof.require(conn, FREE, "build", _probes(), 60, "operator", queue.now())
        env = proof.environment_digest(pool.config, pc, "claude", "claude-default")
        proof.store(conn, _passing_receipt(req, env, device="pc"))
        conn.execute(
            "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at) "
            "VALUES (?, ?, '1', 'build', 'claude', 'link-drop', 'pc: disconnected', 999)", (job.id, FREE)
        )

    assert pool.claim("claude")[1].device == "pc"


def test_no_eligible_placement_stays_queued_past_its_timeout_with_one_flag(tmp_path: Path):
    now = [0.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    job = enqueue(queue, PINNED, "1", timeout_seconds=60)
    with queue.connect() as conn:
        proof.require(conn, PINNED, "build", _probes(), 60, "operator", queue.now())
    for now[0] in (0, 31, 62, 120):
        assert pool.claim("claude") is None
        dispatcher.reconcile_jobs()
        assert state(queue, job.id) == "queued"
        (repo, ticket, detail, raised), = _flags(queue)
        assert (repo, ticket, raised) == (PINNED, "1", 0)
        assert "on pc" in detail


@pytest.mark.parametrize("corrupt", [None, "requirement", "receipt"])
def test_blocked_job_does_not_stall_the_lane(placement, corrupt):
    pool, queue, receipt = placement
    blocked = enqueue(queue, FREE, "1")
    with queue.connect() as conn:
        if corrupt == "requirement":
            conn.execute("UPDATE qa_proof_requirements SET probes_json = 'broken'")
        if corrupt == "receipt":
            proof.store(conn, receipt)
            conn.execute("UPDATE qa_proof_receipts SET capabilities_json = 'broken'")
    queue.clock = lambda: 1001.0
    ordinary = enqueue(queue, FREE, "2", action="plan")
    assert pool.claim("claude")[0].id == ordinary.id
    assert state(queue, blocked.id) == "queued"
    (_, _, detail, _), = _flags(queue)
    if corrupt:
        assert "unreadable" in detail


@pytest.mark.parametrize("resolution", ["measure", "withdraw", "cancel"])
def test_flag_clears_when_the_job_is_claimed_or_leaves_the_queue(placement, resolution):
    pool, queue, receipt = placement
    job = enqueue(queue, FREE, "1")
    assert pool.claim("claude") is None
    assert len(_flags(queue)) == 1
    if resolution == "cancel":
        queue.cancel(job.id, "withdrawn")
        assert pool.claim("claude") is None
    else:
        with queue.connect() as conn:
            if resolution == "measure":
                proof.store(conn, receipt)
            else:
                proof.withdraw(conn, FREE, "build")
        assert pool.claim("claude")[0].id == job.id
    assert _flags(queue) == []


def test_cloud_claim_holds_opted_in_work(tmp_path: Path):
    now = [1000.0]
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: now[0])
    runner = cloud._FakeRunner()
    worker = cloud_dev.CloudJobWorker(
        queue, storage=cloud._MemoryStorage(), runners={"claude-cloud": runner},
        repo_context=lambda _: cloud_dev.CloudRepoContext(factory=cloud._factory(), visibility="public", tracker="github"),
        poster=cloud._FakePoster(), clock=queue.now,
    )
    with queue.connect() as conn:
        proof.require(conn, FREE, "plan", _probes(), 60, "operator", queue.now())

    def plan(repo, key):
        return queue.enqueue(JobRequest(
            repo=repo, ticket_id=key, action="plan", recipient="claude", source_comment_id=key,
            timeout_seconds=60, detail='{"venue":{"venue":"cloud"},"brief_text":"Plan offline"}',
        ), dedupe_key=key)

    blocked = plan(FREE, "1")
    now[0] += 1
    ordinary = plan(PINNED, "2")
    assert worker.tick().launched == (ordinary.id,)
    assert queue.claim("claude", venue="cloud") is None
    assert state(queue, blocked.id) == "queued"
    (_, _, detail, _), = _flags(queue)
    assert "browser" in detail and "cloud" in detail and "Next owner: operator" in detail


def test_timeout_before_next_claim_respects_the_flag_until_withdrawal(tmp_path: Path):
    now = [0.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    job = enqueue(queue, FREE, "1", timeout_seconds=60)
    with queue.connect() as conn:
        proof.require(conn, FREE, "build", _probes(), 60, "operator", queue.now())
    assert pool.claim("claude") is None
    now[0] = 61.0
    dispatcher.reconcile_jobs()
    assert state(queue, job.id) == "queued"
    with queue.connect() as conn:
        proof.withdraw(conn, FREE, "build")
    now[0] = 122.0
    dispatcher.reconcile_jobs()
    assert state(queue, job.id) == "failed"


def test_busy_qualified_pair_clears_the_flag_without_placing_elsewhere(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    enqueue(queue, PINNED, "1")
    assert pool.claim("claude")[1].device == "pc"
    waiting = enqueue(queue, FREE, "2")
    with queue.connect() as conn:
        req = proof.require(conn, FREE, "build", _probes(), 60, "operator", queue.now())
    assert pool.claim("claude") is None
    assert len(_flags(queue)) == 1
    with queue.connect() as conn:
        env = proof.environment_digest(pool.config, pool.config.device("pc"), "claude", "claude-default")
        proof.store(conn, _passing_receipt(req, env, device="pc"))
    assert pool.claim("claude") is None
    assert state(queue, waiting.id) == "queued"
    assert _flags(queue) == []


def test_direct_claim_cannot_bypass_pair_selection(placement):
    pool, queue, receipt = placement
    job = enqueue(queue, FREE, "1")
    with queue.connect() as conn:
        proof.store(conn, receipt)
    assert queue.claim("claude") is None
    assert pool.claim("claude")[0].id == job.id


DOCKER = '{"required_capabilities":{"docker":1800}}'


def _capability_flags(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as conn:
        if "needs_attention" not in _tables(conn):
            return []
        return [tuple(row) for row in conn.execute(
            "SELECT ticket_id, detail FROM needs_attention WHERE reason = 'capability-unqualified' ORDER BY ticket_id"
        )]


def _enqueue_docker(queue: SQLiteJobQueue, key: str, *, detail: str = DOCKER, **extra: object):
    return queue.enqueue(JobRequest(
        repo=FREE, ticket_id=key, action="build", recipient="claude", source_comment_id=f"go-{key}",
        timeout_seconds=60, detail=detail, **extra,
    ), dedupe_key=key)


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()

    def install(exit_code: int) -> None:
        cli = folder / "docker"
        cli.write_text(f'#!/bin/sh\n[ "$*" = info ] && exit {exit_code}\nexit 0\n')
        cli.chmod(0o755)

    monkeypatch.setenv("PATH", str(folder))
    return install


@pytest.mark.parametrize(
    ("exit_code", "status"), [(0, MEASURED), (1, UNAVAILABLE), (None, UNAVAILABLE)],
    ids=["daemon-answers", "permission-denied", "no-cli"],
)
def test_docker_is_measured_by_using_it_not_by_finding_its_cli(tmp_path, fake_docker, exit_code, status) -> None:
    if exit_code is not None:
        fake_docker(exit_code)
    config, _ = _target(tmp_path, local=True, ssh_alias=None)
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)

    proof.measure_host_capabilities(queue.connect, None, config, ("docker",), 1000.0)

    with queue.connect() as conn:
        accounts = config.accounts_on("mac", "claude")
        assert accounts
        for account in accounts:
            receipt = proof.get_receipt(conn, "_host/docker", "claude", account, "mac")
            assert receipt.capabilities["docker"].status == status
        qualified, detail = proof.qualify_capabilities(
            conn, config, {"docker": 1800}, "claude", ((a, config.device("mac")) for a in accounts), 1000.0
        )
    assert qualified == ({(a, "mac") for a in accounts} if status == MEASURED else set())
    assert (detail is None) == (status == MEASURED)


def test_docker_probe_over_ssh_is_bounded_and_an_unreachable_device_is_unverified(tmp_path: Path) -> None:
    config, _ = _config()
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)
    calls = []

    class Down:
        def exchange(self, argv, *, timeout, input=b""):
            calls.append((argv, timeout))
            return Exchanged(SSH_UNREACHABLE, b"", "no route")

    proof.measure_host_capabilities(queue.connect, Down(), config, ("docker",), 1000.0)

    pairs = {(account, harness) for harness in ("claude", "codex") for account in config.accounts_on("mac", harness)}
    assert len(calls) == len(pairs)
    assert all(timeout == proof.PROBE_TIMEOUT_SECONDS and "docker" in argv[-1] for argv, timeout in calls)
    with queue.connect() as conn:
        for account, harness in pairs:
            receipt = proof.get_receipt(conn, "_host/docker", harness, account, "mac")
            assert receipt.capabilities["docker"].status == UNVERIFIED


def test_one_unmeasurable_account_does_not_stop_the_others(tmp_path: Path) -> None:
    config, _ = _config(home=None)
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)

    class Down:
        def exchange(self, argv, *, timeout, input=b""):
            return Exchanged(SSH_UNREACHABLE, b"", "")

    proof.measure_host_capabilities(queue.connect, Down(), config, ("docker",), 1000.0)
    with queue.connect() as conn:
        assert proof.get_receipt(conn, "_host/docker", "claude", "claude-default", "mac") is not None
        assert proof.get_receipt(conn, "_host/docker", "claude", "claude-b", "mac") is None


def test_every_declarable_capability_has_a_probe() -> None:
    assert set(proof.HOST_CAPABILITY_PROBES) == set(HOST_CAPABILITIES)


@pytest.mark.parametrize("detail", [None, "", "not json", "[]", "{}", '{"required_capabilities":[]}'])
def test_a_job_without_the_stamp_requires_nothing(detail) -> None:
    assert proof.job_capabilities(detail) == {}


@pytest.mark.parametrize("venue", ["cloud", None])
def test_a_claim_without_a_measured_pair_holds_docker_work_and_takes_the_rest(tmp_path: Path, venue) -> None:
    now = [1000.0]
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: now[0])
    stamp = '"venue":{"venue":"cloud"},' if venue else ""
    blocked = _enqueue_docker(queue, "1", detail="{" + stamp + DOCKER[1:])
    now[0] += 1
    ordinary = _enqueue_docker(queue, "2", detail="{" + stamp + '"brief":"x"}')

    assert queue.claim("claude", venue=venue).id == ordinary.id
    assert queue.claim("claude", venue=venue) is None
    assert state(queue, blocked.id) == "queued"
    ((ticket_id, detail),) = _capability_flags(queue)
    assert ticket_id == "1" and "Missing: docker" in detail


def test_a_capability_this_code_cannot_probe_holds_only_its_own_job(tmp_path: Path) -> None:
    config, _ = _config(accounts=())
    now = [1000.0]
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: now[0])
    pool = DevicePool(queue, config)
    blocked = _enqueue_docker(queue, "1", detail='{"required_capabilities":{"podman":1800}}')
    now[0] += 1
    ordinary = _enqueue_docker(queue, "2", detail="{}")
    assert pool.claim("claude")[0].id == ordinary.id
    assert state(queue, blocked.id) == "queued"
    assert [ticket_id for ticket_id, _ in _capability_flags(queue)] == ["1"]


def _qualify_on(pool: DevicePool, *devices: str, repo: str = FREE, max_age: int = 60) -> None:
    with pool.queue.connect() as conn:
        req = proof.require(conn, repo, "build", _probes(), max_age, "operator", pool.queue.now())
        for name in devices:
            env = proof.environment_digest(pool.config, pool.config.device(name), "claude", "claude-default")
            proof.store(conn, _passing_receipt(req, env, device=name, observed_at=pool.queue.now()))


def _attempts(queue: SQLiteJobQueue) -> list[sqlite3.Row]:
    with queue.connect() as conn:
        return conn.execute(f"SELECT * FROM {proof.ATTEMPTS_TABLE} ORDER BY id").fetchall()


def _states(queue: SQLiteJobQueue) -> list[str]:
    return [row["state"] for row in _attempts(queue)]


def _early_exit(queue: SQLiteJobQueue, job_id: str, **kwargs: object) -> None:
    with queue.connect() as conn:
        assert job_state.requeue_unstarted(
            conn, job_id, now=queue.now(), event=job_state.REQUEUED_EARLY_EXIT, reason="never ran",
            slot_guard="harness = ?", slot_params=("claude",), **kwargs,
        ) is not None


def _drop_link(queue: SQLiteJobQueue, job_id: str) -> None:
    with queue.connect() as conn:
        job_state.record_job_event(conn, job_id, job_state.LINK_DROP, "pc: disconnected", queue.now())
        conn.execute("DELETE FROM device_slots WHERE job_id = ?", (job_id,))
        conn.execute("UPDATE jobs SET state = 'queued' WHERE id = ?", (job_id,))


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize(("change", "reason"), [
    ("stale", "stale"), ("environment", "wrong environment"),
    ("requirement", "unreadable"), ("receipt", "unreadable"),
])
def test_start_rechecks_and_a_refused_start_moves_to_another_qualified_pair(
    tmp_path: Path, change: str, reason: str, remote: bool
):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    job = enqueue(queue, FREE, "1")
    _qualify_on(pool, "mac", "pc")
    first = pool.claim("claude")[1].device
    other = {"mac": "pc", "pc": "mac"}[first]
    now[0] += 70 if change == "stale" else 1
    with queue.connect() as conn:
        good = proof.get_receipt(conn, FREE, "claude", "claude-default", other)
        proof.store(conn, replace(good, observed_at=now[0]))
        if change == "environment":
            proof.store(conn, replace(good, device=first, environment_digest="moved", observed_at=now[0]))
        if change == "requirement":
            conn.execute(f"UPDATE {proof.REQUIREMENTS_TABLE} SET probe_digest = 'broken'")
        if change == "receipt":
            conn.execute(
                f"UPDATE {proof.RECEIPTS_TABLE} SET capabilities_json = 'broken' WHERE device = ?", (first,)
            )

    def attach():
        pool.attach_runner(job.id, owner="claude", pid=7, start="s", alive=lambda *_: True)
        worker = {"remote": True} if remote else {"pid": os.getpid(), "start": "s"}
        pool.attach_worker(job.id, owner="claude", runner=7, **worker)

    with pytest.raises(QueueError, match=f"start refused: .*{reason}.* for claude/claude-default on {first}"):
        attach()
    slot = pool.placement(job.id)
    assert (slot.worker_pid, slot.remote_started, slot.worker_tag) == (None, False, None)
    (attempt,) = _attempts(queue)
    assert (attempt["state"], attempt["submitted_at"]) == ("claimed", None)

    if change == "requirement":
        _qualify_on(pool, other)
        with queue.connect() as conn:
            conn.execute(f"DELETE FROM {proof.RECEIPTS_TABLE} WHERE device = ?", (first,))
    assert pool.requeue_unstarted(job.id, owner="claude", runner=7, reason="start refused")
    assert pool.claim("claude")[1].device == other
    attach()
    assert [(row["state"], row["device"]) for row in _attempts(queue)] == [
        ("refused", first), ("submitted", other)
    ]


def test_release_ends_and_early_exit_refuses_a_submission(tmp_path: Path):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)

    def start(key: str):
        job = enqueue(queue, FREE, key)
        assert pool.claim("claude")[0].id == job.id
        pool.attach_worker(job.id, owner="claude", pid=os.getpid(), start="s")
        return job

    _qualify_on(pool, "box", "mac", "pc")
    ended = start("1")
    assert _states(queue) == ["submitted"]
    queue.finish(ended.id, owner="claude", handoff_comment_id="ready-1")
    assert pool.release(ended.id, owner="claude")
    assert _states(queue) == ["ended"]

    exited, failed = start("2"), start("3")
    dropped = start("4")
    identity = [tuple(row)[:11] for row in _attempts(queue)]
    _early_exit(queue, exited.id)
    _early_exit(queue, failed.id, retry=False)
    with queue.connect() as conn:
        job_state.record_job_event(conn, dropped.id, job_state.LINK_DROP, "pc: disconnected", now[0])
        events = {row[0] for row in conn.execute("SELECT event FROM job_events")}
    assert set(proof.UNSTARTED_EVENTS) == {job_state.REQUEUED_EARLY_EXIT, job_state.FAILED_UNSTARTED}
    assert events == {*proof.UNSTARTED_EVENTS, job_state.LINK_DROP}

    now[0] += 7 * 3600
    _qualify_on(pool, "box", "mac", "pc")
    assert pool.claim("claude")[0].id == exited.id
    assert _states(queue) == ["ended", "refused", "refused", "submitted", "claimed"]
    assert [tuple(row)[:11] for row in _attempts(queue)][:4] == identity
    with queue.connect() as conn:
        placed = [row[0] for row in conn.execute("SELECT job_id FROM account_placements")]
    assert placed == [exited.id]


@pytest.mark.parametrize("end", ["release", "early-exit"])
def test_a_later_run_never_settles_an_unconfirmed_earlier_submission(tmp_path: Path, end: str):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    job = enqueue(queue, FREE, "1")
    _qualify_on(pool, "mac", "pc")
    pool.claim("claude")
    pool.attach_worker(job.id, owner="claude", pid=os.getpid(), start="s")
    _drop_link(queue, job.id)
    assert pool.claim("claude") is None
    assert _states(queue) == ["submitted"]
    (_, _, detail, _), = _flags(queue)
    assert "attempt unconfirmed" in detail
    with queue.connect() as conn:
        proof.withdraw(conn, FREE, "build")

    assert pool.claim("claude")[0].id == job.id
    pool.attach_worker(job.id, owner="claude", pid=os.getpid(), start="s")
    if end == "release":
        assert pool.release(job.id, owner="claude")
    else:
        _early_exit(queue, job.id)
        assert pool.claim("claude")[0].id == job.id
    assert _states(queue)[:2] == ["submitted", "ended" if end == "release" else "refused"]


def _submit_on_box(pool: DevicePool):
    _qualify_on(pool, "box")
    job = enqueue(pool.queue, "Owner/Free", "1")
    assert pool.claim("claude")[0].id == job.id
    pool.attach_worker(job.id, owner="claude", pid=os.getpid())
    return job


def test_a_retry_in_the_same_scope_waits_for_the_first_attempt_to_end(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    first, = _attempts(queue)
    retry = queue.enqueue(replace(job.request, repo=FREE, attempt=2, generation=2), dedupe_key="retry")

    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "attempt unconfirmed" in detail and job.id[:8] in detail
    assert "claude/claude-default on box" in detail and "Next owner: operator" in detail
    assert _attempts(queue) == [first]
    queue.finish(job.id, owner="claude", handoff_comment_id="ready-1")
    assert pool.release(job.id, owner="claude")
    assert pool.claim("claude")[0].id == retry.id
    assert _flags(queue) == []
    assert _states(queue) == ["ended", "claimed"]
    assert tuple(_attempts(queue)[0])[:11] == tuple(first)[:11]


def test_same_scope_claims_cannot_both_submit(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    _qualify_on(pool, "box", "pc")
    job = enqueue(queue, FREE, "1")
    pool.claim("claude")
    retry = queue.enqueue(replace(job.request, attempt=2, generation=2), dedupe_key="retry")
    assert pool.claim("claude")[0].id == retry.id
    pool.attach_worker(job.id, owner="claude", pid=os.getpid())
    with pytest.raises(QueueError, match="start refused: .*attempt unconfirmed"):
        pool.attach_worker(retry.id, owner="claude", remote=True)
    assert not pool.placement(retry.id).remote_started
    assert _states(queue) == ["submitted", "claimed"]


@pytest.mark.parametrize("change", [{"source_comment_id": "other"}, {"head": "a" * 40}])
def test_unconfirmed_submission_does_not_block_other_work(tmp_path: Path, change):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    job = _submit_on_box(pool)
    _drop_link(queue, job.id)
    now[0] += 1
    other = queue.enqueue(replace(job.request, **change), dedupe_key="other")
    assert pool.claim("claude")[0].id == other.id
    assert state(queue, job.id) == "queued"


def test_unconfirmed_submission_prevents_a_failover_successor(tmp_path: Path, monkeypatch):
    dispatcher, queue, now, _ = failover._rig(tmp_path, monkeypatch)
    pool = DevicePool(queue, dispatcher.devices.config)
    job = failover.enqueue(queue)
    _qualify_on(pool, "claude", repo=job.request.repo)
    pool.claim("claude")
    pool.attach_worker(job.id, owner="claude", pid=os.getpid())
    _drop_link(queue, job.id)
    failover.exhaust(dispatcher, queue, job, "lane", now[0])
    dispatcher.reconcile_jobs()
    assert [(row.id, row.state) for row in failover.jobs(queue)] == [(job.id, "queued")]
    assert _states(queue) == ["submitted"]


def test_failure_waits_for_release_before_adding_a_retry(tmp_path: Path):
    dispatcher, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    assert [(row.id, row.state) for row in failover.jobs(queue)] == [(job.id, "failed")]
    assert _states(queue) == ["submitted"]
    assert pool.release(job.id, owner="claude")
    dispatcher.reconcile_jobs()
    retry, = queue.outstanding()
    assert retry.request.attempt == 2
    assert pool.claim("claude")[0].id == retry.id


def test_unconfirmed_requeue_cannot_time_out_before_the_next_claim(tmp_path: Path):
    now = [1000.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    _qualify_on(pool, "pc")
    job = enqueue(queue, FREE, "1", timeout_seconds=60)
    pool.claim("claude")
    pool.attach_worker(job.id, owner="claude", remote=True)
    _drop_link(queue, job.id)
    now[0] += 120
    dispatcher.reconcile_jobs()
    assert state(queue, job.id) == "queued"
    assert _states(queue) == ["submitted"]


@pytest.mark.parametrize("event", ["box-timeout", "link-drop", "device-loss"])
def test_ambiguous_launch_keeps_one_job_row_and_its_submitted_attempt(tmp_path: Path, event: str):
    now = [1000.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    job = enqueue(queue, FREE, "1", timeout_seconds=60)
    local = event == "box-timeout"
    devices = ("box",) if local else ("mac", "pc")
    _qualify_on(pool, *devices, max_age=3600)
    device = pool.claim("claude")[1].device
    if local:
        pid = os.getpid()
        pool.attach_runner(job.id, owner="claude", pid=pid, start=None, alive=lambda *_: True)
        pool.attach_worker(job.id, owner="claude", runner=pid, pid=pid)
    else:
        tag = pool.attach_worker(job.id, owner="claude", remote=True)
    first, = _attempts(queue)
    assert first["state"] == "submitted"
    if event == "device-loss":
        dispatcher._device_lost(job.id, device, "unreachable")
    elif event == "link-drop":
        queue.finish(job.id, owner="claude", handoff_comment_id=None)
        with queue.connect() as conn:
            detail = link_drop_detail(device, "1m", tag)
            job_state.record_job_event(conn, job.id, job_state.LINK_DROP, detail, now[0])

    now[0] += 120 if local else job_state.LINK_DROP_BACKOFF_SECONDS[0] + 1
    for _ in range(3):
        dispatcher.reconcile_jobs()
        only, = failover.jobs(queue)
        assert (only.id, only.request.attempt, only.state) == (job.id, 1, "running" if local else "queued")
        assert pool.claim("claude") is None
        assert _attempts(queue) == [first]
        if not local:
            (_, _, detail, _), = _flags(queue)
            assert "attempt unconfirmed" in detail
        now[0] += 120


def _taken_over(pool: DevicePool, *, remote: bool = True):
    job = enqueue(pool.queue, FREE, "1")
    assert pool.claim("claude")[0].id == job.id
    pool.attach_runner(job.id, owner="claude", pid=11, start=None, alive=lambda *_: False)
    worker = {"remote": True} if remote else {"pid": 12, "start": "s"}
    pool.attach_worker(job.id, owner="claude", runner=11, **worker)
    earlier = pool.attach_runner(job.id, owner="claude", pid=22, start=None, alive=lambda *_: False)
    return job, earlier


@pytest.mark.parametrize("remote", [True, False])
def test_forget_worker_lets_a_takeover_that_never_starts_requeue_and_place_again(tmp_path: Path, remote: bool):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    _qualify_on(pool, "mac", "pc")
    job, earlier = _taken_over(pool, remote=remote)

    pool.forget_worker(job.id, owner="claude", runner=22, earlier=earlier)
    assert pool.requeue_unstarted(job.id, owner="claude", runner=22, reason="preflight")
    placed = pool.claim("claude")

    assert placed is not None and placed[0].id == job.id
    assert [(row["state"], row["settled_at"]) for row in _attempts(queue)] == [("ended", 1000.0), ("claimed", None)]
    assert _flags(queue) == []


@pytest.mark.parametrize("withdrawn", [False, True])
def test_a_worker_started_after_forget_worker_is_its_own_submission(tmp_path: Path, withdrawn: bool):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    _qualify_on(pool, "mac", "pc")
    job, earlier = _taken_over(pool)
    now[0] += 1
    pool.forget_worker(job.id, owner="claude", runner=22, earlier=earlier)
    first, = _attempts(queue)
    assert (first["state"], first["submitted_at"], first["settled_at"]) == ("ended", 1000.0, 1001.0)
    if withdrawn:
        with queue.connect() as conn:
            proof.withdraw(conn, FREE, "build")

    now[0] += 1
    pool.attach_worker(job.id, owner="claude", runner=22, remote=True)
    kept, second = _attempts(queue)
    assert kept == first
    assert tuple(second)[1:11] == tuple(first)[1:11]
    assert (second["state"], second["submitted_at"], second["settled_at"]) == ("submitted", 1002.0, None)

    if withdrawn:
        _qualify_on(pool, "mac", "pc")
    _drop_link(queue, job.id)
    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "attempt unconfirmed" in detail


def test_release_settles_only_the_takeovers_own_submission(tmp_path: Path):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    _qualify_on(pool, "mac", "pc")
    job, earlier = _taken_over(pool)
    pool.forget_worker(job.id, owner="claude", runner=22, earlier=earlier)
    pool.attach_worker(job.id, owner="claude", runner=22, remote=True)
    now[0] += 5
    assert pool.release(job.id, owner="claude")
    assert [(row["state"], row["settled_at"]) for row in _attempts(queue)] == [("ended", 1000.0), ("ended", 1005.0)]


def test_a_takeover_start_is_refused_once_its_pair_no_longer_qualifies(tmp_path: Path):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    _qualify_on(pool, "mac", "pc")
    job, earlier = _taken_over(pool)
    other = {"mac": "pc", "pc": "mac"}[earlier.device]
    pool.forget_worker(job.id, owner="claude", runner=22, earlier=earlier)
    settled = _attempts(queue)
    now[0] += 70
    with queue.connect() as conn:
        good = proof.get_receipt(conn, FREE, "claude", "claude-default", other)
        proof.store(conn, replace(good, observed_at=now[0]))

    with pytest.raises(QueueError, match="start refused: .*stale"):
        pool.attach_worker(job.id, owner="claude", runner=22, remote=True)
    slot = pool.placement(job.id)
    assert (slot.remote_started, slot.worker_tag) == (False, None)
    assert _attempts(queue) == settled
    assert pool.requeue_unstarted(job.id, owner="claude", runner=22, reason="start refused")
    assert pool.claim("claude")[1].device == other
    assert _states(queue) == ["ended", "claimed"]


def test_forget_worker_settles_nothing_unless_it_drops_that_worker(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    _qualify_on(pool, "mac", "pc")
    job, earlier = _taken_over(pool)
    for runner, named in ((23, earlier), (22, replace(earlier, worker_tag="another"))):
        with pytest.raises(QueueError, match="slot changed"):
            pool.forget_worker(job.id, owner="claude", runner=runner, earlier=named)
    assert pool.placement(job.id).worker_tag == earlier.worker_tag
    assert _states(queue) == ["submitted"]


def test_forget_worker_keeps_a_claim_that_recorded_no_worker(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    _qualify_on(pool, "mac", "pc")
    job = enqueue(queue, FREE, "1")
    pool.claim("claude")
    earlier = pool.attach_runner(job.id, owner="claude", pid=22, start=None, alive=lambda *_: False)
    pool.forget_worker(job.id, owner="claude", runner=22, earlier=earlier)
    assert _states(queue) == ["claimed"]


@pytest.mark.parametrize("local", [False, True])
def test_prepare_settles_the_attempt_only_once_the_earlier_worker_is_gone(tmp_path: Path, local: bool):
    config, _ = _config(local=local, accounts=())
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    _qualify_on(pool, "mac")
    job = enqueue(queue, FREE, "1")
    assert pool.claim("claude")[0].id == job.id
    pool.attach_worker(job.id, owner="claude", **({"pid": 12, "start": "s"} if local else {"remote": True}))

    def take_over(*, running: bool):
        class Device:
            def run(self, argv: Sequence[str], *, timeout: float) -> int:
                return int(running)

        return placed_run.prepare(
            pool, config, job_id=job.id, bot="claude-bot", owner="claude", worktree=False,
            log=lambda _: None, transport=Device(), alive=lambda pid, _: running and pid == 12, pid=22,
        )

    with pytest.raises(placed_run.PlacementError, match="earlier worker"):
        take_over(running=True)
    assert _states(queue) == ["submitted"]
    run = take_over(running=False)
    assert _states(queue) == ["ended"]
    assert run.requeue("preflight")
    assert pool.claim("claude")[0].id == job.id
    assert _states(queue) == ["ended", "claimed"]


class _DeviceAnswers:
    """A device whose worker check says running (1) or gone (0)."""

    def __init__(self, *, running: bool):
        self.running = running

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return int(self.running)


def _submitted_on_mac(tmp_path: Path, config: MachinesConfig, **worker: object):
    queue = SQLiteJobQueue(tmp_path / "jobs.db", clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    _qualify_on(pool, "mac")
    job = enqueue(queue, FREE, "1")
    assert pool.claim("claude")[0].id == job.id
    pool.attach_runner(job.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner="claude", runner=11, **worker)
    return queue, pool, job


@pytest.mark.parametrize("was_local", [True, False])
def test_a_takeover_keeps_a_worker_its_devices_new_mode_cannot_check(tmp_path: Path, was_local: bool):
    config, _ = _config(local=was_local, accounts=())
    switched, _ = _config(local=not was_local, accounts=())
    worker = {"pid": 12, "start": "s"} if was_local else {"remote": True}
    queue, pool, job = _submitted_on_mac(tmp_path, config, **worker)
    recorded = pool.placement(job.id)

    def take_over(machines: MachinesConfig, *, running: bool):
        return placed_run.prepare(
            pool, machines, job_id=job.id, bot="claude-bot", owner="claude", worktree=False,
            log=lambda _: None, transport=_DeviceAnswers(running=running),
            alive=lambda pid, _: running and pid == 12, pid=22,
        )

    with pytest.raises(placed_run.PlacementError, match="earlier worker .*machines.yml"):
        take_over(switched, running=True)
    kept = pool.placement(job.id)
    assert (kept.worker_pid, kept.worker_start, kept.remote_started, kept.worker_tag) == (
        recorded.worker_pid, recorded.worker_start, recorded.remote_started, recorded.worker_tag)
    assert _states(queue) == ["submitted"]

    take_over(config, running=False)
    assert _states(queue) == ["ended"]


RUN_TAG = "ab" * 16
RUN_SCOPE = process_tree.scope_unit(RUN_TAG)


@pytest.mark.parametrize("left", ["tagged", "in scope", "unknown"])
def test_a_takeover_keeps_a_dead_box_workers_attempt_while_its_run_has_processes(tmp_path: Path, left: str):
    config, _ = _config(local=True, accounts=())
    queue, pool, job = _submitted_on_mac(
        tmp_path, config, pid=12, start="s", run_tag=RUN_TAG, run_scope=RUN_SCOPE)
    stranger = process_tree.Process(40, ppid=1, start="x", tagged=False, scope="other.scope")
    child = process_tree.Process(
        30, ppid=1, start="c", tagged=left == "tagged", scope=RUN_SCOPE if left == "in scope" else None)
    listing = {40: stranger, 30: child}

    def scan(tag: str | None) -> dict[int, process_tree.Process]:
        assert tag == RUN_TAG
        if left == "unknown" and 30 in listing:
            raise process_tree.ProcessesUnknown("cannot list /proc")
        return dict(listing)

    def take_over():
        return placed_run.prepare(
            pool, config, job_id=job.id, bot="claude-bot", owner="claude", worktree=False,
            log=lambda _: None, transport=_DeviceAnswers(running=False), alive=lambda *_: False, pid=22,
            scan=scan,
        )

    with pytest.raises(placed_run.PlacementError, match="earlier worker"):
        take_over()
    kept = pool.placement(job.id)
    assert (kept.worker_pid, kept.run_tag, kept.run_scope) == (12, RUN_TAG, RUN_SCOPE)
    assert _states(queue) == ["submitted"]

    del listing[30]
    assert take_over().requeue("preflight")
    assert pool.claim("claude")[0].id == job.id
    assert _states(queue) == ["ended", "claimed"]


@pytest.mark.parametrize("was_local", [True, False])
def test_the_monitor_keeps_a_finished_slot_its_devices_new_mode_cannot_check(tmp_path: Path, was_local: bool):
    config, _ = _config(local=was_local, accounts=())
    switched, _ = _config(local=not was_local, accounts=())
    worker = {"pid": 12, "start": "s"} if was_local else {"remote": True}
    queue, pool, job = _submitted_on_mac(tmp_path, config, **worker)
    queue.finish(job.id, owner="claude", handoff_comment_id="c1")

    def released(machines: MachinesConfig, *, running: bool) -> tuple[str, ...]:
        monitor = DeviceMonitor(
            pool, machines, _DeviceAnswers(running=running),
            alive=lambda pid, _: running and pid == 12, scan=lambda _: {})
        return monitor.reconcile(1000.0, 600.0, lambda *_: None).released

    assert released(switched, running=True) == ()
    assert _states(queue) == ["submitted"]
    assert released(config, running=False) == (job.id,)
    assert _states(queue) == ["ended"]


def test_a_remote_orphan_on_a_device_now_local_leaves_its_attempt_submitted(tmp_path: Path):
    config, _ = _config(local=False, accounts=())
    switched, _ = _config(local=True, accounts=())
    queue, pool, job = _submitted_on_mac(tmp_path, config, remote=True)
    with queue.connect() as conn:
        orphan_slot(conn, job.id, queue.now())
    monitor = DeviceMonitor(
        pool, switched, _DeviceAnswers(running=True), alive=lambda *_: False, scan=lambda _: {})
    monitor.reconcile(1001.0, 600.0, lambda *_: None)
    assert _states(queue) == ["submitted"]


def _events(queue: SQLiteJobQueue, job_id: str) -> list[str]:
    with queue.connect() as conn:
        return [row[0] for row in conn.execute(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'attempt-unconfirmed'", (job_id,)
        )]


def _assert_signaled(queue: SQLiteJobQueue, job) -> None:
    (repo, ticket_id, detail, raised_at), = _flags(queue)
    assert (repo, ticket_id) == (job.request.repo.lower(), job.request.ticket_id)
    assert detail.startswith(f"attempt unconfirmed: job {job.id[:8]}")
    assert _events(queue, job.id) == [detail]


def test_a_held_retry_tells_the_operator_until_its_attempt_is_released(tmp_path: Path):
    now = [1000.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    lines: list[str] = []
    dispatcher.log = lines.append
    _qualify_on(pool, "pc")
    job = enqueue(queue, "Owner/Free", "1")
    pool.claim("claude")
    pool.attach_worker(job.id, owner="claude", remote=True)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)

    for _ in range(25):
        dispatcher.reconcile_jobs()
        assert pool.claim("claude") is None
        assert [(row.id, row.state) for row in failover.jobs(queue)] == [(job.id, "failed")]
        _assert_signaled(queue, job)
        assert _flags(queue)[0][3] == 1000.0
        now[0] += 3600
    assert len([line for line in lines if "attempt-unconfirmed" in line]) == 1
    with queue.connect() as conn:
        snapshot = dashboard._read_db(conn, now[0])
    assert [flag["reason"] for flag in snapshot["attention_flags"]] == ["qa-proof-unqualified"]

    assert pool.release(job.id, owner="claude")
    assert _flags(queue) == []
    dispatcher.reconcile_jobs()
    _qualify_on(pool, "pc")
    retry = pool.claim("claude")[0]
    assert (retry.request.attempt, _flags(queue)) == (2, [])


@pytest.mark.parametrize("settled_by", ["the requeue", "an older runner's event"])
def test_a_job_that_failed_unstarted_is_retried_before_any_claim_without_a_signal(
    tmp_path: Path, settled_by: str
):
    dispatcher, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    if settled_by == "the requeue":
        _early_exit(queue, job.id, retry=False)
        assert _states(queue) == ["refused"]
    else:
        queue.finish(job.id, owner="claude", handoff_comment_id=None)
        with queue.connect() as conn:
            job_state.record_job_event(conn, job.id, job_state.FAILED_UNSTARTED, "never ran", 1000.0)
            conn.execute("DELETE FROM device_slots")
    dispatcher.reconcile_jobs()
    retry, = queue.outstanding()
    assert (retry.request.attempt, retry.state) == (2, "queued")
    assert _states(queue) == ["refused"]
    assert _flags(queue) == [] and _events(queue, job.id) == []


def test_an_unstarted_requeue_can_fail_over_before_any_claim(tmp_path: Path, monkeypatch):
    dispatcher, queue, now, _ = failover._rig(tmp_path, monkeypatch)
    pool = DevicePool(queue, dispatcher.devices.config)
    job = failover.enqueue(queue)
    _qualify_on(pool, "claude", repo=job.request.repo)
    pool.claim("claude")
    pool.attach_worker(job.id, owner="claude", pid=os.getpid())
    _early_exit(queue, job.id)
    failover.exhaust(dispatcher, queue, job, "lane", now[0])
    dispatcher.reconcile_jobs()
    first, successor = failover.jobs(queue)
    assert (first.id, successor.state) == (job.id, "queued")
    assert successor.request.recipient != "claude"


def test_an_unstarted_job_cancelled_with_its_ticket_leaves_no_open_submission(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    with queue.connect() as conn:
        conn.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '1', 'merged')", (FREE,)
        )
    _early_exit(queue, job.id)
    assert state(queue, job.id) == "cancelled"
    assert _states(queue) == ["refused"]


def test_a_held_retry_keeps_its_flag_while_other_work_on_the_ticket_is_placed(tmp_path: Path):
    dispatcher, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    other = queue.enqueue(replace(job.request, source_comment_id="other"), dedupe_key="other")
    assert pool.claim("claude")[0].id == other.id
    _assert_signaled(queue, job)


def test_withdrawing_the_requirement_clears_a_held_retrys_flag(tmp_path: Path):
    dispatcher, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    with queue.connect() as conn:
        proof.withdraw(conn, FREE, "build")
    dispatcher.reconcile_jobs()
    assert pool.claim("claude")[0].request.attempt == 2
    assert _flags(queue) == []


def test_a_handled_failure_is_never_signaled(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])
    job = _submit_on_box(pool)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    queue.mark_failure_handled(job.id)
    with pytest.raises(QueueError, match="one unhandled failed job"):
        queue.enqueue_retry(job.id, replace(job.request, attempt=2), dedupe_key="retry")
    assert _flags(queue) == [] and _events(queue, job.id) == []


def test_settling_keeps_a_queued_jobs_flag_so_it_cannot_time_out_before_its_claim(tmp_path: Path):
    now = [1000.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    job = _submit_on_box(pool)
    retry = queue.enqueue(
        replace(job.request, attempt=2, generation=2, timeout_seconds=60), dedupe_key="retry"
    )
    assert pool.claim("claude") is None
    queue.finish(job.id, owner="claude", handoff_comment_id="ready-1")
    now[0] += 120
    assert pool.release(job.id, owner="claude")
    dispatcher.reconcile_jobs()
    assert state(queue, retry.id) == "queued"


def _lose_with_leftovers(tmp_path: Path):
    now = [1000.0]
    dispatcher, _, queue = dispatcher_for(tmp_path, now)
    config = config_of(machines_file(tmp_path))
    pool = DevicePool(queue, config)
    transport = FakeTransport(check=255)
    dispatcher.devices = DeviceMonitor(pool, config, transport, alive=lambda *_: False)
    _qualify_on(pool, "pc")
    job = enqueue(queue, FREE, "1")
    pool.claim("claude")
    pool.attach_runner(job.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner="claude", runner=11, remote=True)
    running, = failover.jobs(queue)
    handoff = comment("ready-1", READY.format(head=sha(1)), author="claude-login", created_at=1)
    dispatcher._fail_with_leftovers(running, 11, handoff, now[0])
    assert [orphan.job_id for orphan in pool.orphans()] == [job.id]
    now[0] += 1
    return dispatcher, pool, queue, transport, job


def test_a_retry_held_by_leftovers_is_signaled_then_queued_once_the_orphan_is_gone(tmp_path: Path):
    dispatcher, pool, queue, transport, job = _lose_with_leftovers(tmp_path)
    dispatcher.reconcile_jobs()
    assert _states(queue) == ["submitted"] and state(queue, job.id) == "failed"
    _assert_signaled(queue, job)

    transport.check = 0
    dispatcher.reconcile_jobs()
    assert pool.orphans() == [] and _states(queue) == ["ended"]
    dispatcher.reconcile_jobs()
    assert _flags(queue) == []
    assert pool.claim("claude")[0].request.attempt == 2


def test_an_orphan_dropped_without_a_worker_check_leaves_its_attempt_submitted(tmp_path: Path):
    dispatcher, pool, queue, _, job = _lose_with_leftovers(tmp_path)
    pc = dispatcher.devices.config.device("pc")
    dispatcher.devices.config = replace(
        dispatcher.devices.config, devices=(replace(pc, ssh_alias=None, tailscale_name=None),)
    )
    dispatcher.reconcile_jobs()
    assert pool.orphans() == [] and _states(queue) == ["submitted"]
    dispatcher.reconcile_jobs()
    _assert_signaled(queue, job)


@pytest.mark.parametrize("later", ["running", "link-dropped", "refused"])
def test_a_gone_orphan_settles_only_its_own_attempt(tmp_path: Path, later: str):
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    pool.forget_orphan("never-lost")
    _qualify_on(pool, "box")
    job = enqueue(queue, FREE, "1")

    def start() -> None:
        assert pool.claim("claude")[0].id == job.id
        pool.attach_worker(job.id, owner="claude", pid=os.getpid(), start="s")
        now[0] += 1

    start()
    with queue.connect() as conn:
        orphan_slot(conn, job.id, now[0])
        conn.execute("UPDATE jobs SET state = 'queued' WHERE id = ?", (job.id,))
        proof.withdraw(conn, FREE, "build")
    now[0] += 1
    if later == "refused":
        with queue.connect() as conn:
            conn.execute("DELETE FROM device_orphans")
    start()
    if later == "link-dropped":
        _drop_link(queue, job.id)
    if later == "refused":
        with queue.connect() as conn:
            orphan_slot(conn, job.id, now[0])
            job_state.record_job_event(conn, job.id, job_state.FAILED_UNSTARTED, "never ran", now[0])
            proof.settle_unstarted(conn, now[0])
    pool.forget_orphan(job.id)
    pool.forget_orphan(job.id)
    assert _states(queue) == (["submitted", "refused"] if later == "refused" else ["ended", "submitted"])


def _failed_base_update_holding_its_slot(tmp_path: Path):
    board = Board(tmp_path)
    config = config_of(machines_file(tmp_path))
    pool = DevicePool(board.queue, config)
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    pr.conflict()
    del pr.ci[sha(1)]
    board.ready(pr, sha(1))
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    with board.queue.connect() as conn:
        req = proof.require(conn, REPO, "fix", _probes(), 3600, "operator", board.now[0])
        env = proof.environment_digest(config, config.device("pc"), "claude", "claude-default")
        proof.store(conn, _passing_receipt(req, env, device="pc", observed_at=board.now[0]))
    job, _ = pool.claim("claude")
    assert job.request.action == "fix"
    tag = pool.attach_worker(job.id, owner="claude", remote=True)
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    with board.queue.connect() as conn:
        job_state.record_job_event(
            conn, job.id, job_state.LINK_DROP, link_drop_detail("pc", "1m", tag), board.now[0]
        )
    pr.push(sha(2), state="dirty")
    del pr.ci[sha(2)]
    return board, pool, job


def test_a_merge_only_retry_at_a_moved_head_ignores_the_old_heads_attempt(tmp_path: Path):
    board, pool, job = _failed_base_update_holding_its_slot(tmp_path)
    same_head = replace(job.request, attempt=2, generation=2)
    assert board.queue.enqueue_retry(job.id, same_head, dedupe_key="same-head") is None
    _assert_signaled(board.queue, job)
    board.poll()
    retry = board.jobs("fix", "42")[-1]
    assert (retry["attempt"], retry["head"], retry["state"]) == (2, sha(2), "queued")
    assert _flags(board.queue) == []
    assert pool.placement(job.id) is None


def test_a_merge_only_retry_waits_for_an_attempt_at_the_new_head(tmp_path: Path):
    board, pool, job = _failed_base_update_holding_its_slot(tmp_path)
    with board.queue.connect() as conn:
        conn.execute(f"UPDATE {proof.ATTEMPTS_TABLE} SET head = ?", (sha(2),))
    for _ in range(2):
        board.poll()
        assert pool.claim("claude") is None
        assert [row["id"] for row in board.jobs("fix", "42")] == [job.id]
        assert pool.placement(job.id) is not None
        _assert_signaled(board.queue, job)

    assert pool.release(job.id, owner="claude")
    board.poll()
    assert board.jobs("fix", "42")[-1]["attempt"] == 2
    assert _flags(board.queue) == []


def test_ordinary_claims_record_no_attempts(tmp_path: Path):
    _, pool, queue = dispatcher_for(tmp_path, [1000.0])

    def run(key: str, repo: str) -> None:
        job = enqueue(queue, repo, key)
        assert pool.claim("claude")[0].id == job.id
        pool.attach_worker(job.id, owner="claude", pid=os.getpid(), start="s")
        queue.finish(job.id, owner="claude", handoff_comment_id=f"ready-{key}")
        assert pool.release(job.id, owner="claude")

    run("1", FREE)
    _qualify_on(pool, "pc", repo=PINNED)
    run("2", FREE)
    with queue.connect() as conn:
        assert proof.ATTEMPTS_TABLE not in _tables(conn)
    run("3", PINNED)
    run("4", FREE)
    assert [row["ticket_id"] for row in _attempts(queue)] == ["3"]


def _write_machines_yml(
    path: Path,
    *,
    home: str = "/home/{bot}",
    accounts: str = "",
) -> MachinesConfig:
    body = (
        "orch_host: mac\n"
        "devices:\n"
        "  - name: mac\n"
        "    tailscale_name: mac.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses:\n"
        "      claude: claude-bot\n"
        "    workdir_root: /Users/{bot}/work\n"
        "    ssh_alias: factory-mac-{bot}\n"
        "    factory_root: /Users/{bot}/factory\n"
        f"    home: {home}\n"
        "  - name: pc\n"
        "    tailscale_name: pc.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses:\n"
        "      claude: claude-bot\n"
        "    workdir_root: /home/{bot}/work\n"
        "    ssh_alias: factory-pc-{bot}\n"
        "    factory_root: /home/{bot}/factory\n"
        f"    home: {home}\n"
        + accounts
    )
    path.write_text(body, encoding="utf-8")
    config, findings = load_machines_yml(path, overlay=False)
    assert config is not None and not [f for f in findings if f.severity == "error"], findings
    return config


def _good_reply(login: str = "claude-bot", count: int = 2) -> Exchanged:
    lines = ["profile noise", "ORCH-PROOF-BEGIN", f"ORCH-PROOF-USER {login}"]
    lines.extend(f"ORCH-PROOF-CAP {i} 0" for i in range(count))
    lines.append("ORCH-PROOF-END")
    return Exchanged(0, ("\n".join(lines) + "\n").encode(), "")


def test_operator_opt_in_requires_explicit_age_owner_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)
    db = tmp_path / "jobs.db"
    SQLiteJobQueue(db, clock=lambda: 1000.0)
    base = ["--db", str(db), "require", "--repo", FREE, "--action", "build"]

    for bad_argv in (
        ["require", "--repo", FREE, "--action", "build", "--probe", "browser=true", "--max-age", "60", "--by", "max"],
        [*base, "--probe", "browser=true", "--by", "max"],
        [*base, "--probe", "browser=true", "--max-age", "90000", "--by", "max"],
        ["--db", str(db), "require", "--repo", FREE, "--action", "qa", "--probe", "browser=true", "--max-age", "60", "--by", "max"],
        [*base, "--probe", "browser=", "--max-age", "60", "--by", "max"],
        [*base, "--probe", "browser=true", "--max-age", "60"],
    ):
        assert proof.main(bad_argv, clock=lambda: 1000.0) == 2, bad_argv

    with sqlite3.connect(db) as conn:
        assert proof.REQUIREMENTS_TABLE not in _tables(conn)

    assert proof.main(
        [
            *base,
            "--probe", "browser=playwright --version",
            "--probe", "docker=docker info",
            "--max-age", "300",
            "--by", "operator",
        ],
        clock=lambda: 1000.0,
    ) == 0

    with sqlite3.connect(db) as conn:
        req = proof.get_requirement(conn, FREE, "build")
        assert req is not None
        assert req.set_by == "operator"
        assert req.max_age_seconds == 300.0
        assert dict(req.probes) == {"browser": ("playwright", "--version"), "docker": ("docker", "info")}

    monkeypatch.setenv("ORCH_DB", str(db))
    assert proof.main(["withdraw", "--repo", FREE, "--action", "build"]) == 0
    with sqlite3.connect(db) as conn:
        assert proof.get_requirement(conn, FREE, "build") is None


def test_operator_measure_stores_a_receipt_for_that_exact_pair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "jobs.db"
    machines = tmp_path / "machines.yml"
    config = _write_machines_yml(
        machines,
        accounts="accounts:\n  - id: claude-b\n    harness: claude\n    signed_in_on: [mac]\n",
    )
    queue = SQLiteJobQueue(db, clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    assert proof.main(
        [
            "--db", str(db), "require", "--repo", FREE, "--action", "build",
            "--probe", "browser=playwright --version",
            "--probe", "docker=docker info",
            "--max-age", "300", "--by", "operator",
        ],
        clock=lambda: 1000.0,
    ) == 0
    capsys.readouterr()

    transport = _CannedTransport(_good_reply("claude-bot", 2))
    assert proof.main(
        [
            "--db", str(db), "--machines", str(machines), "measure",
            "--repo", FREE, "--action", "build",
            "--harness", "claude", "--account", "claude-default", "--device", "mac",
        ],
        transport=transport,
        clock=lambda: 1000.0,
    ) == 0
    output = capsys.readouterr().out
    lines = output.strip().splitlines()
    assert len(lines) == 2
    assert "browser" in lines[0] and MEASURED in lines[0] and "0" in lines[0]
    assert "docker" in lines[1] and MEASURED in lines[1] and "0" in lines[1]
    assert "profile noise" not in output and "/home/" not in output and "/Users/" not in output

    mac = config.device("mac")
    assert mac is not None
    expected_env = proof.environment_digest(config, mac, "claude", "claude-default")
    with queue.connect() as conn:
        req = proof.get_requirement(conn, FREE, "build")
        receipt = proof.get_receipt(conn, FREE, "claude", "claude-default", "mac")
        other_receipt = proof.get_receipt(conn, FREE, "claude", "claude-b", "mac")
    assert req is not None and receipt is not None
    assert (receipt.repo, receipt.harness, receipt.account, receipt.device, receipt.environment_digest) == (
        FREE, "claude", "claude-default", "mac", expected_env
    )
    other_env = proof.environment_digest(config, mac, "claude", "claude-b")
    assert proof.assess(
        req, other_receipt, harness="claude", account="claude-b", device="mac", environment=other_env, now=1000.0
    ) == proof.Verdict(False, reason="no receipt")

    assert proof.main(
        ["--db", str(db), "--machines", str(machines), "status", "--repo", FREE],
        clock=lambda: 1000.0,
    ) == 0
    status_out = capsys.readouterr().out
    assert expected_env[:12] in status_out and expected_env not in status_out
    assert req.probe_digest[:12] in status_out and req.probe_digest not in status_out

    wrong_user = _CannedTransport(_good_reply("other-user", 2))
    assert proof.main(
        [
            "--db", str(db), "--machines", str(machines), "measure",
            "--repo", FREE, "--action", "build",
            "--harness", "claude", "--account", "claude-default", "--device", "mac",
        ],
        transport=wrong_user,
        clock=lambda: 1001.0,
    ) == 0
    capsys.readouterr()
    with queue.connect() as conn:
        revoked = proof.get_receipt(conn, FREE, "claude", "claude-default", "mac")
    assert revoked is not None
    assert set(revoked.capabilities.values()) == {proof.CapabilityResult(UNVERIFIED)}
    job = enqueue(queue, FREE, "1")
    assert pool.claim("claude") is None
    assert state(queue, job.id) == "queued"


def test_status_is_read_only_and_ordinary_jobs_are_unaffected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "jobs.db"
    config, _ = _config()
    queue = SQLiteJobQueue(db, clock=lambda: 1000.0)
    pool = DevicePool(queue, config)
    with queue.connect() as conn:
        before = _tables(conn)

    assert proof.main(["--db", str(db), "status"], clock=lambda: 1000.0) == 0
    capsys.readouterr()
    with queue.connect() as conn:
        assert _tables(conn) == before
        assert proof.REQUIREMENTS_TABLE not in _tables(conn)
        assert proof.RECEIPTS_TABLE not in _tables(conn)
        assert proof.ATTEMPTS_TABLE not in _tables(conn)

    job = enqueue(queue, FREE, "1")
    claimed = pool.claim("claude")
    assert claimed is not None and claimed[0].id == job.id
    with queue.connect() as conn:
        assert proof.ATTEMPTS_TABLE not in _tables(conn)


def test_settle_only_ends_a_submitted_attempt(tmp_path: Path) -> None:
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    db = tmp_path / "d.db"
    _qualify_on(pool, "box", "mac", "pc")

    j_claimed = enqueue(queue, FREE, "1")
    assert pool.claim("claude")[0].id == j_claimed.id

    j_refused = enqueue(queue, FREE, "2")
    assert pool.claim("claude")[0].id == j_refused.id
    pool.attach_worker(j_refused.id, owner="claude", pid=os.getpid(), start="s")
    _early_exit(queue, j_refused.id, retry=False)

    j_ended = enqueue(queue, FREE, "3")
    assert pool.claim("claude")[0].id == j_ended.id
    pool.attach_worker(j_ended.id, owner="claude", pid=os.getpid(), start="s")
    queue.finish(j_ended.id, owner="claude", handoff_comment_id="ready-3")
    assert pool.release(j_ended.id, owner="claude")

    j_submitted = enqueue(queue, FREE, "4")
    assert pool.claim("claude")[0].id == j_submitted.id
    pool.attach_worker(j_submitted.id, owner="claude", pid=os.getpid(), start="s")

    with queue.connect() as conn:
        proof.settle_unstarted(conn, now[0])
    by_state = {row["state"]: row for row in _attempts(queue)}
    assert set(by_state) == {"claimed", "refused", "ended", "submitted"}
    before = [tuple(row) for row in _attempts(queue)]
    with queue.connect() as conn:
        events_before = conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]

    assert proof.main(
        ["--db", str(db), "settle", "--attempt", str(by_state["submitted"]["id"]), "--by", "operator"],
        clock=lambda: 1010.0,
    ) == 2
    for target_id in (
        by_state["claimed"]["id"],
        by_state["refused"]["id"],
        by_state["ended"]["id"],
        999999,
    ):
        assert proof.main(
            [
                "--db", str(db), "settle", "--attempt", str(target_id),
                "--confirmed-gone", "--by", "operator",
            ],
            clock=lambda: 1010.0,
        ) == 1

    assert [tuple(row) for row in _attempts(queue)] == before
    with queue.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0] == events_before

    submitted_id = by_state["submitted"]["id"]
    assert proof.main(
        [
            "--db", str(db), "settle", "--attempt", str(submitted_id),
            "--confirmed-gone", "--by", "operator",
        ],
        clock=lambda: 1020.0,
    ) == 0

    after = {row["id"]: row for row in _attempts(queue)}
    settled = after[submitted_id]
    assert settled["state"] == "ended"
    assert settled["settled_at"] == 1020.0
    assert tuple(settled)[:11] == tuple(by_state["submitted"])[:11]
    with queue.connect() as conn:
        events = conn.execute(
            "SELECT job_id, event, detail, recorded_at FROM job_events WHERE event = ?",
            (proof.SETTLED_EVENT,),
        ).fetchall()
    assert [tuple(row) for row in events] == [
        (j_submitted.id, "qa-proof-settled", f"attempt {submitted_id} confirmed gone by operator", 1020.0)
    ]


def test_settle_does_not_release_a_different_scope(tmp_path: Path) -> None:
    now = [1000.0]
    _, pool, queue = dispatcher_for(tmp_path, now)
    db = tmp_path / "d.db"
    _qualify_on(pool, "box", "pc")

    job_a = queue.enqueue(
        JobRequest(
            repo=FREE, ticket_id="1", action="build", recipient="claude",
            source_comment_id="go-1", head="a" * 40, timeout_seconds=600,
        ),
        dedupe_key="a",
    )
    now[0] += 1
    job_b = queue.enqueue(
        JobRequest(
            repo=FREE, ticket_id="1", action="build", recipient="claude",
            source_comment_id="go-1", head="b" * 40, timeout_seconds=600,
        ),
        dedupe_key="b",
    )
    assert pool.claim("claude")[0].id == job_a.id
    pool.attach_worker(job_a.id, owner="claude", pid=os.getpid())
    assert pool.claim("claude")[0].id == job_b.id
    pool.attach_worker(job_b.id, owner="claude", remote=True)
    _drop_link(queue, job_a.id)
    _drop_link(queue, job_b.id)

    attempt_a, attempt_b = _attempts(queue)
    assert (attempt_a["head"], attempt_b["head"]) == ("a" * 40, "b" * 40)

    assert proof.main(
        [
            "--db", str(db), "settle", "--attempt", str(attempt_a["id"]),
            "--confirmed-gone", "--by", "operator",
        ],
        clock=lambda: 1005.0,
    ) == 0

    claimed = pool.claim("claude")
    assert claimed is not None and claimed[0].id == job_a.id
    assert pool.claim("claude") is None
    assert state(queue, job_b.id) == "queued"
    (_, _, detail, _), = _flags(queue)
    assert "attempt unconfirmed" in detail and job_b.id[:8] in detail


def test_operator_path_from_opt_in_to_settled_retry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = [1000.0]
    machines = tmp_path / "machines.yml"
    config = _write_machines_yml(machines)
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)
    pool.config = config
    dispatcher.devices.config = config
    db = tmp_path / "d.db"
    job = enqueue(queue, FREE, "1", timeout_seconds=60)

    assert proof.main(
        [
            "--db", str(db), "require", "--repo", FREE, "--action", "build",
            "--probe", "browser=playwright --version",
            "--probe", "docker=docker info",
            "--max-age", "60", "--by", "operator",
        ],
        clock=lambda: now[0],
    ) == 0
    for now[0] in (1000.0, 1031.0, 1065.0, 1130.0):
        assert pool.claim("claude") is None
        dispatcher.reconcile_jobs()
        assert state(queue, job.id) == "queued"
        (_, _, detail, raised), = _flags(queue)
        assert raised == 1000.0 and "browser" in detail and "Next owner: operator" in detail

    other_machines = tmp_path / "machines-moved.yml"
    moved_config = _write_machines_yml(other_machines, home="/srv/{bot}")
    with queue.connect() as conn:
        req = proof.get_requirement(conn, FREE, "build")
        assert req is not None
        pc_env = proof.environment_digest(config, config.device("pc"), "claude", "claude-default")
        wrong_account = _passing_receipt(req, pc_env, account="claude-b", device="pc", observed_at=now[0])
        proof.store(conn, wrong_account)
    assert proof.assess(
        req, wrong_account, harness="claude", account="claude-default", device="pc", environment=pc_env, now=now[0]
    ) == proof.Verdict(False, reason="wrong account")
    assert pool.claim("claude") is None
    with queue.connect() as conn:
        for name in ("mac", "pc"):
            moved_env = proof.environment_digest(moved_config, moved_config.device(name), "claude", "claude-default")
            proof.store(conn, _passing_receipt(req, moved_env, device=name, observed_at=now[0]))
    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "wrong environment" in detail and "Next owner: operator" in detail

    def measure_device(name: str) -> None:
        assert proof.main(
            [
                "--db", str(db), "--machines", str(machines), "measure",
                "--repo", FREE, "--action", "build",
                "--harness", "claude", "--account", "claude-default", "--device", name,
            ],
            transport=_CannedTransport(_good_reply("claude-bot", 2)),
            clock=lambda: now[0],
        ) == 0

    measure_device("mac")
    measure_device("pc")
    now[0] += 61.0
    assert pool.claim("claude") is None
    (_, _, detail, _), = _flags(queue)
    assert "stale" in detail

    measure_device("mac")
    measure_device("pc")
    placed = pool.claim("claude")
    assert placed is not None and placed[0].id == job.id
    first = placed[1].device
    other = {"mac": "pc", "pc": "mac"}[first]

    now[0] += 61.0
    measure_device(other)
    pool.attach_runner(job.id, owner="claude", pid=7, start="s", alive=lambda *_: True)
    with pytest.raises(QueueError, match=f"start refused: stale for claude/claude-default on {first}"):
        pool.attach_worker(job.id, owner="claude", runner=7, remote=True)
    assert pool.requeue_unstarted(job.id, owner="claude", runner=7, reason="start refused")
    fallback = pool.claim("claude")
    assert fallback is not None and fallback[0].id == job.id and fallback[1].device == other

    tag = pool.attach_worker(job.id, owner="claude", remote=True)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    with queue.connect() as conn:
        job_state.record_job_event(conn, job.id, job_state.LINK_DROP, link_drop_detail(other, "1m", tag), now[0])
    now[0] += job_state.LINK_DROP_BACKOFF_SECONDS[0] + 1
    submitted = _attempts(queue)[-1]
    assert submitted["state"] == "submitted"
    for _ in range(3):
        dispatcher.reconcile_jobs()
        (only,) = failover.jobs(queue)
        assert (only.id, only.request.attempt, only.state) == (job.id, 1, "queued")
        assert pool.claim("claude") is None
        assert [row["state"] for row in _attempts(queue)] == ["refused", "submitted"]
        (_, _, detail, _), = _flags(queue)
        assert "attempt unconfirmed" in detail
        now[0] += 120

    capsys.readouterr()
    assert proof.main(["--db", str(db), "--machines", str(machines), "status", "--repo", FREE], clock=lambda: now[0]) == 0
    assert f"id={submitted['id']}" in capsys.readouterr().out

    assert proof.main(
        [
            "--db", str(db), "settle", "--attempt", str(submitted["id"]),
            "--confirmed-gone", "--by", "operator",
        ],
        clock=lambda: now[0],
    ) == 0
    measure_device(other)
    retry = pool.claim("claude")
    assert retry is not None and retry[0].id == job.id
    assert _flags(queue) == []
    pool.attach_worker(job.id, owner="claude", remote=True)
    identities_before_prune = [tuple(row)[:11] for row in _attempts(queue)]

    now[0] += 7 * 3600
    other_job = enqueue(queue, PINNED, "2")
    assert pool.claim("claude")[0].id == other_job.id
    with queue.connect() as conn:
        placed_jobs = [row[0] for row in conn.execute("SELECT job_id FROM account_placements")]
    assert placed_jobs == [other_job.id]
    final_attempts = _attempts(queue)
    assert [row["state"] for row in final_attempts] == ["refused", "ended", "submitted"]
    assert [tuple(row)[:11] for row in final_attempts] == identities_before_prune
