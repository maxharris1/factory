"""The waiter preflights the harness login before it launches a job (#1334).

A placed run whose `claude auth status` (or `codex login status`) says not
logged in never starts. The waiter holds that account@device pair for the
doctor (lib/account_doctor.py) and requeues the job with no round, attempt or
free requeue charged, so a bad login never burns a ticket retry or sticks the
ticket job-failed-2.
"""

from __future__ import annotations

import contextlib
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from lib import account_doctor, github_app_token, usage_refresh
from lib.device_pool import account_loads
from lib.job_state import MAX_FREE_REQUEUES, free_requeues
from lib.machines_yml import load_machines_yml
from lib.remote import SSH_UNREACHABLE, Exchanged
from tests.test_account_doctor import (
    CURSOR_PARTIAL,
    CURSOR_SIGNED_IN,
    CURSOR_SIGNED_OUT,
    SIGNED_OUT_CLAUDE,
    claude_reply,
    framed,
)
from tests.test_skill_preflight import with_job_events
from tests.test_waiter import FakeSpawn, enqueue, slots, state
from tests.test_waiter_remote import make_waiter, remote_machines


@pytest.fixture
def _login_preflight():
    """The real login check, over the suite-wide no-op in tests/conftest.py."""


class LoginTransport:
    def __init__(self, reply: bytes, code: int = 0) -> None:
        self.reply = reply
        self.code = code
        self.aliases: list[str] = []
        self.scripts: list[str] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.aliases.append(argv[-2])
        self.scripts.append(argv[-1])
        return Exchanged(self.code, self.reply, "")


def pc_config(tmp_path: Path):
    config, findings = load_machines_yml(remote_machines(tmp_path, box_enabled=False))
    assert config is not None, findings
    return config


def check(tmp_path: Path, harness: str, transport: LoginTransport) -> None:
    config = pc_config(tmp_path)
    account = config.device("pc").account_for(harness)
    account_doctor.check_login(transport, config, config.device("pc"), harness, account, {})


@pytest.mark.parametrize("harness, reply", [
    ("claude", framed((0, 1, SIGNED_OUT_CLAUDE))),
    ("codex", framed((0, 1, b"Not logged in\n"))),
    ("cursor", framed((0, 0, CURSOR_SIGNED_OUT))),
], ids=["claude", "codex", "cursor"])
def test_a_signed_out_login_raises_signed_out(tmp_path: Path, harness: str, reply: bytes) -> None:
    transport = LoginTransport(reply)
    with pytest.raises(account_doctor.SignedOut) as raised:
        check(tmp_path, harness, transport)
    assert transport.aliases == [f"fakepc-{harness}-bot"]
    assert account_doctor._STATUS[harness].command in transport.scripts[0]
    assert raised.value.device == "pc"
    assert raised.value.account == pc_config(tmp_path).device("pc").account_for(harness)


@pytest.mark.parametrize("harness, transport", [
    ("claude", LoginTransport(framed((0, 0, claude_reply())))),
    ("codex", LoginTransport(framed((0, 0, b"Logged in using ChatGPT\n")))),
    ("cursor", LoginTransport(framed((0, 0, CURSOR_SIGNED_IN)))),
    ("cursor", LoginTransport(framed((0, 0, CURSOR_PARTIAL)))),
    ("claude", LoginTransport(b"", code=SSH_UNREACHABLE)),
    ("claude", LoginTransport(framed((0, 0, b"not json")))),
    ("claude", LoginTransport(b"no frame at all")),
], ids=["claude-ok", "codex-ok", "cursor-ok", "cursor-partial", "unreachable", "not-understood", "no-reply"])
def test_a_login_not_read_as_signed_out_passes(tmp_path: Path, harness: str, transport: LoginTransport) -> None:
    check(tmp_path, harness, transport)
    assert len(transport.aliases) == 1


def pc_waiter(tmp_path: Path, transport: LoginTransport):
    spawn = FakeSpawn()
    log: list[str] = []
    waiter, queue, db = make_waiter(
        tmp_path, remote_machines(tmp_path, box_enabled=False), spawn, log=log, transport=transport
    )
    with_job_events(db)
    return waiter, queue, db, spawn, log


def events_of(db: Path, job_id: str) -> list[tuple[str, str]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()


def counters(db: Path, job_id: str) -> tuple[int, int]:
    with sqlite3.connect(db) as connection:
        return connection.execute("SELECT attempt, generation FROM jobs WHERE id = ?", (job_id,)).fetchone()


def holds(db: Path) -> set[tuple[str, str, str]]:
    with contextlib.closing(sqlite3.connect(db)) as connection:
        return {
            (hold.account, hold.device, hold.source)
            for hold in account_doctor._holds(connection).values()
        }


def test_a_signed_out_preflight_does_not_launch_and_holds_the_pair(tmp_path: Path) -> None:
    transport = LoginTransport(framed((0, 1, SIGNED_OUT_CLAUDE)))
    waiter, queue, db, spawn, log = pc_waiter(tmp_path, transport)
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    assert waiter.step() is None

    assert spawn.calls == [], "the harness never starts on a signed-out login"
    assert transport.aliases == ["fakepc-claude-bot"]
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before, "no attempt or generation is charged"
    assert slots(db) == {}
    assert holds(db) == {("claude-default", "pc", "preflight")}
    [(event, detail)] = events_of(db, job_id)
    assert event == "requeued-signed-out"
    assert detail.endswith("; requeued, no round or attempt charged")
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0, "no free requeue is spent"
    assert any("signed out" in line and "requeued" in line for line in log), log


def test_repeated_signed_out_preflights_never_burn_a_retry(tmp_path: Path) -> None:
    transport = LoginTransport(framed((0, 1, SIGNED_OUT_CLAUDE)))
    waiter, queue, db, spawn, _ = pc_waiter(tmp_path, transport)
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    for _ in range(MAX_FREE_REQUEUES + 3):
        assert waiter.step() is None

    assert spawn.calls == []
    assert state(db, job_id) == "queued", "a bad login never fails the job, so T6 never retries it"
    assert counters(db, job_id) == before
    assert [event for event, _ in events_of(db, job_id)] == ["requeued-signed-out"], "the hold keeps placement off the pair"
    assert holds(db) == {("claude-default", "pc", "preflight")}, "one hold however many launches fail"


def test_a_signed_in_preflight_launches(tmp_path: Path) -> None:
    transport = LoginTransport(framed((0, 0, claude_reply())))
    waiter, queue, db, spawn, _ = pc_waiter(tmp_path, transport)
    job_id = enqueue(queue, "a")

    assert waiter.step() == job_id

    assert len(spawn.calls) == 1
    assert transport.aliases == ["fakepc-claude-bot"]
    assert holds(db) == set()


class ShellTransport:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.env = dict(env)

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        done = subprocess.run(["/bin/sh", "-c", argv[-1]], env=self.env, input=input, capture_output=True,
                              timeout=timeout, check=False)
        return Exchanged(done.returncode, done.stdout, done.stderr.decode())


def fake_harnesses(
    folder: Path,
    signed_in: str | None,
    *,
    gh_state: str | None = "success",
    gh_env_log: Path | None = None,
    gh_stderr: str = "",
    gh_legacy: str | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, home, tokens, yes, no in (
        ("claude", "CLAUDE_CONFIG_DIR", "$CLAUDE_CODE_OAUTH_TOKEN$ANTHROPIC_API_KEY$ANTHROPIC_AUTH_TOKEN",
         "printf '%s\\n' " + shlex.quote(claude_reply().decode()),
         "printf '%s\\n' " + shlex.quote(SIGNED_OUT_CLAUDE.decode()) + "; exit 1"),
        ("codex", "CODEX_HOME", "$OPENAI_API_KEY$CODEX_API_KEY",
         "echo 'Logged in using ChatGPT' >&2", "echo 'Not logged in' >&2; exit 1"),
    ):
        fake = folder / name
        fake.write_text(
            "#!/bin/sh\n"
            f'if [ "${{{home}:-}}" = {shlex.quote(signed_in or "")} ] && [ -z "{tokens}" ]; then {yes}; else {no}; fi\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
    gh_path = folder / "gh"
    if gh_state is None and gh_legacy is None:
        gh_path.unlink(missing_ok=True)
        return folder
    log_line = (
        f"printf '%s|%s|%s\\n' \"${{ORCH_JOB_BOT:-}}\" \"${{GH_REPO:-}}\" "
        f"\"$(env | cut -d= -f1 | tr '\\n' ' ')\" >> {shlex.quote(str(gh_env_log))}\n"
        if gh_env_log is not None
        else ""
    )
    err_line = f"printf '%s\\n' {shlex.quote(gh_stderr)} >&2\n" if gh_stderr else ""
    if gh_legacy is not None:
        legacy_replies = {
            "none": (
                "printf 'You are not logged into any GitHub hosts. To log in, run: gh auth login\\n' >&2\n"
                f"{err_line}exit 1\n"
            ),
            "error": (
                "printf 'github.com\\n  X Failed to log in to github.com account claude-bot (hosts.yml)\\n"
                "  - The token in hosts.yml is invalid.\\n' >&2\n"
                f"{err_line}exit 1\n"
            ),
            "success": "printf 'github.com\\n  Logged in to github.com account claude-bot\\n'\nexit 0\n",
        }
        gh_path.write_text(
            "#!/bin/sh\n"
            f"{log_line}"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "--json" ]; then\n'
            "    printf 'unknown flag: --json\\n' >&2\n"
            f"    {err_line}exit 1\n"
            "  fi\n"
            '  if [ "$arg" = "--help" ]; then\n'
            "    printf 'FLAGS\\n  -a, --active\\n  -h, --hostname string\\n'\n"
            "    exit 0\n"
            "  fi\n"
            "done\n"
            f"{legacy_replies[gh_legacy]}",
            encoding="utf-8",
        )
    else:
        out_line = f"printf '%s\\n' {shlex.quote(gh_state)}\n" if gh_state else ""
        gh_path.write_text(f"#!/bin/sh\n{log_line}{out_line}{err_line}exit 0\n", encoding="utf-8")
    gh_path.chmod(0o755)
    return folder


ACCOUNT_MACHINES = """\
accounts:
  - {{id: claude-b, harness: claude, signed_in_on: [box, pc]}}
  - {{id: codex-b, harness: codex, signed_in_on: [box, pc]}}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {{claude: claude-bot, codex: codex-bot}}
    home: {home}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 1
    harnesses: {{claude: claude-bot, codex: codex-bot}}
    workdir_root: {home}/work
    ssh_alias: pc-{{bot}}
    factory_root: /srv/factory
    home: {home}
"""
PROFILE_HOMES = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
PROFILE_TOKENS = {"claude": "CLAUDE_CODE_OAUTH_TOKEN", "codex": "OPENAI_API_KEY"}


def account_config(tmp_path: Path):
    path = tmp_path / "machines.yml"
    path.write_text(ACCOUNT_MACHINES.format(home=tmp_path / "home"), encoding="utf-8")
    config, findings = load_machines_yml(path)
    assert config is not None, findings
    return config


def login_environment(tmp_path: Path, harness: str, signed_in: str | None) -> dict[str, str]:
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        PROFILE_HOMES[harness]: str(tmp_path / "profile-login"),
        PROFILE_TOKENS[harness]: "sk-planted",
    }


def remote_transport(tmp_path: Path, environment: Mapping[str, str]) -> ShellTransport:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".bash_profile").write_text(
        "".join(f"export {name}={shlex.quote(value)}\n" for name, value in environment.items() if name != "HOME"),
        encoding="utf-8",
    )
    return ShellTransport({"HOME": str(home), "PATH": "/usr/bin:/bin"})


@pytest.mark.parametrize("where", ["local", "remote"])
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_own_login_is_read_through_the_profile_config_folder(tmp_path: Path, where: str, harness: str) -> None:
    config = account_config(tmp_path)
    environment = login_environment(tmp_path, harness, signed_in=None)
    device = config.device("box" if where == "local" else "pc")
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")

    with pytest.raises(account_doctor.SignedOut) as raised:
        account_doctor.check_login(transport, config, device, harness, f"{harness}-default", environment)

    assert (raised.value.account, raised.value.device) == (f"{harness}-default", device.name)


@pytest.mark.parametrize("where", ["local", "remote"])
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_an_account_folder_is_read_without_the_profile_folder_or_tokens(
    tmp_path: Path, where: str, harness: str
) -> None:
    config = account_config(tmp_path)
    device = config.device("box" if where == "local" else "pc")
    account = f"{harness}-b"
    folder = config.account_home(device.name, harness, account)
    environment = login_environment(tmp_path, harness, signed_in=folder)
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")

    account_doctor.check_login(transport, config, device, harness, account, environment)

    signed_out = login_environment(tmp_path, harness, signed_in=str(tmp_path / "elsewhere"))
    transport = remote_transport(tmp_path, signed_out) if where == "remote" else transport
    with pytest.raises(account_doctor.SignedOut):
        account_doctor.check_login(transport, config, device, harness, account, signed_out)


GEMINI_MACHINES = """\
accounts:
  - {{id: gemini-ultra, harness: gemini, plan: ultra}}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {{gemini: {{bot: gemini-bot, account: gemini-ultra}}}}
    home: {home}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 1
    harnesses: {{gemini: {{bot: gemini-bot, account: gemini-ultra}}}}
    workdir_root: {home}/work
    ssh_alias: pc-{{bot}}
    factory_root: /srv/factory
    home: {home}
"""


@pytest.mark.parametrize("where", ["local", "remote"])
def test_the_gemini_preflight_runs_agy_models_with_every_profile_override_unset(tmp_path: Path, where: str) -> None:
    from tests.test_gemini_driver import PLANTED_LOGIN, FakeAgy

    path = tmp_path / "machines.yml"
    path.write_text(GEMINI_MACHINES.format(home=tmp_path / "home"), encoding="utf-8")
    config, findings = load_machines_yml(path)
    assert config is not None, findings
    device = config.device("box" if where == "local" else "pc")
    agy = FakeAgy(tmp_path)
    environment = {"PATH": f"{agy.bin}:/usr/bin:/bin", "HOME": str(tmp_path / "home"), **PLANTED_LOGIN}
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")

    account_doctor.check_login(transport, config, device, "gemini", "gemini-ultra", environment)
    agy.answer("signed-out")
    with pytest.raises(account_doctor.SignedOut):
        account_doctor.check_login(transport, config, device, "gemini", "gemini-ultra", environment)

    calls = agy.calls()
    assert [args for _, args in calls] == ["models", "models"]
    assert [names & set(PLANTED_LOGIN) for names, _ in calls] == [set(), set()]


def box_waiter(tmp_path: Path, signed_in: str | None, *, gh_state: str | None = "success"):
    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in, gh_state=gh_state)
    waiter, queue, db = make_waiter(
        tmp_path, remote_machines(tmp_path, pc=False), spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}, transport=LoginTransport(b""),
    )
    with_job_events(db)
    return waiter, queue, db, spawn


def hold_details(db: Path) -> list[tuple[str, str, str, str, str | None, str | None]]:
    with contextlib.closing(sqlite3.connect(db)) as connection:
        account_doctor._ensure_holds(connection)
        return [
            tuple(row)
            for row in connection.execute(
                f"SELECT account, device, source, reason, harness_reason, gh_reason "
                f"FROM {account_doctor.HOLDS} ORDER BY account, device"
            )
        ]


def minimal_tools_dir(tmp_path: Path) -> Path:
    tools = tmp_path / "no-gh-tools"
    tools.mkdir(exist_ok=True)
    for tool in ("sh", "bash", "env", "cat", "cut", "tr"):
        resolved = shutil.which(tool)
        assert resolved is not None
        link = tools / tool
        if not link.exists():
            link.symlink_to(resolved)
    return tools


def test_a_signed_out_local_login_does_not_launch_or_charge_a_retry(tmp_path: Path) -> None:
    waiter, queue, db, spawn = box_waiter(tmp_path, signed_in=str(tmp_path / "elsewhere"))
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    for _ in range(MAX_FREE_REQUEUES + 1):
        assert waiter.step() is None

    assert spawn.calls == [], "the harness never starts on a signed-out local login"
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    assert holds(db) == {("claude-default", "box", "preflight")}
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0


def test_a_signed_in_local_login_launches(tmp_path: Path) -> None:
    waiter, queue, db, spawn = box_waiter(tmp_path, signed_in=None)
    job_id = enqueue(queue, "a")

    assert waiter.step() == job_id

    assert len(spawn.calls) == 1
    assert holds(db) == set()


@pytest.mark.parametrize("gh_frame, expected_detail", [
    ((0, "none"), account_doctor.GH_NOT_LOGGED_IN),
    ((0, "error"), account_doctor.GH_NOT_LOGGED_IN),
    ((127, "unclear"), account_doctor.GH_CLI_NOT_FOUND),
], ids=["gh-none", "gh-error", "gh-cli-not-found"])
def test_remote_check_login_raises_signed_out_on_definite_gh_failure(
    tmp_path: Path, gh_frame: tuple[int, str], expected_detail: str
) -> None:
    config = pc_config(tmp_path)
    pc = config.device("pc")
    account = pc.account_for("claude")
    transport = LoginTransport(framed((0, 0, claude_reply()), gh=gh_frame))

    with pytest.raises(account_doctor.SignedOut) as raised:
        account_doctor.check_login(transport, config, pc, "claude", account, {}, repo="owner/repo")

    assert (raised.value.account, raised.value.device, raised.value.detail) == (account, "pc", expected_detail)


@pytest.mark.parametrize("gh_frame, repo", [
    ((0, "timeout"), "owner/repo"),
    ((0, "unclear"), "owner/repo"),
    ((1, "error"), "owner/repo"),
    (None, "owner/repo"),
    ((0, "none"), None),
], ids=["timeout", "unclear", "nonzero", "missing-frame", "repo-none"])
def test_remote_check_login_passes_on_inconclusive_or_unprobed_gh(
    tmp_path: Path, gh_frame: tuple[int, str] | None, repo: str | None
) -> None:
    config = pc_config(tmp_path)
    pc = config.device("pc")
    transport = LoginTransport(framed((0, 0, claude_reply()), gh=gh_frame))

    account_doctor.check_login(transport, config, pc, "claude", pc.account_for("claude"), {}, repo=repo)
    assert len(transport.aliases) == 1


def test_remote_check_login_precedence_between_harness_and_gh(tmp_path: Path) -> None:
    config = pc_config(tmp_path)
    pc = config.device("pc")
    account = pc.account_for("claude")

    with pytest.raises(account_doctor.SignedOut) as both:
        account_doctor.check_login(
            LoginTransport(framed((0, 1, SIGNED_OUT_CLAUDE), gh=(0, "none"))),
            config, pc, "claude", account, {}, repo="owner/repo",
        )
    assert both.value.detail == account_doctor.NOT_LOGGED_IN

    with pytest.raises(account_doctor.SignedOut) as gh_only:
        account_doctor.check_login(
            LoginTransport(framed((0, 0, b"not json"), gh=(0, "none"))),
            config, pc, "claude", account, {}, repo="owner/repo",
        )
    assert gh_only.value.detail == account_doctor.GH_NOT_LOGGED_IN


@pytest.mark.parametrize("where", ["local", "remote"])
def test_shell_check_login_detects_gh_auth_states_and_missing_cli(tmp_path: Path, where: str) -> None:
    config = account_config(tmp_path)
    device = config.device("box" if where == "local" else "pc")
    account = "claude-b"
    folder = config.account_home(device.name, "claude", account)
    tools = minimal_tools_dir(tmp_path)

    def run_with(*, gh_state: str | None) -> None:
        bin_dir = fake_harnesses(tmp_path / "bin", folder, gh_state=gh_state)
        environment = {"PATH": f"{bin_dir}:{tools}", "HOME": str(tmp_path / "home")}
        transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")
        account_doctor.check_login(transport, config, device, "claude", account, environment, repo="owner/repo")

    for failing in ("none", "error"):
        with pytest.raises(account_doctor.SignedOut) as raised:
            run_with(gh_state=failing)
        assert raised.value.detail == account_doctor.GH_NOT_LOGGED_IN

    run_with(gh_state="success")

    with pytest.raises(account_doctor.SignedOut) as missing:
        run_with(gh_state=None)
    assert missing.value.detail == account_doctor.GH_CLI_NOT_FOUND


@pytest.mark.parametrize("where", ["local", "remote"])
def test_shell_check_login_strips_gh_tokens_sets_bot_and_repo_and_hides_canaries(
    tmp_path: Path, where: str
) -> None:
    config = account_config(tmp_path)
    device = config.device("box" if where == "local" else "pc")
    account = "claude-b"
    folder = config.account_home(device.name, "claude", account)
    gh_log = tmp_path / "gh-env.log"
    stderr_canary = "gh-stderr-canary-secret-42"
    stdout_canary = "gh-stdout-canary-secret-99"
    planted_tokens = {name: f"ghp_canary_{name.lower()}" for name in github_app_token.TOKEN_VARIABLES}

    bin_dir = fake_harnesses(
        tmp_path / "bin", folder, gh_state="none", gh_env_log=gh_log, gh_stderr=stderr_canary
    )
    environment = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path / "home"), **planted_tokens}
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")

    with pytest.raises(account_doctor.SignedOut) as raised:
        account_doctor.check_login(transport, config, device, "claude", account, environment, repo="owner/repo")
    assert raised.value.detail == account_doctor.GH_NOT_LOGGED_IN
    for canary in (stderr_canary, *planted_tokens.values()):
        assert canary not in str(raised.value)

    lines = gh_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    bot, repo, names = lines[0].split("|", 2)
    assert (bot, repo) == ("claude-bot", "owner/repo")
    assert not set(names.split()) & set(github_app_token.TOKEN_VARIABLES)

    fake_harnesses(tmp_path / "bin", folder, gh_state=stdout_canary, gh_stderr=stderr_canary)
    account_doctor.check_login(transport, config, device, "claude", account, environment, repo="owner/repo")


@pytest.mark.parametrize("where", ["local", "remote"])
def test_shell_check_login_supports_legacy_gh_without_json(tmp_path: Path, where: str) -> None:
    config = account_config(tmp_path)
    device = config.device("box" if where == "local" else "pc")
    account = "claude-b"
    folder = config.account_home(device.name, "claude", account)
    canary = "legacy-gh-secret-canary-88"

    for state_name in ("none", "error"):
        bin_dir = fake_harnesses(tmp_path / "bin", folder, gh_state=None, gh_legacy=state_name, gh_stderr=canary)
        environment = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path / "home")}
        transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")
        with pytest.raises(account_doctor.SignedOut) as raised:
            account_doctor.check_login(transport, config, device, "claude", account, environment, repo="owner/repo")
        assert raised.value.detail == account_doctor.GH_NOT_LOGGED_IN
        assert canary not in str(raised.value)

    bin_dir = fake_harnesses(tmp_path / "bin", folder, gh_state=None, gh_legacy="success")
    environment = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")
    account_doctor.check_login(transport, config, device, "claude", account, environment, repo="owner/repo")


@pytest.mark.parametrize("gh_frame, expected_detail", [
    ((0, "none"), account_doctor.GH_NOT_LOGGED_IN),
    ((0, "error"), account_doctor.GH_NOT_LOGGED_IN),
    ((127, "unclear"), account_doctor.GH_CLI_NOT_FOUND),
], ids=["gh-none", "gh-error", "gh-cli-not-found"])
def test_remote_waiter_gh_failure_holds_pair_and_never_burns_a_retry(
    tmp_path: Path, gh_frame: tuple[int, str], expected_detail: str
) -> None:
    transport = LoginTransport(framed((0, 0, claude_reply()), gh=gh_frame))
    waiter, queue, db, spawn, _ = pc_waiter(tmp_path, transport)
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    for _ in range(MAX_FREE_REQUEUES + 1):
        assert waiter.step() is None

    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    assert slots(db) == {}
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    [(event, detail)] = events_of(db, job_id)
    assert event == "requeued-signed-out"
    assert expected_detail in detail
    assert hold_details(db) == [("claude-default", "pc", "preflight", expected_detail, None, expected_detail)]


def test_local_waiter_gh_failure_holds_pair_and_never_burns_a_retry(tmp_path: Path) -> None:
    waiter, queue, db, spawn = box_waiter(tmp_path, signed_in=None, gh_state="none")
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    for _ in range(MAX_FREE_REQUEUES + 1):
        assert waiter.step() is None

    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    assert slots(db) == {}
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    [(event, detail)] = events_of(db, job_id)
    assert event == "requeued-signed-out"
    assert account_doctor.GH_NOT_LOGGED_IN in detail
    assert hold_details(db) == [
        ("claude-default", "box", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]


def test_gh_preflight_failure_fails_over_to_healthy_device(tmp_path: Path) -> None:
    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=None, gh_state="success")
    transport = LoginTransport(framed((0, 0, claude_reply()), gh=(0, "none")))
    waiter, queue, db = make_waiter(
        tmp_path,
        remote_machines(tmp_path, box_enabled=True, pc=True),
        spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        transport=transport,
    )
    with_job_events(db)
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        ("claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]

    assert waiter.step() == job_id
    assert len(spawn.calls) == 1
    assert slots(db) == {job_id: "box"}


def test_gh_preflight_holds_on_all_devices_leave_no_signed_in_capacity_for_harness(tmp_path: Path) -> None:
    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=None, gh_state="none")
    transport = LoginTransport(framed((0, 0, claude_reply()), gh=(0, "none")))
    machines = remote_machines(tmp_path, box_enabled=True, pc=True)
    waiter, queue, db = make_waiter(
        tmp_path,
        machines,
        spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        transport=transport,
    )
    with_job_events(db)
    enqueue(queue, "a")

    assert waiter.step() is None
    assert waiter.step() is None
    assert spawn.calls == []

    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    with contextlib.closing(sqlite3.connect(db)) as connection:
        loads = account_loads(connection, config, queue.now())
        assert loads.signed_in_on(config, "pc", "claude") == []
        assert loads.signed_in_on(config, "box", "claude") == []


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(["claude", "auth", "status"], 1),
    PermissionError("cannot execute claude"),
], ids=["timeout", "oserror"])
def test_local_preflight_checks_gh_when_harness_status_times_out_or_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    real_run = subprocess.run

    def flaky_harness_run(argv, *args, **kwargs):
        if argv and argv[0] == "claude":
            raise error
        return real_run(argv, *args, **kwargs)

    waiter, queue, db, spawn = box_waiter(tmp_path / "failing", signed_in=None, gh_state="none")
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)
    monkeypatch.setattr(account_doctor.subprocess, "run", flaky_harness_run)

    assert waiter.step() is None

    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        ("claude-default", "box", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]

    ok_waiter, ok_queue, ok_db, ok_spawn = box_waiter(tmp_path / "ok", signed_in=None, gh_state="success")
    ok_job_id = enqueue(ok_queue, "b")
    assert ok_waiter.step() == ok_job_id
    assert len(ok_spawn.calls) == 1
    assert holds(ok_db) == set()


def test_remote_preflight_checks_gh_when_harness_status_times_out(tmp_path: Path) -> None:
    class HungHarnessTransport:
        def __init__(self, *, reached_begin: bool) -> None:
            self.reached_begin = reached_begin
            self.scripts: list[str] = []

        def run(self, argv: Sequence[str], *, timeout: float) -> int:
            return 0

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            script = argv[-1]
            self.scripts.append(script)
            if "claude auth status" in script:
                out = b"\nORCH-ACCOUNTS-BEGIN\n" if self.reached_begin else b""
                return Exchanged(-9, out, "", timed_out=True)
            return Exchanged(0, b"\nORCH-ACCOUNTS-BEGIN\nORCH-GH 0 none\n", "")

    hung = HungHarnessTransport(reached_begin=True)
    hung_dir = tmp_path / "hung"
    hung_dir.mkdir()
    waiter, queue, db, spawn, _ = pc_waiter(hung_dir, hung)
    job_id = enqueue(queue, "a")
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    assert len(hung.scripts) == 2
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        ("claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]

    ssh_down = HungHarnessTransport(reached_begin=False)
    down_dir = tmp_path / "ssh-down"
    down_dir.mkdir()
    ok_waiter, ok_queue, ok_db, ok_spawn, _ = pc_waiter(down_dir, ssh_down)
    ok_job_id = enqueue(ok_queue, "b")
    assert ok_waiter.step() == ok_job_id
    assert len(ssh_down.scripts) == 1
    assert len(ok_spawn.calls) == 1
    assert holds(ok_db) == set()


@pytest.mark.parametrize("doctor_mode", ["repo-aware", "factory-only"])
def test_cross_owner_gh_preflight_hold_survives_factory_doctor_pass_and_fails_over(
    tmp_path: Path, doctor_mode: str
) -> None:
    factory_repo = "maxharris1/factory"
    job_repo = "client/project"
    pc_client_state = ["none"]

    class OwnerAwareTransport:
        def run(self, argv: Sequence[str], *, timeout: float) -> int:
            return 0

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            script = argv[-1]
            alias = argv[-2]
            if alias == "fakepc-codex-bot":
                return Exchanged(0, framed((0, 0, b"Logged in using ChatGPT\n"), gh=(0, "success")), "")
            if alias == "fakepc-cursor-bot":
                return Exchanged(0, framed((0, 0, CURSOR_SIGNED_IN), gh=(0, "success")), "")
            if alias == "fakepc-gemini-bot":
                return Exchanged(0, framed((0, 0, b"gemini-2.5-pro Gemini 2.5 Pro\n"), gh=(0, "success")), "")
            gh = (0, pc_client_state[0]) if f"GH_REPO={job_repo}" in script and f"GH_REPO={factory_repo}" not in script else (0, "success")
            payload = framed((0, 0, claude_reply()), gh=gh)
            if f"GH_REPO={job_repo}" in script and f"GH_REPO={factory_repo}" in script:
                payload += f"ORCH-GH-OWNER client 0 {pc_client_state[0]}\n".encode("ascii")
            return Exchanged(0, payload, "")

    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=None, gh_state="success")
    machines = remote_machines(tmp_path, box_enabled=True, pc=True)
    waiter_transport = OwnerAwareTransport()
    doctor_transport = (
        waiter_transport
        if doctor_mode == "repo-aware"
        else LoginTransport(framed((0, 0, claude_reply()), gh=(0, "success")))
    )
    waiter, queue, db = make_waiter(
        tmp_path,
        machines,
        spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        transport=waiter_transport,
    )
    with_job_events(db)
    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    job_id = enqueue(queue, "a", repo=job_repo)
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert hold_details(db) == [
        ("claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]

    usage_refresh.poll_pass(queue, doctor_transport, factory_repo, config, queue.now() + 10.0, False)
    assert hold_details(db) == [
        ("claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, None, account_doctor.GH_NOT_LOGGED_IN)
    ]

    assert waiter.step() == job_id
    assert len(spawn.calls) == 1
    assert slots(db) == {job_id: "box"}
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0

    if doctor_mode == "repo-aware":
        pc_client_state[0] = "success"
        usage_refresh.poll_pass(queue, doctor_transport, factory_repo, config, queue.now() + 130.0, False)
        assert holds(db) == set()
        with contextlib.closing(sqlite3.connect(db)) as connection:
            assert account_loads(connection, config, queue.now() + 130.0).signed_in_on(config, "pc", "claude") == [
                "claude-default"
            ]


@pytest.mark.parametrize("where", ["local", "remote"])
@pytest.mark.parametrize("gh_state, expected_gh", [
    ("none", account_doctor.GH_NOT_LOGGED_IN),
    (None, account_doctor.GH_CLI_NOT_FOUND),
], ids=["gh-not-logged-in", "gh-cli-not-found"])
def test_check_login_carries_gh_failure_and_repo_when_harness_also_signed_out(
    tmp_path: Path, where: str, gh_state: str | None, expected_gh: str
) -> None:
    config = account_config(tmp_path)
    device = config.device("box" if where == "local" else "pc")
    account = "claude-b"
    tools = minimal_tools_dir(tmp_path)
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=str(tmp_path / "elsewhere"), gh_state=gh_state)
    environment = {"PATH": f"{bin_dir}:{tools}", "HOME": str(tmp_path / "home")}
    transport = remote_transport(tmp_path, environment) if where == "remote" else LoginTransport(b"")

    with pytest.raises(account_doctor.SignedOut) as raised:
        account_doctor.check_login(transport, config, device, "claude", account, environment, repo="client/work")

    assert raised.value.detail == account_doctor.NOT_LOGGED_IN
    assert raised.value.gh_detail == expected_gh
    assert raised.value.repo == "client/work"
    assert account_doctor.NOT_LOGGED_IN in str(raised.value)
    assert expected_gh in str(raised.value)


@pytest.mark.parametrize("doctor_mode", ["repo-aware", "factory-only"])
def test_combined_harness_and_gh_preflight_hold_survives_harness_recovery_and_fails_over(
    tmp_path: Path, doctor_mode: str
) -> None:
    factory_repo = "factory/control"
    job_repo = "client/work"
    pc_harness_ok = [False]
    pc_client_state = ["none"]

    class CombinedFailureTransport:
        def run(self, argv: Sequence[str], *, timeout: float) -> int:
            return 0

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            script = argv[-1]
            alias = argv[-2]
            if alias == "fakepc-codex-bot":
                return Exchanged(0, framed((0, 0, b"Logged in using ChatGPT\n"), gh=(0, "success")), "")
            if alias == "fakepc-cursor-bot":
                return Exchanged(0, framed((0, 0, CURSOR_SIGNED_IN), gh=(0, "success")), "")
            if alias == "fakepc-gemini-bot":
                return Exchanged(0, framed((0, 0, b"gemini-2.5-pro Gemini 2.5 Pro\n"), gh=(0, "success")), "")
            harness_frame = (0, 0, claude_reply()) if pc_harness_ok[0] else (0, 1, SIGNED_OUT_CLAUDE)
            gh = (
                (0, pc_client_state[0])
                if f"GH_REPO={job_repo}" in script and f"GH_REPO={factory_repo}" not in script
                else (0, "success")
            )
            payload = framed(harness_frame, gh=gh)
            if f"GH_REPO={job_repo}" in script and f"GH_REPO={factory_repo}" in script:
                payload += f"ORCH-GH-OWNER client 0 {pc_client_state[0]}\n".encode("ascii")
            return Exchanged(0, payload, "")

    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=None, gh_state="success")
    machines = remote_machines(tmp_path, box_enabled=True, pc=True)
    waiter_transport = CombinedFailureTransport()
    doctor_transport = (
        waiter_transport
        if doctor_mode == "repo-aware"
        else LoginTransport(framed((0, 0, claude_reply()), gh=(0, "success")))
    )
    waiter, queue, db = make_waiter(
        tmp_path,
        machines,
        spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        transport=waiter_transport,
    )
    with_job_events(db)
    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    job_id = enqueue(queue, "a", repo=job_repo)
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        (
            "claude-default",
            "pc",
            "preflight",
            account_doctor.NOT_LOGGED_IN,
            account_doctor.NOT_LOGGED_IN,
            account_doctor.GH_NOT_LOGGED_IN,
        )
    ]

    pc_harness_ok[0] = True
    usage_refresh.poll_pass(queue, doctor_transport, factory_repo, config, queue.now() + 10.0, False)
    assert hold_details(db) == [
        (
            "claude-default",
            "pc",
            "preflight",
            account_doctor.GH_NOT_LOGGED_IN,
            None,
            account_doctor.GH_NOT_LOGGED_IN,
        )
    ]

    assert waiter.step() == job_id
    assert len(spawn.calls) == 1
    assert slots(db) == {job_id: "box"}
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0

    if doctor_mode == "repo-aware":
        pc_client_state[0] = "success"
        usage_refresh.poll_pass(queue, doctor_transport, factory_repo, config, queue.now() + 130.0, False)
        assert holds(db) == set()
        with contextlib.closing(sqlite3.connect(db)) as connection:
            assert account_loads(connection, config, queue.now() + 130.0).signed_in_on(config, "pc", "claude") == [
                "claude-default"
            ]


def test_combined_harness_and_gh_cli_not_found_hold_survives_inconclusive_doctor_and_fails_over(
    tmp_path: Path,
) -> None:
    spawn = FakeSpawn()
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=None, gh_state="success")
    machines = remote_machines(tmp_path, box_enabled=True, pc=True)
    waiter_transport = LoginTransport(framed((0, 1, SIGNED_OUT_CLAUDE), gh=(127, "unclear")))
    waiter, queue, db = make_waiter(
        tmp_path,
        machines,
        spawn,
        environ={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        transport=waiter_transport,
    )
    with_job_events(db)
    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    job_id = enqueue(queue, "a", repo="client/work")
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        (
            "claude-default",
            "pc",
            "preflight",
            account_doctor.NOT_LOGGED_IN,
            account_doctor.NOT_LOGGED_IN,
            account_doctor.GH_CLI_NOT_FOUND,
        )
    ]

    timeout_transport = LoginTransport(framed((0, 0, claude_reply()), gh=(0, "timeout")))
    usage_refresh.poll_pass(queue, timeout_transport, "factory/control", config, queue.now() + 10.0, False)
    assert hold_details(db) == [
        (
            "claude-default",
            "pc",
            "preflight",
            account_doctor.GH_CLI_NOT_FOUND,
            None,
            account_doctor.GH_CLI_NOT_FOUND,
        )
    ]

    with contextlib.closing(queue.connect()) as connection:
        account_doctor.run(
            connection, config, LoginTransport(framed((0, 0, claude_reply()))), queue.now() + 130.0, None
        )
    assert hold_details(db) == [
        (
            "claude-default",
            "pc",
            "preflight",
            account_doctor.GH_CLI_NOT_FOUND,
            None,
            account_doctor.GH_CLI_NOT_FOUND,
        )
    ]

    assert waiter.step() == job_id
    assert len(spawn.calls) == 1
    assert slots(db) == {job_id: "box"}
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0


@pytest.mark.parametrize("gh_state, expected_gh, expected_owners", [
    ("none", account_doctor.GH_NOT_LOGGED_IN, {"client"}),
    (None, account_doctor.GH_CLI_NOT_FOUND, set()),
], ids=["gh-not-logged-in", "gh-cli-not-found"])
def test_local_combined_harness_and_gh_preflight_records_both_tracks(
    tmp_path: Path, gh_state: str | None, expected_gh: str, expected_owners: set[str]
) -> None:
    spawn = FakeSpawn()
    tools = minimal_tools_dir(tmp_path)
    bin_dir = fake_harnesses(tmp_path / "bin", signed_in=str(tmp_path / "elsewhere"), gh_state=gh_state)
    waiter, queue, db = make_waiter(
        tmp_path,
        remote_machines(tmp_path, pc=False),
        spawn,
        environ={"PATH": f"{bin_dir}:{tools}", "HOME": str(tmp_path)},
        transport=LoginTransport(b""),
    )
    with_job_events(db)
    job_id = enqueue(queue, "a", repo="client/work")
    before = counters(db, job_id)

    assert waiter.step() is None
    assert spawn.calls == []
    assert state(db, job_id) == "queued"
    assert counters(db, job_id) == before
    with sqlite3.connect(db) as connection:
        assert free_requeues(connection, job_id) == 0
    assert hold_details(db) == [
        (
            "claude-default",
            "box",
            "preflight",
            account_doctor.NOT_LOGGED_IN,
            account_doctor.NOT_LOGGED_IN,
            expected_gh,
        )
    ]
    with contextlib.closing(sqlite3.connect(db)) as connection:
        (raw_owners,) = connection.execute(
            f"SELECT gh_owners FROM {account_doctor.HOLDS} WHERE account = 'claude-default' AND device = 'box'"
        ).fetchone()
    assert {owner for owner, _ in account_doctor._decode_gh_owners(raw_owners)} == expected_owners
