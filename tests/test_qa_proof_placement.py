from __future__ import annotations

import os
import pwd
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_proof_placement as proof
from lib.machines_yml import Account, Device, MachinesConfig
from lib.qa_capabilities import MEASURED, UNAVAILABLE, UNVERIFIED
from lib.remote import SSH_UNREACHABLE, Exchanged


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
