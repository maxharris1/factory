from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import shlex
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple, get_args

import pytest

from lib import account_doctor, github_app_token, usage_readings, usage_refresh
from lib.account_doctor import Probe, SignIn
from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool
from lib.dispatch.types import GrokDelivery
from lib.dispatcher import Dispatcher
from lib.machines_yml import MachinesConfig
from lib.queue import JobRequest, SQLiteJobQueue
from lib.remote import SSH_UNREACHABLE, Exchanged
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions
from tests.test_remote_start import config_of, enqueue, poll_at, poll_errors, stamp, state

NOW = 1_800_000_000.0
ORG = "4b0c6c5e-0000-4000-8000-00000000a001"
EMAIL = "bot-one@example.com"


def fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def claude_reply(
    *,
    logged_in: object = True,
    method: str = "claude.ai",
    subscription: str | None = "max",
    org: str | None = ORG,
    email: str | None = EMAIL,
    **extra: object,
) -> bytes:
    data: dict[str, object] = {
        "loggedIn": logged_in,
        "authMethod": method,
        "apiProvider": "firstParty",
        "configDirectory": "/home/claude-bot/.factory-accounts/acct",
    }
    if subscription is not None:
        data["subscriptionType"] = subscription
    if org is not None:
        data["orgId"] = org
    if email is not None:
        data["email"] = email
    data.update(extra)
    return json.dumps(data, indent=2).encode()


SIGNED_OUT_CLAUDE = json.dumps(
    {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty", "loginExpiresAt": None}
).encode()

CURSOR_USER_ID = 271828
CURSOR_SIGNED_IN = json.dumps({
    "status": "authenticated", "isAuthenticated": True,
    "userInfo": {"email": EMAIL, "userId": CURSOR_USER_ID, "name": "Bot One"},
}).encode()
CURSOR_NO_USER_DETAILS = json.dumps({
    "status": "authenticated", "isAuthenticated": True, "message": "Logged in (unable to fetch user details)",
}).encode()
CURSOR_PARTIAL = json.dumps({
    "status": "partially-authenticated", "isAuthenticated": False, "userInfo": {"email": EMAIL},
}).encode()
CURSOR_SIGNED_OUT = json.dumps({"status": "unauthenticated", "isAuthenticated": False}).encode()
CURSOR_ERROR = json.dumps({"status": "error", "message": "could not reach api2.cursor.sh"}).encode()


def cursor_signed_in_as(user_id: object) -> bytes:
    reply = json.loads(CURSOR_SIGNED_IN)
    reply["userInfo"]["userId"] = user_id
    return json.dumps(reply).encode()


def claude_probe(account: str = "acct", device: str = "box", code: int = 0, reply: bytes | None = None) -> Probe:
    return account_doctor.parse_claude(account, device, code, claude_reply() if reply is None else reply)


def codex_probe(reply: bytes, code: int = 0, account: str = "acct", device: str = "box") -> Probe:
    return account_doctor.parse_codex(account, device, code, reply)


def judged(*probes: Probe) -> dict[tuple[str, str], SignIn]:
    return {(row.account, row.device): row for row in account_doctor.judge(probes, NOW)}


def test_claude_folder_sign_in_reads_ok_with_its_fields() -> None:
    row = judged(claude_probe())[("acct", "box")]
    assert (row.status, row.auth_method, row.subscription_type) == ("ok", "claude.ai", "max")
    assert row.fingerprint == fingerprint(ORG, EMAIL)
    assert row.checked_at == NOW


@pytest.mark.parametrize("code, reply", [
    (1, SIGNED_OUT_CLAUDE),
    (0, SIGNED_OUT_CLAUDE),
    (1, claude_reply()),
    (0, b"not json at all"),
    (0, b"[1, 2]"),
    (0, b""),
    (0, claude_reply(org=None)),
    (0, claude_reply(email=None)),
    (0, claude_reply(org="")),
    (0, claude_reply(logged_in="yes")),
], ids=["logged-out", "logged-out-exit-0", "nonzero-exit", "not-json", "not-an-object",
        "empty", "no-org", "no-email", "empty-org", "loggedIn-not-bool"])
def test_claude_reply_that_is_not_a_folder_sign_in_reads_signed_out(code: int, reply: bytes) -> None:
    row = judged(claude_probe(code=code, reply=reply))[("acct", "box")]
    assert row.status == "signed-out"
    assert row.fingerprint is None
    assert row.detail


@pytest.mark.parametrize("method", ["oauth_token", "api_key", "auth_token", "apiKeyHelper"])
def test_claude_token_auth_method_reads_signed_out_never_ok(method: str) -> None:
    row = judged(claude_probe(reply=claude_reply(method=method)))[("acct", "box")]
    assert row.status == "signed-out"
    assert row.detail == "auth from a token variable, not the account folder"
    assert row.fingerprint is None


def test_claude_unknown_auth_method_reads_signed_out_and_is_not_stored_verbatim() -> None:
    row = judged(claude_probe(reply=claude_reply(method="some-new-method")))[("acct", "box")]
    assert row.status == "signed-out"
    assert row.auth_method == "unknown"


def test_codex_chatgpt_sign_in_reads_ok() -> None:
    row = judged(codex_probe(b"Logged in using ChatGPT\n"))[("acct", "box")]
    assert (row.status, row.auth_method, row.subscription_type, row.fingerprint) == ("ok", "chatgpt", None, None)


@pytest.mark.parametrize("code, reply", [
    (1, b"Not logged in\n"),
    (0, b"Not logged in\n"),
    (1, b"Logged in using ChatGPT\n"),
    (0, b""),
    (0, b"something else entirely\n"),
], ids=["not-logged-in", "not-logged-in-exit-0", "nonzero-exit", "empty", "not-understood"])
def test_codex_reply_that_is_not_a_chatgpt_sign_in_reads_signed_out(code: int, reply: bytes) -> None:
    row = judged(codex_probe(reply, code=code))[("acct", "box")]
    assert row.status == "signed-out"
    assert row.detail


def test_codex_api_key_login_reads_signed_out_never_ok() -> None:
    row = judged(codex_probe(b"Logged in using an API key - sk-proj-***ABCD\n"))[("acct", "box")]
    assert (row.status, row.auth_method) == ("signed-out", "api_key")
    assert row.detail == "api key, not a ChatGPT sign-in"


def test_not_reached_probe_reads_unreachable() -> None:
    probe = Probe(account="acct", device="mac", harness="claude", reached=False, logged_in=False,
                  auth_method=None, subscription_type=None, fingerprint=None,
                  detail="no ssh_alias for claude on mac")
    row = judged(probe)[("acct", "mac")]
    assert (row.status, row.detail) == ("unreachable", "no ssh_alias for claude on mac")


def test_two_account_ids_with_one_fingerprint_both_read_mismatch() -> None:
    rows = judged(claude_probe(account="one"), claude_probe(account="two"))
    assert rows[("one", "box")].status == rows[("two", "box")].status == "mismatch"
    assert "two" in rows[("one", "box")].detail
    assert "one" in rows[("two", "box")].detail
    assert rows[("one", "box")].fingerprint == fingerprint(ORG, EMAIL)


def test_one_account_with_two_fingerprints_reads_mismatch_on_both_devices() -> None:
    other = claude_reply(email="bot-two@example.com")
    rows = judged(claude_probe(device="box"), claude_probe(device="mac", reply=other))
    assert rows[("acct", "box")].status == rows[("acct", "mac")].status == "mismatch"
    assert "mac" in rows[("acct", "box")].detail
    assert "box" in rows[("acct", "mac")].detail


def test_same_account_same_fingerprint_on_two_devices_reads_ok() -> None:
    rows = judged(claude_probe(device="box"), claude_probe(device="mac"))
    assert {row.status for row in rows.values()} == {"ok"}


def test_signed_out_row_never_joins_a_mismatch() -> None:
    token = claude_reply(method="oauth_token")
    rows = judged(claude_probe(account="one"), claude_probe(account="two", reply=token))
    assert rows[("one", "box")].status == "ok"
    assert rows[("two", "box")].status == "signed-out"


def test_unreachable_row_never_joins_a_mismatch() -> None:
    away = Probe(account="acct", device="mac", harness="claude", reached=False, logged_in=False,
                 auth_method=None, subscription_type=None, fingerprint=fingerprint("x", "y"), detail="unreachable")
    rows = judged(claude_probe(device="box"), away)
    assert (rows[("acct", "box")].status, rows[("acct", "mac")].status) == ("ok", "unreachable")


def test_codex_never_mismatches() -> None:
    rows = judged(codex_probe(b"Logged in using ChatGPT\n", account="one"),
                  codex_probe(b"Logged in using ChatGPT\n", account="two"))
    assert {row.status for row in rows.values()} == {"ok"}


def test_codex_and_claude_rows_of_one_account_do_not_cross_mismatch() -> None:
    rows = account_doctor.judge(
        [claude_probe(device="box"), codex_probe(b"Logged in using ChatGPT\n", device="mac")], NOW
    )
    assert {row.status for row in rows} == {"ok"}


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


def attention_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    if connection.execute("SELECT name FROM sqlite_master WHERE name = 'needs_attention'").fetchone() is None:
        return []
    return [tuple(row) for row in connection.execute(
        "SELECT repo, ticket_id, reason, detail, raised_at FROM needs_attention "
        "ORDER BY repo, ticket_id, reason"
    )]


def stored(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return connection.execute(
        "SELECT account, device, status, auth_method, subscription_type, fingerprint, checked_at, detail "
        "FROM account_signins ORDER BY account, device"
    ).fetchall()


def test_ensure_table_has_the_listed_columns_and_is_idempotent(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    account_doctor.ensure_table(connection)
    account_doctor.ensure_table(connection)
    columns = [row[1] for row in connection.execute("PRAGMA table_info(account_signins)")]
    assert columns == ["account", "device", "status", "auth_method", "subscription_type",
                       "fingerprint", "checked_at", "detail"]
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO account_signins (account, device, status, checked_at) VALUES ('a', 'b', 'fine', 0)"
        )


def test_write_replaces_every_row(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    first = account_doctor.judge([claude_probe(account="gone"), claude_probe(account="kept", device="mac",
                                  reply=claude_reply(email="kept@example.com"))], NOW)
    config = leaky_config(tmp_path, [claude_probe(account="gone"), claude_probe(account="kept")])
    account_doctor.write(connection, first, config, None, NOW)
    assert [row[:3] for row in stored(connection)] == [("gone", "box", "ok"), ("kept", "mac", "ok")]

    second = account_doctor.judge([claude_probe(account="kept", device="mac", code=1, reply=SIGNED_OUT_CLAUDE)],
                                  NOW + 60)
    account_doctor.write(connection, second, config, None, NOW + 60)
    assert [row[:3] + (row[6],) for row in stored(connection)] == [("kept", "mac", "signed-out", NOW + 60)]
    assert not connection.in_transaction


def test_write_rolls_back_whole_on_a_bad_row(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = leaky_config(tmp_path, [claude_probe()])
    out = account_doctor.judge([claude_probe(code=1, reply=SIGNED_OUT_CLAUDE)], NOW)
    account_doctor.write(connection, out, config, "owner/factory", NOW)
    raised = attention_rows(connection)
    assert [row[:3] for row in raised] == [("owner/factory", "acct@box", "account-signin")]
    good = account_doctor.judge([claude_probe()], NOW + 60)
    bad = replace(good[0], status="fine")
    with pytest.raises(sqlite3.IntegrityError):
        account_doctor.write(connection, [good[0], bad], config, "owner/factory", NOW + 60)
    assert [row[:3] for row in stored(connection)] == [("acct", "box", "signed-out")]
    assert attention_rows(connection) == raised
    assert holds(connection) == [("acct", "box", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    assert not connection.in_transaction


CANARY_EMAIL = "leak.canary@example.com"
CANARY_ORG = "org-canary-7f3a"
CANARY_TOKEN = "sk-ant-oat01-CANARYCANARYCANARY"
CANARY_EXTRA = "extra-canary-91c2"
CANARIES = (CANARY_EMAIL, CANARY_ORG, CANARY_TOKEN, CANARY_EXTRA)


def leaky_probes() -> list[Probe]:
    planted = {"email": CANARY_EMAIL, "org": CANARY_ORG, "oauthAccessToken": CANARY_TOKEN, "unknownKey": CANARY_EXTRA}
    every = f"{CANARY_EMAIL} {CANARY_ORG} {CANARY_TOKEN} {CANARY_EXTRA}"
    return [
        account_doctor.parse_claude("seen", "box", 0, claude_reply(**planted)),
        account_doctor.parse_claude("token", "box", 0, claude_reply(method=CANARY_TOKEN, **planted)),
        account_doctor.parse_claude("sub", "box", 0, claude_reply(subscription=CANARY_TOKEN, **planted)),
        account_doctor.parse_claude("default", "box", 0, claude_reply(method="oauth_token", **planted)),
        account_doctor.parse_claude("out", "box", 1, claude_reply(logged_in=False, method="none", **planted)),
        account_doctor.parse_claude("broken", "box", 0, ('{"email": "%s", "orgId": "%s", "token": "%s", "x": "%s"'
                                                        % (CANARY_EMAIL, CANARY_ORG, CANARY_TOKEN, CANARY_EXTRA)).encode()),
        account_doctor.parse_claude("binary", "box", 0, b"\xff\xfe" + every.encode()),
        account_doctor.parse_codex("chat", "box", 0, f"Logged in using ChatGPT {every}\n".encode()),
        account_doctor.parse_codex("key", "box", 0, f"Logged in using an API key - {CANARY_TOKEN}\n{every}\n".encode()),
        account_doctor.parse_codex("none", "box", 1, f"Not logged in {every}\n".encode()),
        account_doctor.parse_codex("junk", "box", 0, every.encode()),
    ]


LEAKY_MACHINES = """\
accounts:
{accounts}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {{claude: claude-bot, codex: codex-bot}}
    home: /home/{{bot}}
"""


def leaky_config(tmp_path: Path, probes: list[Probe]) -> MachinesConfig:
    path = tmp_path / "leaky-machines.yml"
    path.write_text(LEAKY_MACHINES.format(accounts="\n".join(
        f"  - {{id: {probe.account}, harness: {probe.harness}, signed_in_on: [box]}}" for probe in probes
    )), encoding="utf-8")
    return config_of(path)


def assert_no_canary_reaches_a_surface(
    tmp_path: Path, probes: list[Probe], config: MachinesConfig
) -> dict[tuple[str, str], tuple[object, ...]]:
    rows = account_doctor.judge(probes, NOW)
    flagged = account_doctor.flags(rows, {}, config, "owner/factory")
    database = tmp_path / "orch.db"
    connection = connect(database)
    account_doctor.write(connection, rows, config, "owner/factory", NOW)
    stored_rows = stored(connection)
    raised = attention_rows(connection)
    assert len(raised) == len([row for row in rows if row.status != "ok"])
    assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    connection.close()

    surfaces = {
        "probes": repr(probes).encode(),
        "rows": repr(rows).encode(),
        "details": "\n".join(row.detail for row in rows).encode(),
        "stored": repr(stored_rows).encode(),
        "flags": repr(flagged).encode(),
        "needs_attention": repr(raised).encode(),
        "orch.db": database.read_bytes(),
        "orch.db-wal": (tmp_path / "orch.db-wal").read_bytes() if (tmp_path / "orch.db-wal").exists() else b"",
    }
    for name, data in surfaces.items():
        for canary in CANARIES:
            assert canary.encode() not in data, f"{canary} reached {name}"
    return {(str(row[0]), str(row[1])): tuple(row) for row in stored_rows}


def test_canaries_reach_neither_rows_details_nor_database(tmp_path: Path) -> None:
    probes = leaky_probes()
    stored_rows = assert_no_canary_reaches_a_surface(tmp_path, probes, leaky_config(tmp_path, probes))
    assert stored_rows[("seen", "box")][5] == fingerprint(CANARY_ORG, CANARY_EMAIL)
    assert sum(row[2] != "ok" for row in stored_rows.values()) > 0


def cursor_canary(reply: bytes) -> bytes:
    data = json.loads(reply)
    planted = {"email": CANARY_EMAIL, "accessToken": CANARY_TOKEN, "unknownKey": CANARY_EXTRA, "org": CANARY_ORG}
    data["userInfo"] = {**data.get("userInfo", {}), **planted}
    if "message" in data:
        data["message"] = f"{data['message']} {CANARY_EMAIL} {CANARY_TOKEN}"
    return json.dumps(data).encode()


@pytest.mark.parametrize("code, reply, status", [
    (0, cursor_canary(CURSOR_SIGNED_IN), "ok"),
    (0, cursor_canary(CURSOR_NO_USER_DETAILS), "ok"),
    (0, cursor_canary(CURSOR_PARTIAL), "signed-out"),
    (0, cursor_canary(CURSOR_SIGNED_OUT), "signed-out"),
    (1, cursor_canary(CURSOR_ERROR), "signed-out"),
    (0, cursor_canary(CURSOR_SIGNED_IN)[:-2], "signed-out"),
    (0, b"\xff\xfe" + " ".join(CANARIES).encode(), "signed-out"),
], ids=["signed-in", "no-user-details", "partial", "signed-out", "error", "broken-json", "binary"])
def test_cursor_row_never_holds_the_email(tmp_path: Path, code: int, reply: bytes, status: str) -> None:
    probe = account_doctor.parse_cursor("cursor-default", "pc", code, reply)
    stored_rows = assert_no_canary_reaches_a_surface(tmp_path, [probe], cursor_config(tmp_path))
    assert stored_rows[("cursor-default", "pc")][2] == status


ORG_B = "4b0c6c5e-0000-4000-8000-00000000b002"
EMAIL_B = "bot-two@example.com"
TOKENS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CURSOR_API_KEY",
    "CURSOR_AUTH_TOKEN",
)

WORLD_MACHINES = """\
orch_host: box
accounts:
{accounts}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {{claude: claude-bot}}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {{claude: claude-bot, codex: codex-bot, cursor: cursor-bot}}
    workdir_root: /home/{{bot}}/work
    ssh_alias: pc-{{bot}}
    factory_root: /srv/factory
    home: {home}
  - name: lap
    tailscale_name: lap.example.ts.net
    slot_max: 1
    harnesses: {{claude: claude-bot, codex: codex-bot, cursor: cursor-bot}}
    workdir_root: /home/{{bot}}/work
    ssh_alias: lap-{{bot}}
    factory_root: /srv/factory
    home: {home}
"""
WORLD_ACCOUNTS = {
    "claude-b": "  - {id: claude-b, harness: claude, signed_in_on: [pc]}",
    "claude-c": "  - {id: claude-c, harness: claude, signed_in_on: [pc]}",
    "codex-b": "  - {id: codex-b, harness: codex, signed_in_on: [pc]}",
}

FAKE_HARNESS = """\
#!/bin/sh
printf '%s %s\\n' {name} "$(env | cut -d= -f1 | tr '\\n' ' ')" >> {log}
folder=${{{home_variable}:-default}}
reply=${{folder##*/}}
if [ -n "{token_test}" ]; then reply=token; fi
cat "{replies}/$reply" {stream}
exit "$(cat "{replies}/$reply.code")"
"""
PROGRAMS = {"claude": "claude", "codex": "codex", "cursor": "cursor-agent"}
STREAMS = {"claude": "", "codex": ">&2", "cursor": ""}
TOKEN_TESTS = {
    "claude": "$CLAUDE_CODE_OAUTH_TOKEN$ANTHROPIC_API_KEY$ANTHROPIC_AUTH_TOKEN",
    "codex": "$OPENAI_API_KEY$CODEX_API_KEY",
    "cursor": "$CURSOR_API_KEY$CURSOR_AUTH_TOKEN",
}
HOME_VARIABLES = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "cursor": "CURSOR_CONFIG_DIR"}
REPLIES = {
    "claude": {
        "default": (claude_reply(), 0),
        "claude-b": (claude_reply(org=ORG_B, email=EMAIL_B, subscription="pro"), 0),
        "claude-c": (SIGNED_OUT_CLAUDE, 1),
        "token": (claude_reply(method="oauth_token"), 0),
    },
    "codex": {
        "default": (b"Logged in using ChatGPT\n", 0),
        "codex-b": (b"Not logged in\n", 1),
        "token": (b"Logged in using an API key - sk-proj-***\n", 0),
    },
    "cursor": {
        "default": (CURSOR_SIGNED_IN, 0),
        "token": (cursor_signed_in_as("user_from_a_token"), 0),
    },
}
PROFILE = """\
export PATH={bin}:$PATH
export CLAUDE_CONFIG_DIR={home}/.factory-accounts/claude-c CODEX_HOME={home}/.factory-accounts/codex-b
export CURSOR_CONFIG_DIR={home}/.cursor-elsewhere
{tokens}
echo profile says hello
printf 'no newline at the end'
"""


FAKE_GH = """\
#!/bin/sh
printf '%s|%s|%s\\n' "${{ORCH_JOB_BOT:-}}" "${{GH_REPO:-}}" "$(env | cut -d= -f1 | tr '\\n' ' ')" >> {log}
bot=${{ORCH_JOB_BOT:-default}}
if [ -f "{replies}/$bot.out" ]; then cat "{replies}/$bot.out"; else printf 'success\\n'; fi
if [ -f "{replies}/$bot.err" ]; then cat "{replies}/$bot.err" >&2; fi
if [ -f "{replies}/$bot.code" ]; then exit "$(cat "{replies}/$bot.code")"; fi
exit 0
"""


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from tests.test_remote_start import Ssh

        self.tmp = tmp_path
        self.ssh = Ssh(tmp_path)
        for bot in ("claude-bot", "codex-bot", "cursor-bot"):
            for device in ("pc", "lap"):
                (self.ssh.hosts / f"{device}-{bot}").write_text(bot, encoding="utf-8")
            self.ssh.offline(f"lap-{bot}").touch()
        self.device_home = tmp_path / "device-home"
        self.device_home.mkdir()
        self.bin = tmp_path / "device-bin"
        self.bin.mkdir()
        self.env_log = tmp_path / "harness-env.log"
        self.gh_log = tmp_path / "gh-env.log"
        self.gh_replies = tmp_path / "replies" / "gh"
        self.gh_replies.mkdir(parents=True)
        fake_gh = self.bin / "gh"
        fake_gh.write_text(FAKE_GH.format(log=self.gh_log, replies=self.gh_replies), encoding="utf-8")
        fake_gh.chmod(0o755)
        for harness, replies in REPLIES.items():
            folder = tmp_path / "replies" / harness
            folder.mkdir(parents=True)
            for name, (reply, code) in replies.items():
                (folder / name).write_bytes(reply)
                (folder / f"{name}.code").write_text(str(code), encoding="utf-8")
            fake = self.bin / PROGRAMS[harness]
            fake.write_text(FAKE_HARNESS.format(
                name=harness, log=self.env_log, token_test=TOKEN_TESTS[harness],
                replies=folder, home_variable=HOME_VARIABLES[harness], stream=STREAMS[harness],
            ), encoding="utf-8")
            fake.chmod(0o755)
        self.profile()
        self.machines = tmp_path / "machines.yml"
        self.declare(*WORLD_ACCOUNTS)
        self.db = tmp_path / "orch.db"
        for name, value in self.ssh.env().items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("FAKE_SSH_HOME", str(self.device_home))
        monkeypatch.setenv("ORCH_SSH_MUX", "off")

    def set_gh(self, bot: str, stdout: str = "success\n", code: int = 0, stderr: str = "") -> None:
        (self.gh_replies / f"{bot}.out").write_text(stdout, encoding="utf-8")
        (self.gh_replies / f"{bot}.code").write_text(str(code), encoding="utf-8")
        err = self.gh_replies / f"{bot}.err"
        if stderr:
            err.write_text(stderr, encoding="utf-8")
        elif err.exists():
            err.unlink()

    def gh_calls(self) -> list[tuple[str, str, set[str]]]:
        if not self.gh_log.exists():
            return []
        result = []
        for line in self.gh_log.read_text(encoding="utf-8").splitlines():
            bot, repo, names = line.split("|", 2)
            result.append((bot, repo, set(names.split())))
        return result

    def profile(self, extra: str = "") -> None:
        tokens = "\n".join(f"export {name}=sk-planted-{name.lower()}" for name in TOKENS)
        (self.device_home / ".bash_profile").write_text(
            PROFILE.format(bin=self.bin, home=self.device_home, tokens=tokens) + extra, encoding="utf-8"
        )

    def declare(self, *accounts: str) -> None:
        self.machines.write_text(WORLD_MACHINES.format(
            accounts="\n".join(WORLD_ACCOUNTS[name] for name in accounts),
            home=self.device_home,
        ), encoding="utf-8")

    def doctor(self, *extra: str) -> int:
        from lib import cli

        return cli.main(["accounts", "doctor", "--db", str(self.db), "--machines", str(self.machines), *extra])

    def rows(self) -> dict[tuple[str, str], SignIn]:
        with sqlite3.connect(self.db) as connection:
            found = connection.execute(f"SELECT * FROM {account_doctor.TABLE}").fetchall()
        return {(row[0], row[1]): SignIn(*row) for row in found}

    def statuses(self) -> dict[tuple[str, str], str]:
        return {key: row.status for key, row in self.rows().items()}

    def harness_envs(self) -> list[tuple[str, set[str]]]:
        lines = self.env_log.read_text(encoding="utf-8").splitlines()
        return [(line.split(" ", 1)[0], set(line.split()[1:])) for line in lines]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


EXPECTED = {
    ("claude-default", "box"): "unreachable",
    ("claude-default", "pc"): "ok",
    ("claude-b", "pc"): "ok",
    ("claude-c", "pc"): "signed-out",
    ("codex-default", "pc"): "ok",
    ("codex-b", "pc"): "signed-out",
    ("claude-default", "lap"): "unreachable",
    ("codex-default", "lap"): "unreachable",
    ("cursor-default", "pc"): "ok",
    ("cursor-default", "lap"): "unreachable",
}
PROBE_ATTEMPTS = 1 + account_doctor.PROBE_RETRIES
PROBED = ["claude"] * (3 * PROBE_ATTEMPTS) + ["codex"] * (2 * PROBE_ATTEMPTS) + ["cursor"]


def test_doctor_reads_ok_and_signed_out_end_to_end_for_both_harnesses(world: World) -> None:
    assert world.doctor() == 0
    assert world.statuses() == EXPECTED
    rows = world.rows()
    claude = rows[("claude-default", "pc")]
    assert (claude.auth_method, claude.subscription_type, claude.fingerprint) == ("claude.ai", "max", fingerprint(ORG, EMAIL))
    second = rows[("claude-b", "pc")]
    assert (second.subscription_type, second.fingerprint) == ("pro", fingerprint(ORG_B, EMAIL_B))
    assert rows[("claude-c", "pc")].detail == account_doctor.NOT_LOGGED_IN
    assert rows[("codex-default", "pc")].auth_method == "chatgpt"
    assert rows[("codex-b", "pc")].detail == account_doctor.NOT_LOGGED_IN
    cursor = rows[("cursor-default", "pc")]
    assert (cursor.auth_method, cursor.fingerprint) == ("login", fingerprint("cursor", str(CURSOR_USER_ID)))


def test_token_variables_from_the_login_profile_never_reach_the_harness(world: World) -> None:
    assert world.doctor() == 0
    envs = world.harness_envs()
    assert sorted(name for name, _ in envs) == PROBED
    for _, names in envs:
        assert not names & set(TOKENS)
    assert world.statuses() == EXPECTED


def test_cursor_probe_unsets_token_variables(world: World) -> None:
    world.profile("export CURSOR_API_KEY=sk-planted-cursor CURSOR_AUTH_TOKEN=sk-planted-cursor-auth\n")
    assert world.doctor() == 0
    (names,) = [names for name, names in world.harness_envs() if name == "cursor"]
    assert not names & {"CURSOR_API_KEY", "CURSOR_AUTH_TOKEN", "CURSOR_CONFIG_DIR"}
    row = world.rows()[("cursor-default", "pc")]
    assert (row.status, row.fingerprint) == ("ok", fingerprint("cursor", str(CURSOR_USER_ID)))
    (call,) = [call for call in world.ssh.calls() if call["alias"] == "pc-cursor-bot"]
    assert "unset " in call["script"]
    unset = call["script"].split("unset ", 1)[1].split(";", 1)[0].split()
    assert {"CURSOR_API_KEY", "CURSOR_AUTH_TOKEN", "CURSOR_CONFIG_DIR"} <= set(unset)


@pytest.mark.parametrize("errexit", [
    "set -e\n",
    'claude() { set -e; command claude "$@"; }\ncodex() { set -e; command codex "$@"; }\n',
    'claude() { command claude "$@" || exit; }\ncodex() { command codex "$@" || exit; }\n',
    'claude() { exec claude "$@"; }\ncodex() { exec codex "$@"; }\n',
], ids=["profile", "function", "exit", "exec"])
def test_errexit_from_the_login_profile_neither_skips_nor_loses_a_pair(world: World, errexit: str) -> None:
    world.profile(errexit)
    assert world.doctor() == 0
    assert sorted(name for name, _ in world.harness_envs()) == PROBED
    assert world.statuses() == EXPECTED


def test_profile_function_that_exports_a_token_at_call_time_reads_signed_out(world: World) -> None:
    world.profile(
        'claude() { export CLAUDE_CODE_OAUTH_TOKEN=x; command claude "$@"; }\n'
        'codex() { export OPENAI_API_KEY=x; command codex "$@"; }\n'
    )
    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "claude-c"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == ("signed-out", account_doctor.TOKEN_AUTH)
    for account in ("codex-default", "codex-b"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == ("signed-out", account_doctor.CODEX_API_KEY)


def test_offline_device_and_device_without_ssh_alias_read_unreachable(world: World) -> None:
    assert world.doctor() == 0
    rows = world.rows()
    assert rows[("claude-default", "box")].detail == "no ssh_alias for claude on box"
    for account in ("claude-default", "codex-default", "cursor-default"):
        assert (rows[(account, "lap")].status, rows[(account, "lap")].detail) == ("unreachable", "device unreachable over ssh")
    calls = world.ssh.calls()
    assert sorted(call["alias"] for call in calls) == sorted([
        *["lap-claude-bot"] * PROBE_ATTEMPTS,
        *["lap-codex-bot"] * PROBE_ATTEMPTS,
        *["lap-cursor-bot"] * PROBE_ATTEMPTS,
        *["pc-claude-bot"] * PROBE_ATTEMPTS,
        *["pc-codex-bot"] * PROBE_ATTEMPTS,
        "pc-cursor-bot",
    ])
    assert all(call["script"].startswith("exec bash -lc ") for call in calls)


def test_removed_account_loses_its_row_on_the_next_pass(world: World) -> None:
    assert world.doctor() == 0
    world.declare("claude-c", "codex-b")
    assert world.doctor() == 0
    expected = {key: status for key, status in EXPECTED.items() if key[0] != "claude-b"}
    assert world.statuses() == expected


def test_doctor_json_prints_every_stored_row(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.doctor("--json") == 0
    printed = json.loads(capsys.readouterr().out)
    fields = list(SignIn.__dataclass_fields__)
    assert all(list(item) == fields for item in printed)
    assert {(item["account"], item["device"]): SignIn(**item) for item in printed} == world.rows()


def test_doctor_prints_one_line_per_row(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.doctor() == 0
    lines = capsys.readouterr().out.splitlines()
    assert "claude-default@pc ok claude.ai" in lines
    assert "claude-default@box unreachable - no ssh_alias for claude on box" in lines
    assert len(lines) == len(EXPECTED)


def test_canaries_from_every_device_reply_reach_no_sink_end_to_end(
    world: World, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    every = " ".join(CANARIES)
    planted = {"orgId": CANARY_ORG, "email": CANARY_EMAIL, "oauthAccessToken": CANARY_TOKEN, "unknownKey": CANARY_EXTRA}
    replies = tmp_path / "replies"
    (replies / "claude" / "default").write_bytes(
        claude_reply(org=CANARY_ORG, email=CANARY_EMAIL, oauthAccessToken=CANARY_TOKEN, unknownKey=CANARY_EXTRA))
    (replies / "claude" / "claude-b").write_bytes(claude_reply(**planted)[:-1])
    for name in ("claude-c", "token"):
        reply = json.loads(REPLIES["claude"][name][0])
        (replies / "claude" / name).write_bytes(json.dumps({**reply, **planted}).encode())
    for name, (reply, _) in REPLIES["codex"].items():
        (replies / "codex" / name).write_bytes(reply + every.encode() + b"\n")
    for name, (reply, _) in REPLIES["cursor"].items():
        (replies / "cursor" / name).write_bytes(cursor_canary(reply))
    world.profile(
        f"echo '{every}'\necho '{every}' >&2\n"
        f"claude() {{ echo '{every}' >&2; command claude \"$@\"; }}\n"
        f"codex() {{ command codex \"$@\"; code=$?; echo '{every}' >&2; return $code; }}\n"
    )
    SQLiteJobQueue(world.db, clock=lambda: NOW).enqueue(JobRequest(
        repo="maxharris1/factory", ticket_id="1123", action="review", recipient="codex",
        source_comment_id="c1", timeout_seconds=600, detail='{"note": "seeded"}',
    ), dedupe_key="k1")
    wal_holder = sqlite3.connect(world.db)
    wal_holder.execute("SELECT count(*) FROM jobs").fetchone()
    from lib import cli

    caplog.set_level(logging.DEBUG)
    assert world.doctor() == 0
    assert world.doctor("--json") == 0
    wal = tmp_path / "orch.db-wal"
    wal_before = wal.read_bytes()
    out = tmp_path / "site"
    assert cli.main(["dashboard", "snapshot", "--db", str(world.db), "--log", str(tmp_path / "poller.log"),
                     "--out", str(out), "--machines", str(world.machines)]) == 0
    printed = capsys.readouterr()

    rows = world.rows()
    expected = fingerprint(CANARY_ORG, CANARY_EMAIL)
    assert (rows[("claude-default", "pc")].status, rows[("claude-default", "pc")].fingerprint) == ("ok", expected)
    assert rows[("claude-b", "pc")].status == "signed-out"
    assert (rows[("cursor-default", "pc")].status, rows[("cursor-default", "pc")].fingerprint) == (
        "ok", fingerprint("cursor", str(CURSOR_USER_ID)))

    assert wal_holder.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    details = [row[0] for row in wal_holder.execute("SELECT detail FROM jobs")]
    wal_holder.close()
    assert details, "a seeded job has a detail to check"
    sinks = {
        "orch.db": world.db.read_bytes(),
        "orch.db-wal before checkpoint": wal_before,
        "orch.db-wal after checkpoint": wal.read_bytes() if wal.exists() else b"",
        "stdout": printed.out.encode(),
        "stderr": printed.err.encode(),
        "status.json": (out / "status.json").read_bytes(),
        **{f"log record {i}": f"{r.getMessage()} {r.args!r}".encode() for i, r in enumerate(caplog.records)},
        **{f"jobs.detail {i}": (detail or "").encode() for i, detail in enumerate(details)},
    }
    for name, data in sinks.items():
        for canary in CANARIES:
            assert canary.encode() not in data, f"{canary} reached {name}"
    assert expected.encode() in sinks["orch.db"]


def framed(*frames: tuple[int, int, bytes], before: bytes = b"", gh: tuple[int, str] | None = (0, "success")) -> bytes:
    body = b"".join(reply + b"\nORCH-ACCOUNT %d %d\n" % (index, code) for index, code, reply in frames)
    tail = b"" if gh is None else b"ORCH-GH %d %s\n" % (gh[0], gh[1].encode())
    return before + b"\nORCH-ACCOUNTS-BEGIN\n" + body + tail


def test_replies_drop_profile_output_and_split_frames() -> None:
    stdout = framed((0, 0, b'{"a": 1}'), (1, 3, b"Not logged in"), before=b"ORCH-ACCOUNT 0 9\nnoise")
    assert account_doctor._replies(stdout, 2) == {0: (0, b'{"a": 1}', b""), 1: (3, b"Not logged in", b"")}


def test_replies_ignore_a_forged_marker_inside_a_reply() -> None:
    stdout = framed((0, 0, b"first\nORCH-ACCOUNT 1 0\nstill first"), (1, 1, b"second"))
    assert account_doctor._replies(stdout, 2) == {0: (0, b"first\nORCH-ACCOUNT 1 0\nstill first", b""), 1: (1, b"second", b"")}


def test_replies_split_stderr_only_for_a_split_status() -> None:
    stdout = framed((0, 0, b"gemini-3.1-pro\nORCH-ACCOUNT-STDERR\nWarning"))
    assert account_doctor._replies(stdout, 1, split=True) == {0: (0, b"gemini-3.1-pro", b"Warning")}
    assert account_doctor._replies(stdout, 1) == {0: (0, b"gemini-3.1-pro\nORCH-ACCOUNT-STDERR\nWarning", b"")}


def test_replies_without_a_frame_leave_it_out() -> None:
    assert account_doctor._replies(framed((0, 0, b"only")), 2) == {0: (0, b"only", b"")}
    assert account_doctor._replies(b"no begin line\nORCH-ACCOUNT 0 0\n", 1) == {}


DOCTOR_MACHINES = """\
accounts:
  - {id: claude-b, harness: claude, signed_in_on: [pc, mac]}
devices:
  - name: box
    local: true
    enabled: false
    slot_max: 1
    harnesses: {}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""
PLACEHOLDER_MAC = """\
  - name: mac
    tailscale_name: mac.example.ts.net
    slot_max: 1
    harnesses: {claude: claude-bot}
    workdir_root: /Users/{bot}/work
    ssh_alias: REPLACE_WITH_SSH_ALIAS
    factory_root: /srv/factory
    home: REPLACE_WITH_HOME
"""
POLLER_MACHINES = DOCTOR_MACHINES.replace("[pc, mac]", "[pc]")
CLAUDE_B_HOME = "/home/claude-bot/.factory-accounts/claude-b"
KEY = ("owner/factory", "claude-b@pc", "account-signin")


class DoctorTransport:
    def __init__(self) -> None:
        self.replies: dict[str, bytes | Exchanged] = {
            "pc-claude-bot": framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B))),
            "pc-codex-bot": framed((0, 0, b"Logged in using ChatGPT\n")),
        }
        self.usage_replies: dict[str, bytes | Exchanged] = {}
        self.exchanges: list[str] = []
        self.reads: list[str] = []
        self.error: Exception | None = None

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        if "ORCH-ACCOUNTS-BEGIN" not in argv[-1]:
            self.reads.append(argv[-2])
            reply = self.usage_replies.get(argv[-2], b"")
            return reply if isinstance(reply, Exchanged) else Exchanged(0, reply, "")
        self.exchanges.append(argv[-2])
        if self.error is not None:
            raise self.error
        reply = self.replies[argv[-2]]
        return reply if isinstance(reply, Exchanged) else Exchanged(0, reply, "")


class Poller(NamedTuple):
    now: list[float]
    queue: SQLiteJobQueue
    pool: DevicePool
    transport: DoctorTransport
    dispatcher: Dispatcher
    machines: Path

    def poll(self, at: float) -> None:
        poll_at(self.now, self.dispatcher, at)

    def flags(self) -> list[tuple[object, ...]]:
        with contextlib.closing(self.queue.connect()) as connection:
            return attention_rows(connection)


def poller(tmp_path: Path, *, sign_ins: bool = True, grok_delivery: GrokDelivery | None = None) -> Poller:
    from lib import cli

    now = [0.0]
    path = tmp_path / "d.db"
    queue = SQLiteJobQueue(path, clock=lambda: now[0])
    machines = tmp_path / "machines.yml"
    machines.write_text(POLLER_MACHINES, encoding="utf-8")
    config = config_of(machines)
    pool = DevicePool(queue, config)
    transport = DoctorTransport()
    check = functools.partial(usage_refresh.poll_pass, queue, transport, "Owner/Factory") if sign_ins else None
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=grok_delivery or FakeGrokDelivery(),
        devices=DeviceMonitor(pool, config, transport, alive=lambda *_: False,
                              machines_path=machines, sign_ins=check),
    )
    return Poller(now, queue, pool, transport, dispatcher, machines)


def sign_out_claude_b(transport: DoctorTransport) -> None:
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE))


def codex_usage_reply(now: float, percent: float = 25) -> bytes:
    return json.dumps({
        "rateLimits": {
            "primary": {"windowDurationMins": 300, "usedPercent": percent, "resetsAt": int(now) + 7200},
            "secondary": {"windowDurationMins": 10080, "usedPercent": percent, "resetsAt": int(now) + 86400},
        }
    }).encode() + b"\n"


def test_poller_runs_the_doctor_on_the_first_poll_then_every_30_minutes(tmp_path: Path) -> None:
    world = poller(tmp_path)
    world.poll(0.0)
    assert sorted(world.transport.exchanges) == ["pc-claude-bot", "pc-codex-bot"]
    world.poll(600.0)
    assert len(world.transport.exchanges) == 2
    world.poll(1800.0)
    assert len(world.transport.exchanges) == 4


def test_poller_runs_the_doctor_once_after_machines_yml_changes(tmp_path: Path) -> None:
    world = poller(tmp_path)
    world.poll(0.0)
    world.machines.write_text(world.machines.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    stamp(world.machines, 10**18)
    world.poll(300.0)
    assert len(world.transport.exchanges) == 4
    world.poll(360.0)
    assert len(world.transport.exchanges) == 4


def test_doctor_error_is_recorded_and_the_poll_goes_on(tmp_path: Path) -> None:
    world = poller(tmp_path)
    world.transport.error = OSError("ssh blew up")
    job_id = enqueue(world.queue, "claude", "1", timeout=86_400)
    world.pool.claim("claude")
    world.poll(400.0)
    errors = poll_errors(world.queue)
    assert [repo for repo, _ in errors] == ["devices"]
    assert errors[0][1].startswith("account doctor:")
    assert state(world.queue, job_id) == "queued"
    probed = len(world.transport.exchanges)
    world.poll(500.0)
    assert len(world.transport.exchanges) == probed


def test_the_monitor_runs_the_doctor_alone_between_usage_passes(tmp_path: Path) -> None:
    world = poller(tmp_path)

    def polled(at: float) -> tuple[int, int]:
        world.poll(at)
        return len(world.transport.exchanges), len(world.transport.reads)

    assert polled(0.0) == (2, 3), "the first poll runs the whole pass"
    assert polled(60.0) == (2, 3), "a quiet poll runs nothing"
    preflight_hold(world.queue, 70.0)
    assert polled(80.0) == (4, 3), "a newer hold runs the doctor alone"
    preflight_hold(world.queue, 70.0)
    assert polled(80.0 + account_doctor.HELD_INTERVAL_SECONDS) == (6, 3), "so does 120 seconds under a hold"
    world.machines.write_text(world.machines.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    stamp(world.machines, 10**18)
    assert polled(300.0) == (8, 3), "and a machines config change"
    assert polled(float(usage_refresh.SLOT_SECONDS)) == (10, 6), "the next slot runs the whole pass"


def test_a_pass_error_is_recorded_and_the_poll_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_store(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("usage store blew up")

    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.transport.usage_replies["pc-codex-bot"] = codex_usage_reply(400.0)
    monkeypatch.setattr(usage_readings, "store", broken_store)
    job_id = enqueue(world.queue, "claude", "1", timeout=86_400)
    world.pool.claim("claude")

    world.poll(400.0)
    errors = poll_errors(world.queue)
    assert [repo for repo, _ in errors] == ["devices"]
    assert "RuntimeError" in errors[0][1]
    assert state(world.queue, job_id) == "queued"
    assert (len(world.transport.exchanges), len(world.transport.reads)) == (1 + PROBE_ATTEMPTS, 2)
    with contextlib.closing(world.queue.connect()) as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT ticket_id FROM jobs WHERE action = 'account-signin'")] == [("claude-b@pc",)]

    world.poll(460.0)
    assert (len(world.transport.exchanges), len(world.transport.reads)) == (1 + PROBE_ATTEMPTS, 2)
    world.poll(float(usage_refresh.SLOT_SECONDS))
    assert (len(world.transport.exchanges), len(world.transport.reads)) == (2 * (1 + PROBE_ATTEMPTS), 4)
    assert len(poll_errors(world.queue)) == 2


def test_a_parser_error_is_contained_without_a_poll_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_stdout: bytes, _now: float) -> usage_refresh.Parsed:
        raise RuntimeError("usage reply blew up")

    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.transport.usage_replies["pc-codex-bot"] = codex_usage_reply(400.0)
    monkeypatch.setitem(usage_refresh.READERS, "claude", replace(usage_refresh.READERS["claude"], parse=unreadable))

    world.poll(400.0)
    assert poll_errors(world.queue) == []
    with contextlib.closing(world.queue.connect()) as connection:
        statuses = {(row.account, row.device): row for row in usage_refresh.read_statuses(connection)}
        assert statuses[("claude-default", "pc")].outcome == "probe failed"
        assert statuses[("claude-default", "pc")].failure_reason == "RuntimeError"
        assert statuses[("codex-default", "pc")].outcome == "read"
        stored = usage_readings.stored(connection)
        assert stored is not None
        assert {row.account for row in stored} == {"codex-default"}
        assert [tuple(row) for row in connection.execute(
            "SELECT ticket_id FROM jobs WHERE action = 'account-signin'")] == [("claude-b@pc",)]


def test_a_signed_out_pair_raises_one_flag_naming_the_operator_step(tmp_path: Path) -> None:
    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.poll(0.0)
    (flag,) = world.flags()
    assert flag[:3] == KEY
    assert "claude auth login" in str(flag[3])
    assert f"CLAUDE_CONFIG_DIR={CLAUDE_B_HOME}" in str(flag[3])


def test_a_flag_keeps_its_raised_at_while_failing_and_clears_once_ok(tmp_path: Path) -> None:
    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.poll(0.0)
    world.poll(1800.0)
    assert len(world.transport.exchanges) == 2 * (1 + PROBE_ATTEMPTS)
    assert [(flag[:3], flag[4]) for flag in world.flags()] == [(KEY, 0.0)]
    world.transport.replies = DoctorTransport().replies
    world.poll(3600.0)
    assert world.flags() == []


def test_two_failing_pairs_raise_two_flags(tmp_path: Path) -> None:
    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.transport.replies["pc-codex-bot"] = framed((0, 1, b"Not logged in\n"))
    world.poll(0.0)
    assert [flag[1] for flag in world.flags()] == ["claude-b@pc", "codex-default@pc"]


def test_a_monitor_without_sign_ins_never_runs_the_doctor(tmp_path: Path) -> None:
    world = poller(tmp_path, sign_ins=False)
    world.poll(0.0)
    world.poll(1800.0)
    assert world.transport.exchanges == []
    with contextlib.closing(world.queue.connect()) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name = ?", (account_doctor.TABLE,)
        ).fetchone() is None


CURSOR_MACHINES = """\
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {cursor: cursor-bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
  - name: lap
    tailscale_name: lap.example.ts.net
    slot_max: 1
    harnesses: {cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: lap-{bot}
    factory_root: /srv/factory
"""
CURSOR_LOGIN = "env -u CURSOR_API_KEY -u CURSOR_AUTH_TOKEN -u CURSOR_CONFIG_DIR cursor-agent login"
CURSOR_STEP = f"sign in as cursor-bot on pc: {CURSOR_LOGIN}, then orch accounts doctor"


def cursor_config(tmp_path: Path) -> MachinesConfig:
    path = tmp_path / "cursor-machines.yml"
    path.write_text(CURSOR_MACHINES, encoding="utf-8")
    return config_of(path)


def cursor_transport(pc: bytes | Exchanged, lap: bytes | Exchanged | None = None) -> DoctorTransport:
    transport = DoctorTransport()
    transport.replies = {"pc-cursor-bot": pc, "lap-cursor-bot": framed((0, 0, CURSOR_SIGNED_IN)) if lap is None else lap}
    return transport


def run_cursor(
    connection: sqlite3.Connection, tmp_path: Path, transport: DoctorTransport, now: float = NOW
) -> dict[tuple[str, str], SignIn]:
    rows = account_doctor.run(connection, cursor_config(tmp_path), transport, now, "Owner/Factory")
    return {(row.account, row.device): row for row in rows}


def cursor_flags(connection: sqlite3.Connection) -> dict[str, str]:
    return {str(row[1]): str(row[3]) for row in attention_rows(connection)}


@pytest.mark.parametrize("reply, expected", [
    (CURSOR_SIGNED_IN, fingerprint("cursor", str(CURSOR_USER_ID))),
    (cursor_signed_in_as("user_01J9ZK"), fingerprint("cursor", "user_01J9ZK")),
    (CURSOR_NO_USER_DETAILS, None),
    (cursor_signed_in_as(True), None),
], ids=["numeric-id", "text-id", "no-user-details", "bool-id"])
def test_cursor_sign_in_reads_ok_with_a_user_id_fingerprint(
    tmp_path: Path, reply: bytes, expected: str | None
) -> None:
    connection = connect(tmp_path / "orch.db")
    rows = run_cursor(connection, tmp_path, cursor_transport(framed((0, 0, reply)), framed((0, 0, reply))))
    for device in ("pc", "lap"):
        row = rows[("cursor-default", device)]
        assert (row.status, row.auth_method, row.subscription_type, row.fingerprint, row.detail) == (
            "ok", "login", None, expected, "")
    assert list(cursor_flags(connection)) == ["cursor-default@box"]
    assert holds(connection) == []


@pytest.mark.parametrize("reply, detail, held", [
    (CURSOR_PARTIAL, "partly signed in", False),
    (CURSOR_SIGNED_OUT, account_doctor.NOT_LOGGED_IN, True),
], ids=["partial", "signed-out"])
def test_cursor_partial_or_signed_out_reads_signed_out(tmp_path: Path, reply: bytes, detail: str, held: bool) -> None:
    connection = connect(tmp_path / "orch.db")
    run_cursor(connection, tmp_path, cursor_transport(framed((0, 0, reply))))
    assert [row for row in stored(connection) if row[1] == "pc"] == [
        ("cursor-default", "pc", "signed-out", None, None, None, NOW, detail)]
    assert cursor_flags(connection)["cursor-default@pc"] == f"signed-out; run: {CURSOR_STEP}; {detail}"
    assert holds(connection) == ([("cursor-default", "pc", NOW, "doctor", detail)] if held else [])


@pytest.mark.parametrize("code, reply, detail", [
    (1, CURSOR_ERROR, account_doctor.EXIT_NONZERO),
    (0, CURSOR_ERROR, account_doctor.EXIT_NONZERO),
    (1, CURSOR_SIGNED_IN, account_doctor.EXIT_NONZERO),
    (0, b"cursor-agent: command not found", account_doctor.NOT_UNDERSTOOD),
    (0, b'{"status": "rate-limited"}', account_doctor.NOT_UNDERSTOOD),
    (0, b'["authenticated"]', account_doctor.NOT_UNDERSTOOD),
    (0, b'{"status": ["authenticated"]}', account_doctor.NOT_UNDERSTOOD),
], ids=["error", "error-exit-0", "signed-in-exit-1", "not-json", "unknown-status", "not-an-object",
        "status-not-text"])
def test_cursor_status_error_is_inconclusive(tmp_path: Path, code: int, reply: bytes, detail: str) -> None:
    connection = connect(tmp_path / "orch.db")
    run_cursor(connection, tmp_path, cursor_transport(framed((0, 1, CURSOR_SIGNED_OUT))))
    rows = run_cursor(connection, tmp_path, cursor_transport(framed((0, code, reply))), NOW + 120)
    row = rows[("cursor-default", "pc")]
    assert (row.status, row.auth_method, row.fingerprint, row.detail) == ("signed-out", None, None, detail)
    assert holds(connection) == [("cursor-default", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    assert cursor_flags(connection)["cursor-default@pc"].endswith("; not logged in")


@pytest.mark.parametrize("pc", [
    Exchanged(SSH_UNREACHABLE, b"", "ssh: connect to host pc port 22: Connection refused"),
    Exchanged(-9, b"", "", timed_out=True),
], ids=["ssh-unreachable", "timeout"])
def test_cursor_unreachable(tmp_path: Path, pc: Exchanged) -> None:
    connection = connect(tmp_path / "orch.db")
    rows = run_cursor(connection, tmp_path, cursor_transport(pc))
    assert (rows[("cursor-default", "pc")].status, rows[("cursor-default", "pc")].detail) == (
        "unreachable", account_doctor.SSH_DOWN)
    assert (rows[("cursor-default", "box")].status, rows[("cursor-default", "box")].detail) == (
        "unreachable", "no ssh_alias for cursor on box")
    assert rows[("cursor-default", "lap")].status == "ok"
    assert cursor_flags(connection)["cursor-default@pc"] == (
        "unreachable; run: fix ssh to pc for cursor, then orch accounts doctor; device unreachable over ssh")
    assert holds(connection) == []


def test_one_cursor_account_as_two_users_reads_mismatch(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    rows = run_cursor(connection, tmp_path, cursor_transport(
        framed((0, 0, CURSOR_SIGNED_IN)), framed((0, 0, cursor_signed_in_as("user_other")))))
    pc, lap = rows[("cursor-default", "pc")], rows[("cursor-default", "lap")]
    assert (pc.status, pc.detail) == ("mismatch", "another sign-in on device lap")
    assert (lap.status, lap.detail) == ("mismatch", "another sign-in on device pc")
    assert cursor_flags(connection)["cursor-default@pc"] == (
        f"mismatch; run: sign cursor-default in to its own account as cursor-bot on pc: {CURSOR_LOGIN}, "
        "then orch accounts doctor; another sign-in on device lap")


def test_doctor_tables_name_the_same_harnesses() -> None:
    harnesses = set(get_args(account_doctor.Harness))
    assert harnesses == {"claude", "codex", "cursor", "gemini"}
    for table in (account_doctor._STATUS, account_doctor._RULES, account_doctor._LOGIN, account_doctor.AUTH_METHODS):
        assert set(table) == harnesses


def flag_config(tmp_path: Path) -> MachinesConfig:
    path = tmp_path / "flag-machines.yml"
    path.write_text(DOCTOR_MACHINES + PLACEHOLDER_MAC, encoding="utf-8")
    return config_of(path)


def sign_in(account: str, status: str, detail: str, device: str = "pc") -> SignIn:
    return SignIn(account, device, status, None, None, None, NOW, detail)


@pytest.mark.parametrize("row, expected", [
    (sign_in("claude-b", "signed-out", account_doctor.NOT_LOGGED_IN),
     f"signed-out; run: sign in as claude-bot on pc: env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={CLAUDE_B_HOME} "
     "claude auth login, then orch accounts doctor; not logged in"),
    (sign_in("codex-default", "signed-out", account_doctor.NOT_LOGGED_IN),
     "signed-out; run: sign in as codex-bot on pc: env -u CODEX_HOME codex login --device-auth, "
     "then orch accounts doctor; not logged in"),
    (sign_in("claude-default", "signed-out", account_doctor.TOKEN_AUTH),
     "signed-out; run: remove the token export from claude-bot's login profile on pc, "
     f"then orch accounts doctor; {account_doctor.TOKEN_AUTH}"),
    (sign_in("claude-b", "mismatch", "same sign-in as account claude-default"),
     "mismatch; run: sign claude-b in to its own account as claude-bot on pc: "
     f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={CLAUDE_B_HOME} claude auth login, then orch accounts doctor; "
     "same sign-in as account claude-default"),
    (sign_in("codex-default", "unreachable", account_doctor.SSH_DOWN),
     "unreachable; run: fix ssh to pc for codex, then orch accounts doctor; device unreachable over ssh"),
    (sign_in("claude-b", "unreachable", account_doctor.PLACEHOLDER_DEVICE, device="mac"),
     "unreachable; run: fix ssh to mac for claude, then orch accounts doctor; device has install placeholders"),
    (sign_in("claude-default", "ok", ""), None),
], ids=["signed-out", "signed-out-default", "token-auth", "mismatch", "unreachable", "placeholder", "ok"])
def test_flags_name_the_operator_step_for_each_failing_status(
    tmp_path: Path, row: SignIn, expected: str | None
) -> None:
    flagged = account_doctor.flags([row], {}, flag_config(tmp_path), "Owner/Factory")
    key = ("owner/factory", f"{row.account}@{row.device}", "account-signin")
    assert flagged == ({} if expected is None else {key: expected})


def test_a_default_account_flag_names_no_account_folder(tmp_path: Path) -> None:
    rows = [sign_in("claude-default", "signed-out", account_doctor.NOT_LOGGED_IN),
            sign_in("claude-default", "mismatch", "another sign-in on device mac")]
    for row in rows:
        (detail,) = account_doctor.flags([row], {}, flag_config(tmp_path), "owner/factory").values()
        assert "CLAUDE_CONFIG_DIR=" not in detail


SPACED_MACHINES = DOCTOR_MACHINES.replace(
    "  - {id: claude-b, harness: claude, signed_in_on: [pc, mac]}",
    "  - {id: claude-b, harness: claude, signed_in_on: [pc]}\n"
    "  - {id: codex-b, harness: codex, signed_in_on: [pc]}",
).replace("home: /home/{bot}", "home: /home/{bot}/Bot Home")
FAKE_LOGIN = "#!/bin/sh\nprintf 'login %s %s\\n' \"$0\" \"${CLAUDE_CONFIG_DIR-${CODEX_HOME-unset}}\"\n"


def run_step(tmp_path: Path, detail: str, environ: dict[str, str]) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("claude", "codex"):
        (bin_dir / name).write_text(FAKE_LOGIN, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    command = detail.split(" on pc: ", 1)[1].split(", then orch accounts doctor", 1)[0]
    done = subprocess.run(
        ["bash", "-c", command], env={"PATH": f"{bin_dir}:/usr/bin:/bin", **environ},
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("account, variable, expected", [
    ("claude-default", "CLAUDE_CONFIG_DIR", "claude unset"),
    ("codex-default", "CODEX_HOME", "codex unset"),
    ("claude-b", "CLAUDE_CONFIG_DIR", "claude /home/claude-bot/Bot Home/.factory-accounts/claude-b"),
    ("codex-b", "CODEX_HOME", "codex /home/codex-bot/Bot Home/.factory-accounts/codex-b"),
], ids=["claude-default", "codex-default", "claude-named", "codex-named"])
@pytest.mark.parametrize("status", ["signed-out", "mismatch"])
def test_the_flagged_login_command_signs_in_the_home_the_doctor_probes(
    tmp_path: Path, account: str, variable: str, expected: str, status: str
) -> None:
    path = tmp_path / "spaced.yml"
    path.write_text(SPACED_MACHINES, encoding="utf-8")
    (detail,) = account_doctor.flags([sign_in(account, status, "x")], {}, config_of(path), "owner/factory").values()
    ran = run_step(tmp_path, detail, {variable: "/synthetic/other-account"})
    program, home = expected.split(" ", 1)
    assert ran == f"login {tmp_path / 'bin' / program} {home}"


def test_a_stored_flag_keeps_its_operator_step_however_long_the_explanation(tmp_path: Path) -> None:
    accounts = [f"claude-{index}-" + "x" * 45 for index in range(10)]
    path = tmp_path / "long.yml"
    path.write_text(POLLER_MACHINES.replace(
        "  - {id: claude-b, harness: claude, signed_in_on: [pc]}",
        "\n".join(f"  - {{id: {account}, harness: claude, signed_in_on: [pc]}}" for account in accounts),
    ), encoding="utf-8")
    config = config_of(path)
    probes = [account_doctor.parse_claude(account, "pc", 0, claude_reply())
              for account in config.accounts_on("pc", "claude")]
    rows = account_doctor.judge(probes, NOW)
    connection = connect(tmp_path / "orch.db")
    account_doctor.write(connection, rows, config, "owner/factory", NOW)
    details = {str(row[1]): str(row[3]) for row in attention_rows(connection)}
    assert len(details) == 11
    for detail in details.values():
        assert "claude auth login, then orch accounts doctor" in detail
    assert "run: sign claude-default in to its own account" in details["claude-default@pc"]


def test_run_without_a_repo_writes_the_table_and_raises_no_flag(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    path = tmp_path / "machines.yml"
    path.write_text(POLLER_MACHINES, encoding="utf-8")
    rows = account_doctor.run(connection, config_of(path), transport, NOW, None)
    assert {(row.account, row.status) for row in rows} == {
        ("claude-default", "ok"), ("claude-b", "signed-out"), ("codex-default", "ok")}
    assert [row[:3] for row in stored(connection)] == [
        ("claude-b", "pc", "signed-out"), ("claude-default", "pc", "ok"), ("codex-default", "pc", "ok")]
    assert attention_rows(connection) == []


def test_doctor_cli_raises_and_clears_the_flag_for_the_factory_repo(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lib.self_deploy.own_repo", lambda *_: "owner/factory")
    assert world.doctor() == 0
    with contextlib.closing(sqlite3.connect(world.db)) as connection:
        raised = [row[:3] for row in attention_rows(connection)]
    assert ("owner/factory", "claude-c@pc", "account-signin") in raised
    replies = world.tmp / "replies" / "claude"
    (replies / "claude-c").write_bytes(claude_reply(org=ORG_B, email="bot-three@example.com"))
    (replies / "claude-c.code").write_text("0", encoding="utf-8")
    assert world.doctor() == 0
    with contextlib.closing(sqlite3.connect(world.db)) as connection:
        assert "claude-c@pc" not in [row[1] for row in attention_rows(connection)]


def test_the_dashboard_lists_an_account_signin_flag_by_its_reason(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from tests.test_dashboard import NOW as DASHBOARD_NOW, seeded

    db, log = seeded(tmp_path)
    rows = [sign_in("claude-b", "signed-out", account_doctor.NOT_LOGGED_IN)]
    with contextlib.closing(sqlite3.connect(db)) as connection:
        account_doctor.write(connection, rows, flag_config(tmp_path), "owner/factory", DASHBOARD_NOW)
    items = collect_snapshot(db, log, now=DASHBOARD_NOW)["attention"]["items"]
    assert [item["detail"] for item in items if item.get("ticket_id") == "claude-b@pc"] == [
        f"account-signin: signed-out; run: sign in as claude-bot on pc: "
        f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={CLAUDE_B_HOME} "
        "claude auth login, then orch accounts doctor; not logged in"]


def holds(queue_or_connection: SQLiteJobQueue | sqlite3.Connection) -> list[tuple[object, ...]]:
    if isinstance(queue_or_connection, SQLiteJobQueue):
        with contextlib.closing(queue_or_connection.connect()) as connection:
            return holds(connection)
    return [tuple(row) for row in queue_or_connection.execute(
        f"SELECT account, device, since, source, reason FROM {account_doctor.HOLDS} ORDER BY account, device"
    )]


def preflight_hold(queue: SQLiteJobQueue, at: float) -> None:
    with contextlib.closing(queue.connect()) as connection:
        account_doctor.hold(connection, "claude-b", "pc", "preflight", account_doctor.NOT_LOGGED_IN, at)
        connection.commit()


def test_repeated_holds_keep_one_row_and_the_first_since(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(connection, "claude-b", "pc", "preflight", "first", NOW)
    account_doctor.hold(connection, "claude-b", "pc", "runtime", "second", NOW + 60)
    account_doctor.hold(connection, "codex-default", "pc", "runtime", "other", NOW + 90)
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "preflight", "first"), ("codex-default", "pc", NOW + 90, "runtime", "other")]
    assert account_doctor.held(connection) == frozenset({("claude-b", "pc"), ("codex-default", "pc")})


def test_held_reads_an_empty_set_before_any_hold(tmp_path: Path) -> None:
    assert account_doctor.held(connect(tmp_path / "orch.db")) == frozenset()


def test_two_failed_launches_on_one_bad_login_raise_one_flag_with_one_raised_at(tmp_path: Path) -> None:
    world = poller(tmp_path)
    world.poll(0.0)
    assert world.flags() == []
    sign_out_claude_b(world.transport)
    preflight_hold(world.queue, 10.0)
    world.poll(20.0)
    assert len(world.transport.exchanges) == 2 + (1 + PROBE_ATTEMPTS)
    assert [(flag[:3], flag[4]) for flag in world.flags()] == [(KEY, 20.0)]
    preflight_hold(world.queue, 30.0)
    world.poll(40.0)
    assert len(world.transport.exchanges) == 2 + (1 + PROBE_ATTEMPTS)
    world.poll(140.0)
    assert len(world.transport.exchanges) == 2 + 2 * (1 + PROBE_ATTEMPTS)
    assert [(flag[:3], flag[4]) for flag in world.flags()] == [(KEY, 20.0)]
    assert holds(world.queue) == [("claude-b", "pc", 10.0, "preflight", account_doctor.NOT_LOGGED_IN)]


def test_a_later_ok_status_clears_the_hold_and_the_flag_with_no_hand_write(tmp_path: Path) -> None:
    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    preflight_hold(world.queue, 0.0)
    world.poll(10.0)
    assert [flag[:3] for flag in world.flags()] == [KEY]
    world.transport.replies = DoctorTransport().replies
    world.poll(130.0)
    with contextlib.closing(world.queue.connect()) as connection:
        assert account_doctor.held(connection) == frozenset()
    assert world.flags() == []
    world.poll(250.0)
    assert len(world.transport.exchanges) == (1 + PROBE_ATTEMPTS) + 2


def test_a_held_pair_is_rechecked_every_2_minutes_then_every_30_once_clear(tmp_path: Path) -> None:
    world = poller(tmp_path)
    sign_out_claude_b(world.transport)
    world.poll(0.0)
    assert holds(world.queue) == [("claude-b", "pc", 0.0, "doctor", account_doctor.NOT_LOGGED_IN)]
    world.poll(60.0)
    assert len(world.transport.exchanges) == 1 + PROBE_ATTEMPTS
    world.poll(120.0)
    assert len(world.transport.exchanges) == 2 * (1 + PROBE_ATTEMPTS)
    world.transport.replies = DoctorTransport().replies
    world.poll(240.0)
    assert holds(world.queue) == []
    world.poll(360.0)
    assert len(world.transport.exchanges) == 2 * (1 + PROBE_ATTEMPTS) + 2
    world.poll(240.0 + account_doctor.INTERVAL_SECONDS)
    assert len(world.transport.exchanges) == 2 * (1 + PROBE_ATTEMPTS) + 4


class HoldDuringProbe(DoctorTransport):
    def __init__(self, db: Path, at: float) -> None:
        super().__init__()
        self.db = db
        self.at = at

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        with contextlib.closing(connect(self.db)) as connection:
            account_doctor.hold(connection, "claude-b", "pc", "runtime", "authentication_failed", self.at)
        return super().exchange(argv, timeout=timeout, input=input)


def poller_config(tmp_path: Path) -> MachinesConfig:
    path = tmp_path / "machines.yml"
    path.write_text(POLLER_MACHINES, encoding="utf-8")
    return config_of(path)


@pytest.mark.parametrize("at", [NOW, NOW + 5])
def test_a_hold_written_during_the_probe_survives_an_ok_reading(tmp_path: Path, at: float) -> None:
    db = tmp_path / "orch.db"
    connection = connect(db)
    config = poller_config(tmp_path)
    rows = account_doctor.run(connection, config, HoldDuringProbe(db, at), NOW, "Owner/Factory")
    assert {row.status for row in rows} == {"ok"}
    assert holds(connection) == [("claude-b", "pc", at, "runtime", "authentication_failed")]
    assert [row[:3] for row in attention_rows(connection)] == [KEY]
    account_doctor.run(connection, config, DoctorTransport(), NOW + 120, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []


@pytest.mark.parametrize("at", [NOW + 120, NOW + 125])
def test_a_hold_written_during_the_probe_on_a_held_pair_survives_an_ok_reading(tmp_path: Path, at: float) -> None:
    db = tmp_path / "orch.db"
    connection = connect(db)
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    rows = account_doctor.run(connection, config, HoldDuringProbe(db, at), NOW + 120, "Owner/Factory")
    assert {row.status for row in rows} == {"ok"}
    assert holds(connection) == [("claude-b", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    assert [(row[:3], row[4]) for row in attention_rows(connection)] == [(KEY, NOW)]
    account_doctor.run(connection, config, DoctorTransport(), NOW + 240, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []


@pytest.mark.parametrize("reply, step", [
    (claude_reply(method="oauth_token"), "remove the token export from claude-bot's login profile on pc"),
    (claude_reply(), "sign claude-b in to its own account as claude-bot on pc"),
], ids=["token-auth", "mismatch"])
def test_a_newer_failed_diagnosis_on_a_held_pair_names_its_own_step(tmp_path: Path, reply: bytes, step: str) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply()), (1, 0, reply))
    rows = account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    (current,) = [row for row in rows if row.account == "claude-b"]
    ((detail, raised_at),) = [(row[3], row[4]) for row in attention_rows(connection) if row[:3] == KEY]
    assert raised_at == NOW
    assert step in str(detail)
    assert str(detail).endswith(current.detail)


def test_an_ok_reading_clears_a_hold_written_before_the_probe(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(connection, "claude-b", "pc", "runtime", "authentication_failed", NOW - 1)
    account_doctor.run(connection, poller_config(tmp_path), DoctorTransport(), NOW, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_a_hold_on_a_pair_machines_yml_no_longer_lists_is_dropped(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(connection, "claude-gone", "pc", "runtime", "authentication_failed", NOW + 5)
    account_doctor.run(connection, poller_config(tmp_path), DoctorTransport(), NOW, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_an_unreached_reading_keeps_the_hold_and_its_signed_out_flag(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    (before,) = attention_rows(connection)
    transport.replies = {alias: b"" for alias in transport.replies}
    rows = account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert {row.status for row in rows} == {"unreachable"}
    assert holds(connection) == [("claude-b", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    flags = {row[1]: row for row in attention_rows(connection)}
    assert flags["claude-b@pc"][3:] == before[3:]


@pytest.mark.parametrize("reply, code", [
    (claude_reply(method="oauth_token"), 0),
    (claude_reply(), 0),
    (b"not json", 0),
    (claude_reply(org=ORG_B, email=EMAIL_B), 1),
], ids=["token-auth", "mismatch", "not-understood", "exit-nonzero"])
def test_only_a_not_logged_in_reading_holds_the_pair(tmp_path: Path, reply: bytes, code: int) -> None:
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply()), (1, code, reply))
    account_doctor.run(connection, poller_config(tmp_path), transport, NOW, "Owner/Factory")
    assert holds(connection) == []
    assert "claude-b@pc" in [row[1] for row in attention_rows(connection)]


@pytest.mark.parametrize("last, newest, now, expected", [
    (None, None, NOW, True),
    (NOW, None, NOW + account_doctor.INTERVAL_SECONDS - 1, False),
    (NOW, None, NOW + account_doctor.INTERVAL_SECONDS, True),
    (NOW, NOW + 1, NOW + 2, True),
    (NOW, NOW, NOW + 2, False),
    (NOW, NOW - 50, NOW + account_doctor.HELD_INTERVAL_SECONDS - 1, False),
    (NOW, NOW - 50, NOW + account_doctor.HELD_INTERVAL_SECONDS, True),
], ids=["first", "clear-waits", "clear-due", "new-hold", "own-hold", "held-waits", "held-due"])
def test_due(last: float | None, newest: float | None, now: float, expected: bool) -> None:
    assert account_doctor.due(last, newest, now) is expected


def test_a_signin_fence_is_refused_while_a_pair_is_held_and_unfence_clears_it(tmp_path: Path) -> None:
    pairs = [("claude-b", "pc"), ("claude-c", "pc")]
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db", isolation_level=None)) as connection:
        assert account_doctor.reserve_pair(connection, "claude-c", "pc", "signin-1", NOW)
        assert account_doctor.fence_signins(connection, pairs, NOW + 1) is False
        assert account_doctor.signing_out(connection, NOW + 1) == {("claude-c", "pc")}
        account_doctor.release_pair(connection, "claude-c", "pc", "signin-1")
        assert account_doctor.fence_signins(connection, pairs, NOW + 1) is True
        assert account_doctor.signing_out(connection, NOW + 1) == set(pairs)
        assert not account_doctor.reserve_pair(connection, "claude-b", "pc", "signin-2", NOW + 2)
        account_doctor.unfence_signins(connection)
        assert account_doctor.signing_out(connection, NOW + 1) == frozenset()


def test_a_signin_fence_expires_after_the_lease(tmp_path: Path) -> None:
    lease = account_doctor.SIGNOUT_LEASE_SECONDS
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db", isolation_level=None)) as connection:
        assert account_doctor.reserve_pair(connection, "claude-c", "pc", "signin-1", NOW)
        assert account_doctor.fence_signins(connection, [("claude-c", "pc")], NOW + lease) is True
        assert account_doctor.signing_out(connection, NOW + 2 * lease - 1) == {("claude-c", "pc")}
        assert account_doctor.reserve_pair(connection, "claude-c", "pc", "signin-2", NOW + 2 * lease)


def test_extend_signin_fence_covers_pairs_added_during_active_fence(tmp_path: Path) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db", isolation_level=None)) as connection:
        assert account_doctor.fence_signins(connection, (), NOW) is True
        assert account_doctor.fence_signins(connection, (), NOW + 1) is False
        assert not account_doctor.reserve_pair(connection, "claude-new", "pc", "signin-1", NOW + 1)
        account_doctor.extend_signin_fence(connection, [("claude-new", "pc")])
        assert account_doctor.signing_out(connection, NOW + 1) == {("claude-new", "pc")}
        account_doctor.unfence_signins(connection)
        assert account_doctor.signing_out(connection, NOW + 1) == frozenset()
        assert account_doctor.reserve_pair(connection, "claude-new", "pc", "signin-1", NOW + 2)


def drops(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [tuple(row) for row in connection.execute(
        f"SELECT account, device, since, announced FROM {account_doctor.DROPS} ORDER BY account, device")]


@pytest.mark.parametrize("opened", [connect, lambda path: SQLiteJobQueue(path, clock=lambda: NOW).connect()],
                         ids=["cli", "queue"])
def test_a_definite_signed_out_row_records_an_unannounced_drop(
    tmp_path: Path, opened: Callable[[Path], sqlite3.Connection]
) -> None:
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply(method="oauth_token")), (1, 1, SIGNED_OUT_CLAUDE))
    with contextlib.closing(opened(tmp_path / "orch.db")) as connection:
        account_doctor.run(connection, poller_config(tmp_path), transport, NOW, "Owner/Factory")
    with contextlib.closing(connect(tmp_path / "orch.db")) as connection:
        assert drops(connection) == [("claude-b", "pc", NOW, 0), ("claude-default", "pc", NOW, 0)]


def test_a_held_pair_that_reads_unreachable_is_a_drop(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(connection, "claude-b", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW - 1)
    transport = DoctorTransport()
    transport.replies = {alias: b"" for alias in transport.replies}
    rows = account_doctor.run(connection, poller_config(tmp_path), transport, NOW, "Owner/Factory")
    assert {row.status for row in rows} == {"unreachable"}
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]


def test_a_drop_read_again_keeps_its_since(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]
    transport.replies = {alias: b"" for alias in transport.replies}
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]


def test_an_ok_row_deletes_the_drop_and_the_next_drop_takes_a_new_since(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]
    account_doctor.run(connection, config, DoctorTransport(), NOW + 120, "Owner/Factory")
    assert drops(connection) == []
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert drops(connection) == [("claude-b", "pc", NOW + 240, 0)]


def test_a_pair_that_leaves_machines_config_loses_its_drop(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    sign_out_claude_b(transport)
    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]
    account_doctor.write(connection, [row for row in rows if row.account != "claude-b"], config,
                         "Owner/Factory", NOW + 120)
    assert drops(connection) == []


@pytest.mark.parametrize("status, detail", [
    ("unreachable", account_doctor.SSH_DOWN),
    ("mismatch", "same sign-in as account claude-default"),
    ("signed-out", account_doctor.NOT_UNDERSTOOD),
    ("signed-out", account_doctor.EXIT_NONZERO),
], ids=["unreachable", "mismatch", "not-understood", "exit-nonzero"])
def test_an_unreachable_mismatch_or_inconclusive_row_with_no_hold_leaves_the_drops_as_they_are(
    tmp_path: Path, status: str, detail: str
) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    pairs = ("claude-b", "claude-default")
    account_doctor.write(connection, [sign_in(account, status, detail) for account in pairs], config, None, NOW)
    assert drops(connection) == []
    account_doctor.write(connection, [sign_in(account, "signed-out", account_doctor.TOKEN_AUTH) for account in pairs],
                         config, None, NOW + 1, deliberate=("claude-b", "pc"))
    account_doctor.write(connection, [sign_in(account, status, detail) for account in pairs], config, None, NOW + 2)
    assert holds(connection) == []
    assert drops(connection) == [("claude-b", "pc", NOW + 1, 1), ("claude-default", "pc", NOW + 1, 0)]


def test_a_deliberate_pair_is_recorded_announced(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    rows = [sign_in(account, "signed-out", account_doctor.NOT_LOGGED_IN) for account in ("claude-b", "claude-default")]
    account_doctor.write(connection, rows, config, None, NOW, deliberate=("claude-b", "pc"))
    assert drops(connection) == [("claude-b", "pc", NOW, 1), ("claude-default", "pc", NOW, 0)]
    account_doctor.write(connection, rows, config, None, NOW + 1, deliberate=("claude-default", "pc"))
    assert drops(connection) == [("claude-b", "pc", NOW, 1), ("claude-default", "pc", NOW, 1)]
    account_doctor.write(connection, rows, config, None, NOW + 2)
    assert drops(connection) == [("claude-b", "pc", NOW, 1), ("claude-default", "pc", NOW, 1)]
    other = connect(tmp_path / "other.db")
    for row in (sign_in("codex-default", "ok", ""), sign_in("codex-default", "unreachable", account_doctor.SSH_DOWN)):
        account_doctor.write(other, [row], config, None, NOW, deliberate=("codex-default", "pc"))
        assert drops(other) == []


TOKEN_READING = ("signed-out; run: remove the token export from claude-bot's login profile on pc, "
                 f"then orch accounts doctor; {account_doctor.TOKEN_AUTH}")
HELD_READING = (f"signed-out; run: sign in as claude-bot on pc: env -u CLAUDE_CODE_OAUTH_TOKEN "
                f"CLAUDE_CONFIG_DIR={CLAUDE_B_HOME} claude auth login, then orch accounts doctor; "
                f"{account_doctor.AUTHENTICATION_FAILED}")


def test_take_unannounced_marks_in_the_callers_transaction(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    account_doctor.hold(connection, "claude-b", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW - 1)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply(method="oauth_token")), (1, 0, b"not json"))
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    expected = [account_doctor.Drop("claude-b", "pc", "claude", NOW, HELD_READING),
                account_doctor.Drop("claude-default", "pc", "claude", NOW, TOKEN_READING)]
    assert {row[1]: row[3] for row in attention_rows(connection)} == {
        "claude-b@pc": HELD_READING, "claude-default@pc": TOKEN_READING}
    connection.execute("BEGIN IMMEDIATE")
    assert account_doctor.take_unannounced(connection, config) == expected
    connection.execute("ROLLBACK")
    assert drops(connection) == [("claude-b", "pc", NOW, 0), ("claude-default", "pc", NOW, 0)]
    connection.execute("BEGIN IMMEDIATE")
    assert account_doctor.take_unannounced(connection, config) == expected
    connection.execute("COMMIT")
    assert drops(connection) == [("claude-b", "pc", NOW, 1), ("claude-default", "pc", NOW, 1)]
    assert account_doctor.take_unannounced(connection, config) == []


def test_take_unannounced_skips_a_pair_the_config_does_not_declare(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    account_doctor.write(connection, [sign_in("claude-b", "signed-out", account_doctor.TOKEN_AUTH)], config, None, NOW)
    connection.execute(f"INSERT INTO {account_doctor.TABLE} (account, device, status, checked_at, detail) "
                       "VALUES ('claude-gone', 'pc', 'signed-out', ?, 'not logged in')", (NOW,))
    connection.execute(f"INSERT INTO {account_doctor.DROPS} VALUES ('claude-gone', 'pc', ?, 0)", (NOW - 5,))
    assert account_doctor.take_unannounced(connection, config) == [
        account_doctor.Drop("claude-b", "pc", "claude", NOW, TOKEN_READING)]
    assert drops(connection) == [("claude-b", "pc", NOW, 1), ("claude-gone", "pc", NOW - 5, 0)]


MISSING_CLI_MACHINES = """\
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {claude: claude-bot, codex: codex-bot, cursor: cursor-bot, gemini: gemini-bot}
    home: HOME
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 1
    harnesses: {claude: claude-bot, codex: codex-bot, cursor: cursor-bot, gemini: gemini-bot}
    workdir_root: HOME/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: HOME
"""
NO_HARNESS_PATH = "/usr/bin:/bin"
INSTALL_READING = ("signed-out; run: install the claude CLI for claude-bot on pc, then orch accounts doctor; "
                   "harness CLI not found")


class ShellTransport:
    def __init__(self, home: Path) -> None:
        self.env = {"HOME": str(home), "PATH": NO_HARNESS_PATH}

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        done = subprocess.run(["/bin/sh", "-c", argv[-1]], env=self.env, capture_output=True, timeout=timeout,
                              check=False)
        return Exchanged(done.returncode, done.stdout, done.stderr.decode())


def missing_cli_world(tmp_path: Path) -> tuple[MachinesConfig, ShellTransport, dict[str, str]]:
    home = tmp_path / "home"
    home.mkdir()
    path = tmp_path / "missing-cli.yml"
    path.write_text(MISSING_CLI_MACHINES.replace("HOME", str(home)), encoding="utf-8")
    return config_of(path), ShellTransport(home), {"HOME": str(home), "PATH": NO_HARNESS_PATH}


@pytest.mark.parametrize("where", ["box", "pc"])
@pytest.mark.parametrize("harness", sorted(get_args(account_doctor.Harness)))
def test_exit_127_reads_harness_cli_not_found_for_every_harness(tmp_path: Path, harness: str, where: str) -> None:
    config, transport, environ = missing_cli_world(tmp_path)
    device = config.device(where)
    account = device.account_for(harness)
    if device.local:
        reading = account_doctor._probe_local(
            device, harness, account, config.account_home(where, harness, account), environ)
    else:
        [reading] = account_doctor.probe(transport, config, device, harness)
    [row] = account_doctor.judge([reading], NOW)
    assert (row.account, row.status, row.detail) == (account, "signed-out", "harness CLI not found")
    assert account_doctor.CLI_NOT_FOUND not in account_doctor._INCONCLUSIVE


@pytest.mark.parametrize("where", ["box", "pc"])
@pytest.mark.parametrize("harness", sorted(get_args(account_doctor.Harness)))
def test_the_job_preflight_does_not_raise_for_a_missing_cli(tmp_path: Path, harness: str, where: str) -> None:
    config, transport, environ = missing_cli_world(tmp_path)
    device = config.device(where)
    account_doctor.check_login(transport, config, device, harness, device.account_for(harness), environ)


def test_a_missing_cli_is_a_drop(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed((0, 0, claude_reply()), (1, 127, b""))
    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    assert [(row.account, row.status, row.detail) for row in rows if row.status != "ok"] == [
        ("claude-b", "signed-out", "harness CLI not found")]
    assert drops(connection) == [("claude-b", "pc", NOW, 0)]
    assert account_doctor.take_unannounced(connection, config) == [
        account_doctor.Drop("claude-b", "pc", "claude", NOW, INSTALL_READING)]


def test_the_flag_for_a_missing_cli_says_install(tmp_path: Path) -> None:
    row = sign_in("claude-b", "signed-out", "harness CLI not found")
    assert account_doctor.flags([row], {}, flag_config(tmp_path), "Owner/Factory") == {KEY: INSTALL_READING}


@pytest.mark.parametrize("code, state, expected", [
    (0, "success", account_doctor.GH_OK),
    (0, "none", account_doctor.GH_NOT_LOGGED_IN),
    (0, "error", account_doctor.GH_NOT_LOGGED_IN),
    (127, "unclear", account_doctor.GH_CLI_NOT_FOUND),
    (127, None, account_doctor.GH_CLI_NOT_FOUND),
    (127, "success", account_doctor.GH_CLI_NOT_FOUND),
    (0, "timeout", account_doctor.GH_INCONCLUSIVE),
    (0, "unclear", account_doctor.GH_INCONCLUSIVE),
    (0, None, account_doctor.GH_INCONCLUSIVE),
    (1, "none", account_doctor.GH_INCONCLUSIVE),
    (1, "error", account_doctor.GH_INCONCLUSIVE),
], ids=[
    "success", "none", "error", "127-unclear", "127-none", "127-success",
    "timeout", "unclear", "state-none", "exit-1-none", "exit-1-error",
])
def test_parse_gh_classifies_exit_code_and_state(code: int, state: str | None, expected: str) -> None:
    assert account_doctor.parse_gh(code, state) == expected


def test_gh_reply_parses_only_the_frame_after_all_account_frames() -> None:
    assert account_doctor._gh_reply(framed((0, 0, b"a"), (1, 0, b"b"), gh=(0, "none")), 2) == (0, "none")
    assert account_doctor._gh_reply(framed((0, 0, b"a"), gh=(127, "unclear")), 1) == (127, "unclear")
    assert account_doctor._gh_reply(
        framed((0, 0, b"a"), before=b"ORCH-GH 0 error\n", gh=(0, "success")), 1
    ) == (0, "success")
    assert account_doctor._gh_reply(framed((0, 0, b"a"), before=b"ORCH-GH 0 error\n", gh=None), 1) is None
    assert account_doctor._gh_reply(
        framed((0, 0, b"first\nORCH-GH 0 error\nstill"), (1, 0, b"second"), gh=(0, "success")), 2
    ) == (0, "success")
    assert account_doctor._gh_reply(
        framed((0, 0, b"first\nORCH-GH 0 error\nstill"), (1, 0, b"second"), gh=None), 2
    ) is None
    assert account_doctor._gh_reply(framed((0, 0, b"only"), gh=(0, "none")), 2) is None
    assert account_doctor._gh_reply(framed((0, 0, b"only"), gh=None), 1) is None
    assert account_doctor._gh_reply(b"no begin\nORCH-GH 0 none\n", 0) is None


def test_status_script_probes_gh_only_when_repo_is_given() -> None:
    with_repo = shlex.split(account_doctor.status_script("claude", [None], bot="claude-bot", repo="owner/factory"))[3]
    for name in github_app_token.TOKEN_VARIABLES:
        assert f"-u {name}" in with_repo
    assert "ORCH_JOB_BOT=claude-bot" in with_repo
    assert "GH_REPO=owner/factory" in with_repo
    assert "--show-token" not in with_repo
    assert "2>/dev/null" in with_repo
    assert "ORCH-GH" in with_repo

    quoted_repo = shlex.split(account_doctor.status_script("claude", [None], bot="claude-bot", repo="owner/my repo"))[3]
    assert "GH_REPO='owner/my repo'" in quoted_repo

    without_repo = account_doctor.status_script("claude", [None], bot="claude-bot", repo=None)
    empty_repo = account_doctor.status_script("claude", [None], bot="claude-bot", repo="")
    assert without_repo == empty_repo
    assert "gh auth status" not in without_repo
    assert "ORCH-GH" not in without_repo


def test_judge_applies_gh_failure_only_to_otherwise_ok_rows() -> None:
    gh_missing = replace(claude_probe(account="one"), gh=account_doctor.GH_NOT_LOGGED_IN)
    gh_not_found = replace(claude_probe(account="two", reply=claude_reply(org=ORG_B, email=EMAIL_B)),
                           gh=account_doctor.GH_CLI_NOT_FOUND)
    rows = judged(gh_missing, gh_not_found)
    assert (rows[("one", "box")].status, rows[("one", "box")].detail, rows[("one", "box")].fingerprint) == (
        "signed-out", account_doctor.GH_NOT_LOGGED_IN, fingerprint(ORG, EMAIL))
    assert (rows[("two", "box")].status, rows[("two", "box")].detail, rows[("two", "box")].fingerprint) == (
        "signed-out", account_doctor.GH_CLI_NOT_FOUND, fingerprint(ORG_B, EMAIL_B))

    shared = judged(
        replace(claude_probe(account="dup-a"), gh=account_doctor.GH_NOT_LOGGED_IN),
        replace(claude_probe(account="dup-b"), gh=account_doctor.GH_NOT_LOGGED_IN),
    )
    assert shared[("dup-a", "box")].status == shared[("dup-b", "box")].status == "mismatch"

    harness_out = replace(claude_probe(account="out", code=1, reply=SIGNED_OUT_CLAUDE), gh=account_doctor.GH_NOT_LOGGED_IN)
    assert judged(harness_out)[("out", "box")].detail == account_doctor.NOT_LOGGED_IN

    unreached = Probe("away", "mac", "claude", False, False, None, None, None, account_doctor.SSH_DOWN,
                      gh=account_doctor.GH_NOT_LOGGED_IN)
    assert (judged(unreached)[("away", "mac")].status, judged(unreached)[("away", "mac")].detail) == (
        "unreachable", account_doctor.SSH_DOWN)


@pytest.mark.parametrize("gh_frame, detail, expected_step", [
    ((0, "none"), "gh auth missing or expired",
     "sign claude-bot in to gh on pc: env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN "
     "-u GITHUB_ENTERPRISE_TOKEN gh auth login; a bot on the GitHub App instead needs its app-token gh wrapper "
     "and an unexpired token (deploy/app-token-service.sh install-harness, factory-app-token.timer), "
     "then orch accounts doctor"),
    ((127, "unclear"), "gh CLI not found", "install gh for claude-bot on pc, then orch accounts doctor"),
], ids=["gh-missing-auth", "gh-cli-not-found"])
def test_gh_failure_holds_the_pair_and_raises_its_remediation_flag(
    tmp_path: Path, gh_frame: tuple[int, str], detail: str, expected_step: str
) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=gh_frame)
    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    by_pair = {(row.account, row.device): row for row in rows}
    assert (by_pair[("claude-default", "pc")].status, by_pair[("claude-default", "pc")].detail) == ("signed-out", detail)
    assert (by_pair[("claude-b", "pc")].status, by_pair[("claude-b", "pc")].detail) == ("signed-out", detail)
    assert by_pair[("codex-default", "pc")].status == "ok"
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "doctor", detail),
        ("claude-default", "pc", NOW, "doctor", detail),
    ]
    flagged = {row[1]: row[3] for row in attention_rows(connection)}
    assert flagged["claude-b@pc"] == f"signed-out; run: {expected_step}; {detail}"
    assert flagged["claude-default@pc"] == f"signed-out; run: {expected_step}; {detail}"


def test_doctor_detects_missing_or_expired_gh_auth_end_to_end(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("lib.self_deploy.own_repo", lambda *_: "owner/factory")
    gh_err_canary = "gh-stderr-secret-canary-9b4f"
    gh_out_canary = "gh-stdout-secret-canary-7e2a"
    gh_token_canaries = {name: f"ghp_canary_{name.lower()}_8811" for name in github_app_token.TOKEN_VARIABLES}
    world.profile("".join(f"export {name}={value}\n" for name, value in gh_token_canaries.items()))
    world.set_gh("claude-bot", stdout="none\n", code=0, stderr=f"{gh_err_canary}\n")
    world.set_gh("codex-bot", stdout="error\n", code=0)
    world.set_gh("cursor-bot", stdout="success\n", code=0)

    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "codex-default"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == (
            "signed-out", account_doctor.GH_NOT_LOGGED_IN)
    for account in ("claude-c", "codex-b"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == (
            "signed-out", account_doctor.NOT_LOGGED_IN)
    assert rows[("cursor-default", "pc")].status == "ok"

    with contextlib.closing(connect(world.db)) as connection:
        held_rows = {(a, d): (src, reason) for a, d, _, src, reason in holds(connection)}
        flagged = {row[1]: str(row[3]) for row in attention_rows(connection)}
    for account in ("claude-default", "claude-b", "codex-default"):
        assert held_rows[(account, "pc")] == ("doctor", account_doctor.GH_NOT_LOGGED_IN)
    assert ("cursor-default", "pc") not in held_rows
    assert "gh auth login" in flagged["claude-default@pc"]
    assert "claude-bot" in flagged["claude-default@pc"]
    assert "pc" in flagged["claude-default@pc"]

    calls = world.gh_calls()
    assert {bot for bot, _, _ in calls} == {"claude-bot", "codex-bot", "cursor-bot"}
    assert all(repo == "owner/factory" for _, repo, _ in calls)
    for _, _, names in calls:
        assert not names & set(github_app_token.TOKEN_VARIABLES)

    world.set_gh("cursor-bot", stdout=f"{gh_out_canary}\n", code=0)
    assert world.doctor() == 0
    assert world.rows()[("cursor-default", "pc")].status == "ok"

    world.set_gh("cursor-bot", stdout="timeout\n", code=0)
    assert world.doctor() == 0
    assert world.rows()[("cursor-default", "pc")].status == "ok"
    with contextlib.closing(connect(world.db)) as connection:
        assert ("cursor-default", "pc") not in {(a, d) for a, d, *_ in holds(connection)}
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        dump = "\n".join(connection.iterdump()).encode()

    printed = capsys.readouterr()
    surfaces = {
        "iterdump": dump,
        "orch.db": world.db.read_bytes(),
        "stdout": printed.out.encode(),
        "stderr": printed.err.encode(),
    }
    for canary in (gh_err_canary, gh_out_canary, *gh_token_canaries.values()):
        for name, data in surfaces.items():
            assert canary.encode() not in data, f"{canary} reached {name}"

    world.set_gh("claude-bot", stdout="success\n", code=0)
    world.set_gh("codex-bot", stdout="success\n", code=0)
    world.set_gh("cursor-bot", stdout="success\n", code=0)
    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "codex-default", "cursor-default"):
        assert rows[(account, "pc")].status == "ok"
    with contextlib.closing(connect(world.db)) as connection:
        held_pairs = {(a, d) for a, d, *_ in holds(connection)}
        flagged_ids = {row[1] for row in attention_rows(connection)}
    for account in ("claude-default", "claude-b", "codex-default"):
        assert (account, "pc") not in held_pairs
        assert f"{account}@pc" not in flagged_ids


def test_doctor_detects_missing_gh_binary_end_to_end(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.self_deploy.own_repo", lambda *_: "owner/factory")
    (world.bin / "gh").unlink()
    tools = world.tmp / "no-gh-tools"
    tools.mkdir()
    for tool in ("sh", "bash", "env", "cat", "cut", "tr"):
        resolved = shutil.which(tool)
        assert resolved is not None
        (tools / tool).symlink_to(resolved)
    world.profile(f"export PATH={world.bin}:{tools}\n")

    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "codex-default", "cursor-default"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == (
            "signed-out", account_doctor.GH_CLI_NOT_FOUND)
    with contextlib.closing(connect(world.db)) as connection:
        held_rows = {(a, d): (src, reason) for a, d, _, src, reason in holds(connection)}
        flagged = {row[1]: str(row[3]) for row in attention_rows(connection)}
    for account, bot in (
        ("claude-default", "claude-bot"),
        ("claude-b", "claude-bot"),
        ("codex-default", "codex-bot"),
        ("cursor-default", "cursor-bot"),
    ):
        assert held_rows[(account, "pc")] == ("doctor", account_doctor.GH_CLI_NOT_FOUND)
        assert f"install gh for {bot} on pc" in flagged[f"{account}@pc"]


def test_doctor_detects_missing_and_invalid_gh_auth_on_cli_without_json(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("lib.self_deploy.own_repo", lambda *_: "owner/factory")
    canary = "legacy-gh-stderr-canary-4d91"
    legacy_gh = world.bin / "gh"
    legacy_gh.write_text(
        f"""#!/bin/sh
for arg in "$@"; do
  if [ "$arg" = "--json" ]; then
    printf 'unknown flag: --json\\n' >&2
    exit 1
  fi
  if [ "$arg" = "--help" ]; then
    printf 'FLAGS\\n  -a, --active\\n  -h, --hostname string\\n'
    exit 0
  fi
done
bot=${{ORCH_JOB_BOT:-default}}
case "$bot" in
  claude-bot)
    printf 'You are not logged into any GitHub hosts. To log in, run: gh auth login\\n{canary}\\n' >&2
    exit 1
    ;;
  codex-bot)
    printf 'github.com\\n  X Failed to log in to github.com account codex-bot (hosts.yml)\\n  - The token in hosts.yml is invalid.\\n{canary}\\n' >&2
    exit 1
    ;;
  *)
    printf 'github.com\\n  Logged in to github.com account cursor-bot\\n'
    exit 0
    ;;
esac
""",
        encoding="utf-8",
    )
    legacy_gh.chmod(0o755)

    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "codex-default"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == (
            "signed-out", account_doctor.GH_NOT_LOGGED_IN)
    assert rows[("cursor-default", "pc")].status == "ok"
    with contextlib.closing(connect(world.db)) as connection:
        held_rows = {(a, d): (src, reason) for a, d, _, src, reason in holds(connection)}
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        dump = "\n".join(connection.iterdump()).encode()
    for account in ("claude-default", "claude-b", "codex-default"):
        assert held_rows[(account, "pc")] == ("doctor", account_doctor.GH_NOT_LOGGED_IN)
    assert ("cursor-default", "pc") not in held_rows
    printed = capsys.readouterr()
    for data in (dump, world.db.read_bytes(), printed.out.encode(), printed.err.encode()):
        assert canary.encode() not in data


def test_doctor_detects_missing_gh_auth_with_installed_gh_binary(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from conftest import unguarded_env

    real_gh = shutil.which("gh", path=unguarded_env().get("PATH") or os.environ.get("PATH", ""))
    if real_gh is None:
        pytest.skip("gh CLI not installed on test host")
    monkeypatch.setattr("lib.self_deploy.own_repo", lambda *_: "owner/factory")
    empty_config = tmp_path / "empty-gh-config"
    empty_config.mkdir()
    (world.bin / "gh").unlink()
    (world.bin / "gh").symlink_to(real_gh)
    world.profile(f"export GH_CONFIG_DIR={shlex.quote(str(empty_config))}\n")

    assert world.doctor() == 0
    rows = world.rows()
    for account in ("claude-default", "claude-b", "codex-default", "cursor-default"):
        assert (rows[(account, "pc")].status, rows[(account, "pc")].detail) == (
            "signed-out", account_doctor.GH_NOT_LOGGED_IN)
    with contextlib.closing(connect(world.db)) as connection:
        held_rows = {(a, d): reason for a, d, _, _, reason in holds(connection)}
    assert held_rows[("claude-default", "pc")] == account_doctor.GH_NOT_LOGGED_IN


@pytest.mark.parametrize("inconclusive", [
    (0, "timeout"),
    (0, "unclear"),
    (1, "error"),
    None,
], ids=["timeout", "unclear", "nonzero", "missing-frame"])
def test_gh_hold_survives_inconclusive_probe_until_definite_success(
    tmp_path: Path, inconclusive: tuple[int, str] | None
) -> None:
    from lib.device_pool import account_loads

    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "error"))
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    assert len(holds(connection)) == 2
    assert len(attention_rows(connection)) == 2
    assert account_loads(connection, config, NOW).signed_in_on(config, "pc", "claude") == []

    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=inconclusive)
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
        ("claude-default", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
    ]
    assert {row[1] for row in attention_rows(connection)} == {"claude-default@pc", "claude-b@pc"}
    assert account_loads(connection, config, NOW + 120).signed_in_on(config, "pc", "claude") == []
    assert drops(connection) == [("claude-b", "pc", NOW, 0), ("claude-default", "pc", NOW, 0)]

    account_doctor.run(connection, config, DoctorTransport(), NOW + 240, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []
    assert account_loads(connection, config, NOW + 240).signed_in_on(config, "pc", "claude") == [
        "claude-default", "claude-b"]


def test_gh_hold_survives_repo_none_pass_while_harness_hold_lifts_on_gh_timeout(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "error"))
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
    account_doctor.run(connection, config, DoctorTransport(), NOW + 120, None)
    assert len(holds(connection)) == 2

    harness_db = connect(tmp_path / "harness.db")
    sign_out_claude_b(transport)
    account_doctor.run(harness_db, config, transport, NOW, "Owner/Factory")
    assert holds(harness_db) == [("claude-b", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    timeout_transport = DoctorTransport()
    timeout_transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "timeout"))
    account_doctor.run(harness_db, config, timeout_transport, NOW + 120, "Owner/Factory")
    assert holds(harness_db) == []


def test_slow_gh_probe_does_not_erase_completed_harness_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.remote import SshTransport

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".bash_profile").write_text(f"export PATH={shlex.quote(str(fake_bin))}:$PATH\n", encoding="utf-8")
    fake_codex = fake_bin / "codex"
    fake_codex.write_text("#!/bin/sh\nprintf 'Not logged in\\n'\nexit 1\n", encoding="utf-8")
    fake_codex.chmod(0o755)
    fake_gh = fake_bin / "gh"
    fake_gh.write_text("#!/bin/sh\nsleep 2\nprintf 'success\\n'\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    fake_ssh = tmp_path / "fake-ssh"
    fake_ssh.write_text(
        f"#!/bin/sh\nexport HOME={shlex.quote(str(fake_home))}\n"
        'for last in "$@"; do :; done\n'
        'exec /bin/sh -c "$last"\n',
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    monkeypatch.setattr(account_doctor, "SSH_BINARY", str(fake_ssh))
    monkeypatch.setattr(account_doctor, "PROBE_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setenv("ORCH_SSH_MUX", "off")
    config = poller_config(tmp_path)
    device = config.device("pc")
    assert device is not None
    transport = SshTransport()

    without_repo = account_doctor.judge(account_doctor.probe(transport, config, device, "codex", repo=None), NOW)
    with_repo = account_doctor.judge(account_doctor.probe(transport, config, device, "codex", repo="owner/repo"), NOW)
    assert [(r.status, r.detail) for r in without_repo] == [("signed-out", account_doctor.NOT_LOGGED_IN)]
    assert [(r.status, r.detail) for r in with_repo] == [("signed-out", account_doctor.NOT_LOGGED_IN)]

    connection = connect(tmp_path / "orch.db")
    probes = account_doctor.probe(transport, config, device, "codex", repo="owner/repo")
    rows = account_doctor.judge(probes, NOW)
    account_doctor.write(connection, rows, config, "owner/repo", NOW,
                         gh={(p.account, p.device): p.gh for p in probes})
    assert holds(connection) == [("codex-default", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]


@pytest.mark.parametrize("frames, expected_default_status, expected_default_detail", [
    (
        ((0, 0, claude_reply()), (1, 0, claude_reply())),
        "mismatch",
        "same sign-in as account claude-b",
    ),
    (
        ((0, 0, b"not json"), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B))),
        "signed-out",
        account_doctor.NOT_UNDERSTOOD,
    ),
], ids=["shared-identity-mismatch", "unrecognized-default-status"])
def test_definite_gh_failure_holds_default_account_even_when_another_diagnostic_takes_precedence(
    tmp_path: Path,
    frames: tuple[tuple[int, int, bytes], ...],
    expected_default_status: str,
    expected_default_detail: str,
) -> None:
    from lib.device_pool import DevicePool
    from lib.queue import JobRequest

    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(*frames, gh=(0, "error"))
    with contextlib.closing(queue.connect()) as connection:
        rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
        by_pair = {(row.account, row.device): row for row in rows}
        assert (by_pair[("claude-default", "pc")].status, by_pair[("claude-default", "pc")].detail) == (
            expected_default_status, expected_default_detail)
        assert holds(connection) == [
            ("claude-b", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
            ("claude-default", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
        ]

    queue.enqueue(
        JobRequest(
            repo="Owner/Factory",
            ticket_id="1",
            action="build",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=600,
        ),
        dedupe_key="c-1",
    )
    pool = DevicePool(queue, config)
    assert pool.claim("claude") is None


@pytest.mark.parametrize("gh_frame, detail, expected_command, expected_step", [
    ((0, "error"), account_doctor.GH_NOT_LOGGED_IN, account_doctor.gh_login_command(), "gh auth login"),
    ((127, "unclear"), account_doctor.GH_CLI_NOT_FOUND, None, "install gh for claude-bot on pc"),
], ids=["gh-auth-error", "gh-cli-not-found"])
def test_gh_hold_survives_transient_harness_signout_and_inconclusive_gh_probe(
    tmp_path: Path,
    gh_frame: tuple[int, str],
    detail: str,
    expected_command: str | None,
    expected_step: str,
) -> None:
    from lib import dashboard_accounts
    from lib.device_pool import account_loads

    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    signed_in = ((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=gh_frame)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")

    transport.replies["pc-claude-bot"] = framed(
        (0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "timeout"))
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "timeout"))
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")

    assert account_loads(connection, config, NOW + 240).signed_in_on(config, "pc", "claude") == []
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "doctor", detail),
        ("claude-default", "pc", NOW, "doctor", detail),
    ]
    flagged = {row[1]: str(row[3]) for row in attention_rows(connection)}
    assert set(flagged) == {"claude-default@pc", "claude-b@pc"}
    for pair in ("claude-default@pc", "claude-b@pc"):
        assert expected_step in flagged[pair]
        assert flagged[pair].endswith(f"; {detail}")
    cards = {card["id"]: card for card in dashboard_accounts.read_accounts(connection, NOW + 240, config)}
    for account in ("claude-default", "claude-b"):
        (pc,) = [entry for entry in cards[account]["signed_in_on"] if entry["device"] == "pc"]
        assert (pc["status"], pc["command"]) == ("signed-out", expected_command)

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "success"))
    account_doctor.run(connection, config, transport, NOW + 360, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []
    assert account_loads(connection, config, NOW + 360).signed_in_on(config, "pc", "claude") == [
        "claude-default", "claude-b"]


@pytest.mark.parametrize("gh_frame, detail", [
    ((0, "error"), account_doctor.GH_NOT_LOGGED_IN),
    ((127, "unclear"), account_doctor.GH_CLI_NOT_FOUND),
], ids=["gh-auth-error", "gh-cli-not-found"])
def test_simultaneous_harness_and_gh_failure_keeps_gh_hold_after_harness_recovers(
    tmp_path: Path, gh_frame: tuple[int, str], detail: str
) -> None:
    from lib.device_pool import account_loads

    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    signed_in = ((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))

    transport.replies["pc-claude-bot"] = framed(
        (0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=gh_frame)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "timeout"))
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "doctor", detail),
        ("claude-default", "pc", NOW, "doctor", detail),
    ]
    assert account_loads(connection, config, NOW + 120).signed_in_on(config, "pc", "claude") == []

    account_doctor.run(connection, config, DoctorTransport(), NOW + 180, None)
    assert holds(connection) == [
        ("claude-b", "pc", NOW, "doctor", detail),
        ("claude-default", "pc", NOW, "doctor", detail),
    ]
    assert account_loads(connection, config, NOW + 180).signed_in_on(config, "pc", "claude") == []

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "success"))
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert holds(connection) == []
    assert account_loads(connection, config, NOW + 240).signed_in_on(config, "pc", "claude") == [
        "claude-default", "claude-b"]


def test_simultaneous_harness_and_gh_failure_clears_completely_after_gh_then_harness_recover(
    tmp_path: Path,
) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    signed_in = ((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))

    transport.replies["pc-claude-bot"] = framed(
        (0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "error"))
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory")

    transport.replies["pc-claude-bot"] = framed(
        (0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "success"))
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert holds(connection) == [("claude-default", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "timeout"))
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert holds(connection) == []


def test_runtime_hold_interleaved_with_gh_hold_keeps_both_tracks_independent(tmp_path: Path) -> None:
    from lib.device_pool import account_loads

    config = poller_config(tmp_path)
    signed_in = ((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))

    conn_a = connect(tmp_path / "a.db")
    transport_a = DoctorTransport()
    transport_a.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "error"))
    account_doctor.run(conn_a, config, transport_a, NOW, "Owner/Factory")
    account_doctor.hold(conn_a, "claude-default", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW + 60)
    transport_a.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "timeout"))
    account_doctor.run(conn_a, config, transport_a, NOW + 120, "Owner/Factory")
    assert holds(conn_a) == [
        ("claude-b", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
        ("claude-default", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN),
    ]
    assert account_loads(conn_a, config, NOW + 120).signed_in_on(config, "pc", "claude") == []

    conn_b = connect(tmp_path / "b.db")
    transport_b = DoctorTransport()
    transport_b.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "error"))
    account_doctor.run(conn_b, config, transport_b, NOW, "Owner/Factory")
    account_doctor.hold(conn_b, "claude-default", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW + 60)
    transport_b.replies["pc-claude-bot"] = framed(
        (0, 0, b"not json"), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "success"))
    account_doctor.run(conn_b, config, transport_b, NOW + 120, "Owner/Factory")
    assert holds(conn_b) == [("claude-default", "pc", NOW, "runtime", account_doctor.AUTHENTICATION_FAILED)]

    db_c = tmp_path / "c.db"
    conn_c = connect(db_c)
    transport_c = DoctorTransport()
    transport_c.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "error"))
    account_doctor.run(conn_c, config, transport_c, NOW, "Owner/Factory")
    account_doctor.run(conn_c, config, HoldDuringProbe(db_c, NOW + 120), NOW + 120, "Owner/Factory")
    assert holds(conn_c) == [("claude-b", "pc", NOW, "runtime", account_doctor.AUTHENTICATION_FAILED)]
    account_doctor.run(conn_c, config, DoctorTransport(), NOW + 240, "Owner/Factory")
    assert holds(conn_c) == []


@pytest.mark.parametrize("opened", [connect, sqlite3.connect], ids=["autocommit", "default-isolation"])
def test_pre_migration_six_column_signin_holds_migrates_and_preserves_tracks(
    tmp_path: Path, opened: Callable[[Path], sqlite3.Connection]
) -> None:
    db = tmp_path / "legacy.db"
    config = poller_config(tmp_path)
    with contextlib.closing(opened(db)) as connection:
        connection.execute(
            f"CREATE TABLE {account_doctor.HOLDS} ("
            "account TEXT NOT NULL, device TEXT NOT NULL, since REAL NOT NULL, seen REAL NOT NULL, "
            "source TEXT NOT NULL CHECK (source IN ('preflight','runtime','doctor')), "
            "reason TEXT NOT NULL, PRIMARY KEY (account, device))"
        )
        connection.execute(
            f"INSERT INTO {account_doctor.HOLDS} (account, device, since, seen, source, reason) VALUES "
            "('claude-default', 'pc', ?, ?, 'doctor', ?), ('claude-b', 'pc', ?, ?, 'preflight', ?)",
            (NOW, NOW, account_doctor.GH_NOT_LOGGED_IN, NOW, NOW, account_doctor.NOT_LOGGED_IN),
        )
        if connection.in_transaction:
            connection.commit()

        transport = DoctorTransport()
        transport.replies["pc-claude-bot"] = framed(
            (0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "timeout"))
        account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")

        transport.replies["pc-claude-bot"] = framed(
            (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "timeout"))
        account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
        assert holds(connection) == [("claude-default", "pc", NOW, "doctor", account_doctor.GH_NOT_LOGGED_IN)]


def _local_probe_setup(tmp_path: Path) -> tuple[MachinesConfig, Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    path = tmp_path / "local.yml"
    path.write_text(MISSING_CLI_MACHINES.replace("HOME", str(home)), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(claude_reply().decode())}\n", encoding="utf-8")
    claude.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("sh", "env", "cat", "cut", "tr"):
        resolved = shutil.which(tool)
        assert resolved is not None
        (tools / tool).symlink_to(resolved)
    return config_of(path), bin_dir, tools


@pytest.mark.parametrize("stdout, expected", [
    ("success\n", account_doctor.GH_OK),
    ("none\n", account_doctor.GH_NOT_LOGGED_IN),
    ("error\n", account_doctor.GH_NOT_LOGGED_IN),
    ("timeout\n", account_doctor.GH_INCONCLUSIVE),
    ("gh-local-canary-secret-11\n", account_doctor.GH_INCONCLUSIVE),
], ids=["success", "none", "error", "timeout", "unexpected-canary"])
def test_probe_local_classifies_gh_output_without_leaking_canaries(
    tmp_path: Path, stdout: str, expected: str
) -> None:
    config, bin_dir, tools = _local_probe_setup(tmp_path)
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\nprintf '%s' {shlex.quote(stdout)}\n", encoding="utf-8")
    gh.chmod(0o755)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{bin_dir}:{tools}"}

    reading = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")

    assert reading.gh == expected
    assert "gh-local-canary-secret-11" not in reading.gh
    assert "gh-local-canary-secret-11" not in repr(reading)


def test_probe_local_handles_missing_gh_and_unprobed_repo(tmp_path: Path) -> None:
    config, bin_dir, tools = _local_probe_setup(tmp_path)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{bin_dir}:{tools}"}

    missing = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")
    assert missing.gh == account_doctor.GH_CLI_NOT_FOUND

    unprobed = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo=None)
    assert unprobed.gh == account_doctor.GH_UNPROBED


@pytest.mark.parametrize("legacy_out, code, expected", [
    ("You are not logged into any GitHub hosts. To log in, run: gh auth login\n", 1, account_doctor.GH_NOT_LOGGED_IN),
    ("You are not logged into any accounts on github.com\n", 1, account_doctor.GH_NOT_LOGGED_IN),
    ("Failed to log in to github.com account claude-bot\n", 1, account_doctor.GH_NOT_LOGGED_IN),
    ("The token in hosts.yml is invalid.\n", 1, account_doctor.GH_NOT_LOGGED_IN),
    ("Logged in to github.com account claude-bot\n", 0, account_doctor.GH_OK),
], ids=["no-hosts", "no-accounts", "failed-login", "invalid-token", "logged-in"])
def test_probe_local_legacy_gh_without_json(tmp_path: Path, legacy_out: str, code: int, expected: str) -> None:
    config, bin_dir, tools = _local_probe_setup(tmp_path)
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "--json" ]; then printf \'unknown flag: --json\\n\' >&2; exit 1; fi\n'
        '  if [ "$arg" = "--help" ]; then printf \'FLAGS\\n  --active\\n  --hostname string\\n\'; exit 0; fi\n'
        "done\n"
        f"printf '%s' {shlex.quote(legacy_out)} >&2\n"
        f"exit {code}\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{bin_dir}:{tools}"}

    reading = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")
    assert reading.gh == expected


def test_probe_local_gh_strips_token_vars_and_passes_bot_and_repo(tmp_path: Path) -> None:
    config, bin_dir, tools = _local_probe_setup(tmp_path)
    log = tmp_path / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f"printf '%s|%s|%s\\n' \"${{ORCH_JOB_BOT:-}}\" \"${{GH_REPO:-}}\" "
        f"\"$(env | cut -d= -f1 | tr '\\n' ' ')\" >> {shlex.quote(str(log))}\n"
        "printf 'success\\n'\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{tools}",
        **{name: f"ghp_planted_{name.lower()}" for name in github_app_token.TOKEN_VARIABLES},
    }

    reading = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")
    assert reading.gh == account_doctor.GH_OK
    bot, repo, names = log.read_text(encoding="utf-8").strip().split("|", 2)
    assert (bot, repo) == ("claude-bot", "owner/repo")
    assert not set(names.split()) & set(github_app_token.TOKEN_VARIABLES)


def test_preflight_gh_hold_survives_inconclusive_and_unprobed_passes_and_clears_on_success(tmp_path: Path) -> None:
    from lib.device_pool import account_loads

    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    signed_in = ((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    account_doctor.hold(connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW)

    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "timeout"))
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]
    assert account_loads(connection, config, NOW + 120).signed_in_on(config, "pc", "claude") == ["claude-b"]

    account_doctor.run(connection, config, DoctorTransport(), NOW + 180, None)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]
    assert account_loads(connection, config, NOW + 180).signed_in_on(config, "pc", "claude") == ["claude-b"]

    transport.replies["pc-claude-bot"] = framed(*signed_in, gh=(0, "success"))
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert holds(connection) == []
    assert account_loads(connection, config, NOW + 240).signed_in_on(config, "pc", "claude") == [
        "claude-default", "claude-b"]


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(["claude", "auth", "status"], 1),
    PermissionError("permission denied"),
], ids=["timeout", "oserror"])
def test_probe_local_runs_gh_check_when_harness_status_times_out_or_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    config, bin_dir, tools = _local_probe_setup(tmp_path)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nprintf 'none\\n'\n", encoding="utf-8")
    gh.chmod(0o755)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{bin_dir}:{tools}"}
    real_run = subprocess.run

    def fail_harness(argv, *args, **kwargs):
        if argv and argv[0] == "claude":
            raise error
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(account_doctor.subprocess, "run", fail_harness)
    reading = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")
    assert reading.reached is False
    assert reading.detail == account_doctor.NO_REPLY
    assert reading.gh == account_doctor.GH_NOT_LOGGED_IN

    gh.unlink()
    missing = account_doctor._probe_local(config.device("box"), "claude", "claude-default", None, env, repo="owner/repo")
    assert missing.reached is False
    assert missing.detail == account_doctor.NO_REPLY
    assert missing.gh == account_doctor.GH_CLI_NOT_FOUND


def test_owner_scoped_gh_hold_clears_only_on_matching_owner_recovery(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    ok_rows = [
        sign_in("claude-default", "ok", ""),
        sign_in("claude-b", "ok", ""),
        sign_in("codex-default", "ok", ""),
    ]
    gh_ok = {(row.account, row.device): account_doctor.GH_OK for row in ok_rows}

    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/project"
    )
    account_doctor.write(connection, ok_rows, config, "Owner/Factory", NOW + 120, gh=gh_ok)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]

    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW + 130, repo="other/app"
    )
    account_doctor.write(connection, ok_rows, config, "Client/Another-Repo", NOW + 240, gh=gh_ok)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]

    account_doctor.write(connection, ok_rows, config, "other/app", NOW + 125, gh=gh_ok)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]

    account_doctor.write(connection, ok_rows, config, "Other/App", NOW + 360, gh=gh_ok)
    assert holds(connection) == []

    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_CLI_NOT_FOUND, NOW + 400, repo="client/project"
    )
    account_doctor.write(connection, ok_rows, config, "Owner/Factory", NOW + 520, gh=gh_ok)
    assert holds(connection) == []


def test_doctor_probes_held_cross_owner_repo_and_clears_once_fixed(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".bash_profile").write_text(f"export PATH={shlex.quote(str(fake_bin))}:$PATH\n", encoding="utf-8")
    (fake_bin / "claude").write_text(
        f"#!/bin/sh\nif [ \"${{CLAUDE_CONFIG_DIR:-}}\" = {shlex.quote(CLAUDE_B_HOME)} ]; then "
        f"printf '%s\\n' {shlex.quote(claude_reply(org=ORG_B, email=EMAIL_B).decode())}; "
        f"else printf '%s\\n' {shlex.quote(claude_reply().decode())}; fi\n",
        encoding="utf-8",
    )
    (fake_bin / "claude").chmod(0o755)
    (fake_bin / "codex").write_text("#!/bin/sh\nprintf 'Logged in using ChatGPT\\n'\n", encoding="utf-8")
    (fake_bin / "codex").chmod(0o755)
    client_flag = tmp_path / "client-state"
    client_flag.write_text("none", encoding="utf-8")
    (fake_bin / "gh").write_text(
        "#!/bin/sh\n"
        'case "${GH_REPO:-}" in\n'
        f'  client/*) cat {shlex.quote(str(client_flag))}; printf "\\n" ;;\n'
        '  *) printf "success\\n" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (fake_bin / "gh").chmod(0o755)

    class LocalShellTransport:
        def run(self, argv: Sequence[str], *, timeout: float) -> int:
            return 0

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            done = subprocess.run(
                ["/bin/sh", "-c", argv[-1]],
                env={"HOME": str(fake_home), "PATH": f"{fake_bin}:/usr/bin:/bin"},
                input=input,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            return Exchanged(done.returncode, done.stdout, done.stderr.decode())

    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    transport = LocalShellTransport()

    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/project"
    )
    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
    held_pairs = {(account, device, source, reason) for account, device, _, source, reason in holds(connection)}
    assert ("claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN) in held_pairs

    client_flag.write_text("success", encoding="utf-8")
    account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_combined_hold_stores_both_tracks_and_survives_single_track_recovery(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    ok_rows = [
        sign_in("claude-default", "ok", ""),
        sign_in("claude-b", "ok", ""),
        sign_in("codex-default", "ok", ""),
    ]
    gh_ok = {(row.account, row.device): account_doctor.GH_OK for row in ok_rows}
    gh_timeout = {(row.account, row.device): account_doctor.GH_INCONCLUSIVE for row in ok_rows}

    account_doctor.hold(
        connection,
        "claude-default",
        "pc",
        "preflight",
        account_doctor.NOT_LOGGED_IN,
        NOW,
        repo="client/work",
        gh_reason=account_doctor.GH_NOT_LOGGED_IN,
    )
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.NOT_LOGGED_IN)]
    stored_state = account_doctor._hold_state(connection, "claude-default", "pc")
    assert stored_state is not None
    assert stored_state.harness == account_doctor._HarnessHold(NOW, "preflight", account_doctor.NOT_LOGGED_IN)
    assert stored_state.gh == account_doctor._GhHold(
        NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN, (("client", account_doctor._GhOwnerHold(NOW, "client/work")),)
    )

    account_doctor.write(connection, ok_rows, config, "Owner/Factory", NOW + 120, gh=gh_ok)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]

    account_doctor.write(connection, ok_rows, config, "client/work", NOW + 180, gh=gh_timeout)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_NOT_LOGGED_IN)]

    account_doctor.write(connection, ok_rows, config, "client/work", NOW + 240, gh=gh_ok)
    assert holds(connection) == []


def test_combined_hold_with_gh_cli_not_found_and_reverse_recovery_order(tmp_path: Path) -> None:
    connection = connect(tmp_path / "orch.db")
    config = poller_config(tmp_path)
    ok_rows = [
        sign_in("claude-default", "ok", ""),
        sign_in("claude-b", "ok", ""),
        sign_in("codex-default", "ok", ""),
    ]
    signed_out_rows = [
        sign_in("claude-default", "signed-out", account_doctor.NOT_LOGGED_IN),
        sign_in("claude-b", "ok", ""),
        sign_in("codex-default", "ok", ""),
    ]
    gh_ok = {(row.account, row.device): account_doctor.GH_OK for row in ok_rows}
    gh_timeout = {(row.account, row.device): account_doctor.GH_INCONCLUSIVE for row in ok_rows}

    account_doctor.hold(
        connection,
        "claude-default",
        "pc",
        "preflight",
        account_doctor.NOT_LOGGED_IN,
        NOW,
        repo="client/work",
        gh_reason=account_doctor.GH_CLI_NOT_FOUND,
    )
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.NOT_LOGGED_IN)]
    cli_state = account_doctor._hold_state(connection, "claude-default", "pc")
    assert cli_state is not None
    assert cli_state.gh == account_doctor._GhHold(NOW, "preflight", account_doctor.GH_CLI_NOT_FOUND, ())

    account_doctor.write(connection, ok_rows, config, "Owner/Factory", NOW + 120, gh=gh_timeout)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_CLI_NOT_FOUND)]

    account_doctor.write(connection, ok_rows, config, None, NOW + 180)
    assert holds(connection) == [("claude-default", "pc", NOW, "preflight", account_doctor.GH_CLI_NOT_FOUND)]

    account_doctor.write(connection, ok_rows, config, "Owner/Factory", NOW + 240, gh=gh_ok)
    assert holds(connection) == []

    account_doctor.hold(
        connection,
        "claude-default",
        "pc",
        "preflight",
        account_doctor.NOT_LOGGED_IN,
        NOW + 300,
        repo="client/work",
        gh_reason=account_doctor.GH_NOT_LOGGED_IN,
    )
    account_doctor.write(connection, signed_out_rows, config, "client/work", NOW + 360, gh=gh_ok)
    assert holds(connection) == [("claude-default", "pc", NOW + 300, "preflight", account_doctor.NOT_LOGGED_IN)]
    after_gh_recovery = account_doctor._hold_state(connection, "claude-default", "pc")
    assert after_gh_recovery is not None
    assert after_gh_recovery.harness is not None
    assert after_gh_recovery.gh is None

    account_doctor.write(connection, ok_rows, config, "client/work", NOW + 420, gh=gh_timeout)
    assert holds(connection) == []

    with pytest.raises(ValueError):
        account_doctor.hold(
            connection,
            "claude-default",
            "pc",
            "preflight",
            account_doctor.NOT_LOGGED_IN,
            NOW + 500,
            gh_reason=account_doctor.NOT_LOGGED_IN,
        )


ALL_HARNESS_MACHINES = """\
orch_host: pc
devices:
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot, cursor: cursor-bot, gemini: gemini-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""
GEMINI_OK = b"gemini-2.5-pro Gemini 2.5 Pro\nORCH-ACCOUNT-STDERR\n"
GEMINI_OUT = b"\nORCH-ACCOUNT-STDERR\n" + account_doctor.GEMINI_SIGNED_OUT.encode() + b"\n"

HEALTHY_HARNESS_REPLIES: dict[str, bytes] = {
    "claude": framed((0, 0, claude_reply())),
    "codex": framed((0, 0, b"Logged in using ChatGPT\n")),
    "cursor": framed((0, 0, CURSOR_SIGNED_IN)),
    "gemini": framed((0, 0, GEMINI_OK)),
}
SIGNED_OUT_HARNESS_REPLIES: dict[str, bytes] = {
    "claude": framed((0, 1, SIGNED_OUT_CLAUDE)),
    "codex": framed((0, 1, b"Not logged in\n")),
    "cursor": framed((0, 0, CURSOR_SIGNED_OUT)),
    "gemini": framed((0, 1, GEMINI_OUT)),
}
INCONCLUSIVE_HARNESS_REPLIES: dict[str, bytes] = {
    "claude": framed((0, 1, claude_reply())),
    "codex": framed((0, 0, b"unexpected output\n")),
    "cursor": framed((0, 1, CURSOR_ERROR)),
    "gemini": framed((0, 0, b"unexpected\nORCH-ACCOUNT-STDERR\n")),
}


class SequencedTransport:
    def __init__(self, sequences: dict[str, Sequence[bytes | Exchanged]]) -> None:
        self._lock = threading.Lock()
        self._sequences = {alias: list(items) for alias, items in sequences.items()}
        self.calls: dict[str, list[str]] = {alias: [] for alias in sequences}

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        alias = argv[-2]
        script = argv[-1]
        with self._lock:
            self.calls.setdefault(alias, []).append(script)
            seq = self._sequences[alias]
            reply = seq.pop(0) if len(seq) > 1 else seq[0]
        return reply if isinstance(reply, Exchanged) else Exchanged(0, reply, "")


def all_harness_config(tmp_path: Path, extra_devices: str = "", orch_host: str = "pc") -> MachinesConfig:
    path = tmp_path / "all-harnesses.yml"
    text = ALL_HARNESS_MACHINES.replace("orch_host: pc", f"orch_host: {orch_host}", 1) + extra_devices
    path.write_text(text, encoding="utf-8")
    return config_of(path)


def healthy_sequences(device: str = "pc") -> dict[str, list[bytes | Exchanged]]:
    return {f"{device}-{harness}-bot": [reply] for harness, reply in HEALTHY_HARNESS_REPLIES.items()}


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "gemini"])
@pytest.mark.parametrize("failures", [1, 2], ids=["recover-retry-1", "recover-retry-2"])
@pytest.mark.parametrize("kind", ["ssh-down", "inconclusive", "signed-out", "gh-timeout", "gh-error"])
def test_transient_probe_failure_recovers_with_backoff_without_holds_or_alerts(
    tmp_path: Path, harness: str, failures: int, kind: str
) -> None:
    config = all_harness_config(tmp_path)
    sequences = healthy_sequences()
    alias = f"pc-{harness}-bot"
    healthy = HEALTHY_HARNESS_REPLIES[harness]
    if kind == "ssh-down":
        blip: bytes | Exchanged = Exchanged(SSH_UNREACHABLE, b"", "Connection refused")
    elif kind == "inconclusive":
        blip = INCONCLUSIVE_HARNESS_REPLIES[harness]
    elif kind == "signed-out":
        blip = SIGNED_OUT_HARNESS_REPLIES[harness]
    elif kind == "gh-timeout":
        blip = healthy.replace(b"ORCH-GH 0 success\n", b"ORCH-GH 0 timeout\n")
    else:
        blip = healthy.replace(b"ORCH-GH 0 success\n", b"ORCH-GH 0 error\n")
    sequences[alias] = [blip] * failures + [healthy]
    transport = SequencedTransport(sequences)
    sleeps: list[float] = []
    connection = connect(tmp_path / "orch.db")

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert {(row.account, row.device): row.status for row in rows} == {
        (f"{name}-default", "pc"): "ok" for name in ("claude", "codex", "cursor", "gemini")
    }
    assert len(transport.calls[alias]) == failures + 1
    for other in ("claude", "codex", "cursor", "gemini"):
        if other != harness:
            assert len(transport.calls[f"pc-{other}-bot"]) == 1
    assert sleeps == list(account_doctor.RETRY_BACKOFF_SECONDS[:failures])
    assert holds(connection) == []
    assert drops(connection) == []
    assert attention_rows(connection) == []
    matrix = {(item.account, item.device): item for item in account_doctor.health_matrix(connection, config)}
    assert matrix[(f"{harness}-default", "pc")] == account_doctor.PairHealth(
        account=f"{harness}-default",
        device="pc",
        harness=harness,
        status="ok",
        harness_status="ok",
        gh_status=account_doctor.GH_OK,
        held=False,
        hold_reason=None,
        checked_at=NOW,
    )


def test_cross_owner_gh_blip_retries_and_clears_hold(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/app"
    )
    ok_claude = framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    transport = SequencedTransport({
        "pc-claude-bot": [
            ok_claude + b"ORCH-GH-OWNER client 0 timeout\n",
            ok_claude + b"ORCH-GH-OWNER client 0 success\n",
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"))],
    })
    sleeps: list[float] = []

    account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_healthy_and_non_transient_states_skip_retries(tmp_path: Path) -> None:
    extra = (
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 1\n"
        "    harnesses: {claude: claude-bot}\n"
        + PLACEHOLDER_MAC
    )
    config = all_harness_config(tmp_path, extra_devices=extra, orch_host="box")
    sequences = healthy_sequences()
    transport = SequencedTransport(sequences)
    sleeps: list[float] = []
    connection = connect(tmp_path / "orch.db")

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert sleeps == []
    assert all(len(calls) == 1 for calls in transport.calls.values())
    by_pair = {(row.account, row.device): row for row in rows}
    assert by_pair[("claude-default", "box")].status == "unreachable"
    assert by_pair[("claude-default", "mac")].status == "unreachable"

    deterministic = SequencedTransport({
        "pc-claude-bot": [framed((0, 0, claude_reply(method="oauth_token")), gh=(0, "success"))],
        "pc-codex-bot": [framed((0, 127, b""), gh=(0, "success"))],
        "pc-cursor-bot": [framed((0, 0, CURSOR_SIGNED_IN), gh=(127, "unclear"))],
        "pc-gemini-bot": [framed((0, 127, b""), gh=(0, "success"))],
    })
    sleeps_det: list[float] = []
    det_rows = account_doctor.run(connection, config, deterministic, NOW + 60, "Owner/Factory", sleep=sleeps_det.append)
    assert sleeps_det == []
    assert all(len(calls) == 1 for calls in deterministic.calls.values())
    det_by_pair = {(row.account, row.device): row for row in det_rows}
    assert det_by_pair[("claude-default", "pc")].detail == account_doctor.TOKEN_AUTH
    assert det_by_pair[("codex-default", "pc")].detail == account_doctor.CLI_NOT_FOUND
    assert det_by_pair[("cursor-default", "pc")].detail == account_doctor.GH_CLI_NOT_FOUND
    assert det_by_pair[("gemini-default", "pc")].detail == account_doctor.CLI_NOT_FOUND


def test_health_matrix_is_readonly_across_empty_legacy_and_dual_track_databases(tmp_path: Path) -> None:
    config = all_harness_config(tmp_path)
    empty_path = tmp_path / "empty.db"
    sqlite3.connect(empty_path).close()
    with contextlib.closing(sqlite3.connect(f"file:{empty_path}?mode=ro", uri=True)) as ro:
        ro.execute("PRAGMA query_only = ON")
        matrix = account_doctor.health_matrix(ro, config)
        assert ro.execute("SELECT name FROM sqlite_master").fetchall() == []
    assert matrix == [
        account_doctor.PairHealth(f"{h}-default", "pc", h, None, None, account_doctor.GH_UNPROBED, False, None, None)
        for h in ("claude", "codex", "cursor", "gemini")
    ]

    legacy_path = tmp_path / "legacy-ro.db"
    with contextlib.closing(connect(legacy_path)) as rw:
        account_doctor.ensure_table(rw)
        rw.execute(
            f"INSERT INTO {account_doctor.TABLE} (account, device, status, checked_at, detail) VALUES "
            "('claude-default', 'pc', 'signed-out', ?, ?), "
            "('codex-default', 'pc', 'signed-out', ?, ?), "
            "('cursor-default', 'pc', 'ok', ?, ''), "
            "('gemini-default', 'pc', 'ok', ?, '')",
            (NOW, account_doctor.NOT_LOGGED_IN, NOW, account_doctor.GH_NOT_LOGGED_IN, NOW, NOW),
        )
        rw.execute(
            f"CREATE TABLE {account_doctor.HOLDS} ("
            "account TEXT NOT NULL, device TEXT NOT NULL, since REAL NOT NULL, seen REAL NOT NULL, "
            "source TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (account, device))"
        )
        rw.execute(
            f"INSERT INTO {account_doctor.HOLDS} VALUES "
            "('claude-default', 'pc', ?, ?, 'doctor', ?), "
            "('codex-default', 'pc', ?, ?, 'preflight', ?)",
            (NOW, NOW, account_doctor.NOT_LOGGED_IN, NOW, NOW, account_doctor.GH_NOT_LOGGED_IN),
        )
    with contextlib.closing(sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)) as ro:
        ro.execute("PRAGMA query_only = ON")
        legacy_matrix = {item.harness: item for item in account_doctor.health_matrix(ro, config)}
        columns = [row[1] for row in ro.execute(f"PRAGMA table_info({account_doctor.HOLDS})")]
    assert len(columns) == 6
    assert legacy_matrix["claude"] == account_doctor.PairHealth(
        "claude-default", "pc", "claude", "signed-out", "signed-out", account_doctor.GH_UNPROBED, True,
        account_doctor.NOT_LOGGED_IN, NOW,
    )
    assert legacy_matrix["codex"] == account_doctor.PairHealth(
        "codex-default", "pc", "codex", "signed-out", "ok", account_doctor.GH_NOT_LOGGED_IN, True,
        account_doctor.GH_NOT_LOGGED_IN, NOW,
    )
    assert legacy_matrix["cursor"] == account_doctor.PairHealth(
        "cursor-default", "pc", "cursor", "ok", "ok", account_doctor.GH_UNPROBED, False, None, NOW,
    )
    assert legacy_matrix["gemini"] == account_doctor.PairHealth(
        "gemini-default", "pc", "gemini", "ok", "ok", account_doctor.GH_UNPROBED, False, None, NOW,
    )

    dual_path = tmp_path / "dual.db"
    with contextlib.closing(connect(dual_path)) as rw:
        account_doctor.hold(
            rw, "claude-default", "pc", "preflight", account_doctor.NOT_LOGGED_IN, NOW,
            repo="owner/repo", gh_reason=account_doctor.GH_NOT_LOGGED_IN,
        )
        account_doctor.hold(rw, "codex-default", "pc", "doctor", account_doctor.GH_CLI_NOT_FOUND, NOW)
        account_doctor.hold(rw, "cursor-default", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW)
        ok_rows = [
            SignIn(f"{h}-default", "pc", "ok", "login", None, None, NOW + 60, "")
            for h in ("claude", "codex", "cursor", "gemini")
        ]
        account_doctor.write(
            rw, ok_rows, config, "owner/repo", NOW - 10,
            gh={(row.account, row.device): account_doctor.GH_INCONCLUSIVE for row in ok_rows},
        )
    with contextlib.closing(sqlite3.connect(f"file:{dual_path}?mode=ro", uri=True)) as ro:
        ro.execute("PRAGMA query_only = ON")
        dual_matrix = {item.harness: item for item in account_doctor.health_matrix(ro, config)}
    assert dual_matrix["claude"] == account_doctor.PairHealth(
        "claude-default", "pc", "claude", "signed-out", "signed-out", account_doctor.GH_NOT_LOGGED_IN, True,
        account_doctor.NOT_LOGGED_IN, NOW + 60,
    )
    assert dual_matrix["codex"] == account_doctor.PairHealth(
        "codex-default", "pc", "codex", "signed-out", "ok", account_doctor.GH_CLI_NOT_FOUND, True,
        account_doctor.GH_CLI_NOT_FOUND, NOW + 60,
    )
    assert dual_matrix["cursor"] == account_doctor.PairHealth(
        "cursor-default", "pc", "cursor", "signed-out", "signed-out", account_doctor.GH_INCONCLUSIVE, True,
        account_doctor.AUTHENTICATION_FAILED, NOW + 60,
    )
    assert dual_matrix["gemini"] == account_doctor.PairHealth(
        "gemini-default", "pc", "gemini", "ok", "ok", account_doctor.GH_INCONCLUSIVE, False, None, NOW + 60,
    )

    with contextlib.closing(connect(dual_path)) as rw:
        account_doctor.write(
            rw, ok_rows, config, "owner/repo", NOW + 120,
            gh={(row.account, row.device): account_doctor.GH_INCONCLUSIVE for row in ok_rows},
        )
        partial = {item.harness: item for item in account_doctor.health_matrix(rw, config)}
    assert partial["claude"] == account_doctor.PairHealth(
        "claude-default", "pc", "claude", "signed-out", "ok", account_doctor.GH_NOT_LOGGED_IN, True,
        account_doctor.GH_NOT_LOGGED_IN, NOW + 60,
    )
    assert partial["cursor"].held is False
    assert partial["cursor"].status == "ok"


def test_health_matrix_allowlists_adversarial_database_cells(tmp_path: Path) -> None:
    config = all_harness_config(tmp_path)
    db_path = tmp_path / "adversarial.db"
    with contextlib.closing(connect(db_path)) as rw:
        rw.execute(
            f"CREATE TABLE {account_doctor.TABLE} "
            "(account TEXT, device TEXT, status TEXT, checked_at TEXT, detail TEXT)"
        )
        rw.execute(
            f"INSERT INTO {account_doctor.TABLE} VALUES "
            "('claude-default', 'pc', ?, ?, ?), "
            "('codex-default', 'pc', 'signed-out', ?, ?)",
            (CANARY_TOKEN, CANARY_EMAIL, CANARY_EXTRA, NOW, CANARY_ORG),
        )
        rw.execute(
            f"CREATE TABLE {account_doctor.HOLDS} ("
            "account TEXT, device TEXT, since REAL, seen REAL, source TEXT, reason TEXT, "
            "harness_seen REAL, harness_source TEXT, harness_reason TEXT, "
            "gh_seen REAL, gh_source TEXT, gh_reason TEXT, gh_owners TEXT)"
        )
        rw.execute(
            f"INSERT INTO {account_doctor.HOLDS} VALUES "
            "('claude-default', 'pc', ?, ?, 'doctor', ?, ?, 'doctor', ?, ?, 'doctor', ?, NULL), "
            "('codex-default', 'pc', ?, ?, 'doctor', ?, NULL, NULL, NULL, NULL, NULL, NULL, NULL)",
            (NOW, NOW, CANARY_TOKEN, NOW, CANARY_EMAIL, NOW, CANARY_EXTRA, NOW, NOW, CANARY_ORG),
        )
        rw.execute(
            f"CREATE TABLE {account_doctor.GH_TABLE} (account TEXT, device TEXT, status TEXT)"
        )
        rw.execute(
            f"INSERT INTO {account_doctor.GH_TABLE} VALUES "
            "('codex-default', 'pc', ?), ('cursor-default', 'pc', ?)",
            (CANARY_TOKEN, CANARY_EXTRA),
        )
    with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as ro:
        ro.execute("PRAGMA query_only = ON")
        matrix = account_doctor.health_matrix(ro, config)

    serialized = repr(matrix)
    for canary in CANARIES:
        assert canary not in serialized
    by_harness = {item.harness: item for item in matrix}
    assert by_harness["claude"] == account_doctor.PairHealth(
        "claude-default", "pc", "claude", "signed-out", "signed-out", account_doctor.GH_NOT_LOGGED_IN, True,
        "signed-out", None,
    )
    assert by_harness["codex"] == account_doctor.PairHealth(
        "codex-default", "pc", "codex", "signed-out", "signed-out", account_doctor.GH_UNPROBED, True,
        "signed-out", NOW,
    )
    assert by_harness["cursor"].gh_status == account_doctor.GH_UNPROBED


def test_persistent_signout_fences_placement_dedupes_alert_and_recovers(tmp_path: Path) -> None:
    from lib import device_pool

    two_device_yml = """\
orch_host: pc
devices:
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: backup
    tailscale_name: backup.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: backup-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""
    machines = tmp_path / "two-device.yml"
    machines.write_text(two_device_yml, encoding="utf-8")
    config = config_of(machines)
    connection = connect(tmp_path / "orch.db")

    failing = SequencedTransport({
        "pc-claude-bot": [framed((0, 1, SIGNED_OUT_CLAUDE))],
        "backup-claude-bot": [framed((0, 0, claude_reply()))],
    })
    sleeps: list[float] = []
    account_doctor.run(connection, config, failing, NOW, "Owner/Factory", sleep=sleeps.append)

    assert len(failing.calls["pc-claude-bot"]) == 1 + account_doctor.PROBE_RETRIES
    assert len(failing.calls["backup-claude-bot"]) == 1
    assert sleeps == list(account_doctor.RETRY_BACKOFF_SECONDS)
    assert holds(connection) == [("claude-default", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    assert [(row[:3], row[4]) for row in attention_rows(connection)] == [
        (("owner/factory", "claude-default@pc", "account-signin"), NOW)
    ]

    loads = device_pool.account_loads(connection, config, NOW)
    chosen = device_pool.choose_pair(config, "claude", {}, device_pool.NOTHING_BLOCKED, loads)
    assert chosen is not None
    assert (chosen[0], chosen[1].name) == ("claude-default", "backup")

    sleeps_again: list[float] = []
    account_doctor.run(connection, config, failing, NOW + 120, "Owner/Factory", sleep=sleeps_again.append)
    assert sleeps_again == list(account_doctor.RETRY_BACKOFF_SECONDS)
    assert [(row[:3], row[4]) for row in attention_rows(connection)] == [
        (("owner/factory", "claude-default@pc", "account-signin"), NOW)
    ]

    recovered = SequencedTransport({
        "pc-claude-bot": [framed((0, 0, claude_reply()))],
        "backup-claude-bot": [framed((0, 0, claude_reply()))],
    })
    sleeps_ok: list[float] = []
    account_doctor.run(connection, config, recovered, NOW + 240, "Owner/Factory", sleep=sleeps_ok.append)

    assert sleeps_ok == []
    assert len(recovered.calls["pc-claude-bot"]) == 1
    assert holds(connection) == []
    assert drops(connection) == []
    assert attention_rows(connection) == []
    loads_ok = device_pool.account_loads(connection, config, NOW + 240)
    chosen_ok = device_pool.choose_pair(config, "claude", {}, device_pool.NOTHING_BLOCKED, loads_ok)
    assert chosen_ok is not None
    assert (chosen_ok[0], chosen_ok[1].name) == ("claude-default", "pc")
    matrix = {item.device: item for item in account_doctor.health_matrix(connection, config)}
    assert matrix["pc"] == account_doctor.PairHealth(
        "claude-default", "pc", "claude", "ok", "ok", account_doctor.GH_OK, False, None, NOW + 240
    )


def test_retries_never_expose_canaries_in_logs_matrix_or_database(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    every = " ".join(CANARIES)
    config = all_harness_config(tmp_path)
    transport = SequencedTransport({
        "pc-claude-bot": [
            framed((0, 1, claude_reply(logged_in=False, method="none", email=CANARY_EMAIL, org=CANARY_ORG,
                                       oauthAccessToken=CANARY_TOKEN, extra=CANARY_EXTRA))),
            framed((0, 0, claude_reply(email=CANARY_EMAIL, org=CANARY_ORG, oauthAccessToken=CANARY_TOKEN))),
        ],
        "pc-codex-bot": [
            framed((0, 1, f"Not logged in {every}\n".encode())),
            framed((0, 1, f"Not logged in {every}\n".encode())),
            framed((0, 1, f"Not logged in {every}\n".encode())),
        ],
        "pc-cursor-bot": [
            framed((0, 1, cursor_canary(CURSOR_ERROR))),
            framed((0, 0, cursor_canary(CURSOR_SIGNED_IN))),
        ],
        "pc-gemini-bot": [
            framed((0, 1, f"{every}\nORCH-ACCOUNT-STDERR\n{account_doctor.GEMINI_SIGNED_OUT} {every}\n".encode())),
            framed((0, 0, GEMINI_OK + every.encode())),
        ],
    })
    db_path = tmp_path / "orch.db"
    connection = connect(db_path)
    sleeps: list[float] = []

    caplog.set_level(logging.DEBUG)
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)
    matrix = account_doctor.health_matrix(connection, config)
    wal_path = tmp_path / "orch.db-wal"
    wal_before = wal_path.read_bytes() if wal_path.exists() else b""
    surfaces = {
        "matrix": repr(matrix).encode(),
        "signins": repr(stored(connection)).encode(),
        "holds": repr(holds(connection)).encode(),
        "drops": repr(drops(connection)).encode(),
        "attention": repr(attention_rows(connection)).encode(),
        "logs": "\n".join(f"{r.getMessage()} {r.args!r}" for r in caplog.records).encode(),
        "wal": wal_before,
    }
    assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    connection.close()
    surfaces["orch.db"] = db_path.read_bytes()

    for name, payload in surfaces.items():
        for canary in CANARIES:
            assert canary.encode() not in payload, f"{canary} reached {name}"
    assert {(item.harness, item.status, item.held) for item in matrix} == {
        ("claude", "ok", False),
        ("codex", "signed-out", True),
        ("cursor", "ok", False),
        ("gemini", "ok", False),
    }


def test_health_matrix_reports_actual_independent_gh_verdicts(tmp_path: Path) -> None:
    config = all_harness_config(tmp_path)
    connection = connect(tmp_path / "orch.db")

    no_gh_transport = SequencedTransport({
        f"pc-{harness}-bot": [reply.replace(b"ORCH-GH 0 success\n", b"")]
        for harness, reply in HEALTHY_HARNESS_REPLIES.items()
    })
    sleeps: list[float] = []
    account_doctor.run(connection, config, no_gh_transport, NOW, None, sleep=sleeps.append)
    assert sleeps == []
    unprobed = {item.harness: item for item in account_doctor.health_matrix(connection, config)}
    for harness in ("claude", "codex", "cursor", "gemini"):
        assert (unprobed[harness].status, unprobed[harness].harness_status, unprobed[harness].gh_status) == (
            "ok", "ok", account_doctor.GH_UNPROBED,
        )

    inconclusive_transport = SequencedTransport({
        f"pc-{harness}-bot": [reply.replace(b"ORCH-GH 0 success\n", b"ORCH-GH 0 timeout\n")]
        for harness, reply in HEALTHY_HARNESS_REPLIES.items()
    })
    account_doctor.run(connection, config, inconclusive_transport, NOW + 60, "Owner/Factory", sleep=lambda _: None)
    inconclusive = {item.harness: item for item in account_doctor.health_matrix(connection, config)}
    for harness in ("claude", "codex", "cursor", "gemini"):
        assert (
            inconclusive[harness].status,
            inconclusive[harness].harness_status,
            inconclusive[harness].gh_status,
            inconclusive[harness].held,
        ) == ("ok", "ok", account_doctor.GH_INCONCLUSIVE, False)

    signed_out_transport = SequencedTransport({
        f"pc-{harness}-bot": [reply] for harness, reply in SIGNED_OUT_HARNESS_REPLIES.items()
    })
    account_doctor.run(connection, config, signed_out_transport, NOW + 120, "Owner/Factory", sleep=lambda _: None)
    signed_out = {item.harness: item for item in account_doctor.health_matrix(connection, config)}
    for harness in ("claude", "codex", "cursor", "gemini"):
        assert (signed_out[harness].status, signed_out[harness].harness_status, signed_out[harness].gh_status) == (
            "signed-out", "signed-out", account_doctor.GH_OK,
        )


def test_health_matrix_reports_independent_gh_for_non_ok_harness_states(tmp_path: Path) -> None:
    config = all_harness_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    transport = SequencedTransport({
        "pc-claude-bot": [framed((0, 0, claude_reply(method="oauth_token")), gh=(0, "success"))],
        "pc-codex-bot": [framed((0, 127, b""), gh=(0, "success"))],
        "pc-cursor-bot": [framed((0, 0, CURSOR_SIGNED_OUT), gh=(0, "timeout"))],
        "pc-gemini-bot": [framed((0, 127, b""), gh=(0, "success"))],
    })
    account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=lambda _: None)
    by_harness = {item.harness: item for item in account_doctor.health_matrix(connection, config)}
    assert (by_harness["claude"].harness_status, by_harness["claude"].gh_status) == ("signed-out", account_doctor.GH_OK)
    assert (by_harness["codex"].harness_status, by_harness["codex"].gh_status) == ("signed-out", account_doctor.GH_OK)
    assert (by_harness["cursor"].harness_status, by_harness["cursor"].gh_status) == (
        "signed-out", account_doctor.GH_INCONCLUSIVE,
    )
    assert (by_harness["gemini"].harness_status, by_harness["gemini"].gh_status) == ("signed-out", account_doctor.GH_OK)

    mismatch_db = connect(tmp_path / "mismatch.db")
    mismatch_config = poller_config(tmp_path)
    mismatch_transport = SequencedTransport({
        "pc-claude-bot": [framed((0, 0, claude_reply()), (1, 0, claude_reply()), gh=(0, "success"))],
        "pc-codex-bot": [framed((0, 1, b"Not logged in\n"), gh=(0, "timeout"))],
    })
    account_doctor.run(mismatch_db, mismatch_config, mismatch_transport, NOW, "Owner/Factory", sleep=lambda _: None)
    by_account = {item.account: item for item in account_doctor.health_matrix(mismatch_db, mismatch_config)}
    for account in ("claude-default", "claude-b"):
        assert (by_account[account].status, by_account[account].harness_status, by_account[account].gh_status) == (
            "mismatch", "mismatch", account_doctor.GH_OK,
        )
    assert (by_account["codex-default"].harness_status, by_account["codex-default"].gh_status) == (
        "signed-out", account_doctor.GH_INCONCLUSIVE,
    )


def test_retry_merges_settled_sibling_account_instead_of_overwriting_with_late_blip(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    a_ok = (0, 0, claude_reply())
    a_out = (0, 1, SIGNED_OUT_CLAUDE)
    b_ok = (1, 0, claude_reply(org=ORG_B, email=EMAIL_B))
    b_out = (1, 1, SIGNED_OUT_CLAUDE)
    transport = SequencedTransport({
        "pc-claude-bot": [
            framed(a_ok, b_out, gh=(0, "success")),
            framed(a_ok, b_out, gh=(0, "success")),
            framed(a_out, b_ok, gh=(0, "success")),
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"), gh=(0, "success"))],
    })
    sleeps: list[float] = []

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 3
    assert len(transport.calls["pc-codex-bot"]) == 1
    assert sleeps == [1.0, 2.0]
    assert {(row.account, row.device): row.status for row in rows} == {
        ("claude-default", "pc"): "ok",
        ("claude-b", "pc"): "ok",
        ("codex-default", "pc"): "ok",
    }
    assert holds(connection) == []
    assert drops(connection) == []
    assert attention_rows(connection) == []


def test_retry_stops_early_when_staggered_components_all_settle(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    transport = SequencedTransport({
        "pc-claude-bot": [
            framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "timeout")),
            framed((0, 1, SIGNED_OUT_CLAUDE), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "success")),
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"), gh=(0, "success"))],
    })
    sleeps: list[float] = []

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert {(row.account, row.device): row.status for row in rows} == {
        ("claude-default", "pc"): "ok",
        ("claude-b", "pc"): "ok",
        ("codex-default", "pc"): "ok",
    }
    assert holds(connection) == []
    assert drops(connection) == []
    assert attention_rows(connection) == []
    by_account = {item.account: item for item in account_doctor.health_matrix(connection, config)}
    assert by_account["claude-default"].gh_status == account_doctor.GH_OK
    assert by_account["claude-b"].gh_status == account_doctor.GH_OK


@pytest.mark.parametrize(
    "claude_replies",
    [
        [
            framed((0, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")),
            framed((0, 0, claude_reply()), gh=(0, "timeout")),
        ],
        [
            framed((0, 0, claude_reply()), gh=(0, "error")),
            framed((0, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")),
        ],
    ],
    ids=["harness-recovers-while-gh-blips", "gh-recovers-while-harness-blips"],
)
def test_retry_preserves_settled_harness_and_gh_independently_on_single_account(
    tmp_path: Path, claude_replies: list[bytes]
) -> None:
    config = all_harness_config(tmp_path)
    sequences = healthy_sequences()
    sequences["pc-claude-bot"] = claude_replies
    transport = SequencedTransport(sequences)
    sleeps: list[float] = []
    connection = connect(tmp_path / "orch.db")

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert {(row.account, row.device): row.status for row in rows} == {
        (f"{h}-default", "pc"): "ok" for h in ("claude", "codex", "cursor", "gemini")
    }
    assert holds(connection) == []
    assert drops(connection) == []
    assert attention_rows(connection) == []
    by_harness = {item.harness: item for item in account_doctor.health_matrix(connection, config)}
    assert by_harness["claude"].gh_status == account_doctor.GH_OK


def test_retry_holds_only_persistently_failing_sibling_when_healthy_sibling_blips_late(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    a_ok = (0, 0, claude_reply())
    a_out = (0, 1, SIGNED_OUT_CLAUDE)
    b_out = (1, 1, SIGNED_OUT_CLAUDE)
    transport = SequencedTransport({
        "pc-claude-bot": [
            framed(a_ok, b_out, gh=(0, "success")),
            framed(a_ok, b_out, gh=(0, "success")),
            framed(a_out, b_out, gh=(0, "success")),
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"), gh=(0, "success"))],
    })
    sleeps: list[float] = []

    rows = account_doctor.run(connection, config, transport, NOW, "Owner/Factory", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 3
    assert sleeps == [1.0, 2.0]
    assert {(row.account, row.device): row.status for row in rows} == {
        ("claude-default", "pc"): "ok",
        ("claude-b", "pc"): "signed-out",
        ("codex-default", "pc"): "ok",
    }
    assert holds(connection) == [("claude-b", "pc", NOW, "doctor", account_doctor.NOT_LOGGED_IN)]
    assert [row[1] for row in attention_rows(connection)] == ["claude-b@pc"]


def test_missing_extra_gh_owner_frame_after_ssh_timeout_retries_and_clears_hold(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/app"
    )
    ok_claude = framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    transport = SequencedTransport({
        "pc-claude-bot": [
            Exchanged(0, ok_claude, "", timed_out=True),
            ok_claude + b"ORCH-GH-OWNER client 0 success\n",
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"))],
    })
    sleeps: list[float] = []

    account_doctor.run(connection, config, transport, NOW + 120, "factory/app", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert holds(connection) == []
    assert attention_rows(connection) == []
    by_account = {item.account: item for item in account_doctor.health_matrix(connection, config)}
    assert by_account["claude-default"].gh_status == account_doctor.GH_OK


def test_truncated_reply_missing_extra_gh_owner_frame_retries_and_clears_hold(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/app"
    )
    ok_claude = framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    transport = SequencedTransport({
        "pc-claude-bot": [
            ok_claude,
            ok_claude + b"ORCH-GH-OWNER client 0 success\n",
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"))],
    })
    sleeps: list[float] = []

    account_doctor.run(connection, config, transport, NOW + 120, "factory/app", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_staggered_extra_gh_owner_recovery_merges_and_clears_both_holds(tmp_path: Path) -> None:
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")
    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW, repo="client/app"
    )
    account_doctor.hold(
        connection, "claude-default", "pc", "preflight", account_doctor.GH_NOT_LOGGED_IN, NOW + 1, repo="other/app"
    )
    ok_claude = framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    transport = SequencedTransport({
        "pc-claude-bot": [
            ok_claude + b"ORCH-GH-OWNER client 0 success\n",
            ok_claude + b"ORCH-GH-OWNER client 0 timeout\nORCH-GH-OWNER other 0 success\n",
        ],
        "pc-codex-bot": [framed((0, 0, b"Logged in using ChatGPT\n"))],
    })
    sleeps: list[float] = []

    account_doctor.run(connection, config, transport, NOW + 120, "factory/app", sleep=sleeps.append)

    assert len(transport.calls["pc-claude-bot"]) == 2
    assert sleeps == [1.0]
    assert holds(connection) == []
    assert attention_rows(connection) == []
    by_account = {item.account: item for item in account_doctor.health_matrix(connection, config)}
    assert by_account["claude-default"].gh_status == account_doctor.GH_OK


def test_stale_full_doctor_write_never_overwrites_newer_signin_reading(tmp_path: Path) -> None:
    """A slow fleet-wide doctor that started before a sign-in must not clobber the newer ok row."""
    config = poller_config(tmp_path)
    connection = connect(tmp_path / "orch.db")

    # T = NOW + 60: sign-in finishes and writes a fresh ok reading for claude-b@pc.
    fresh_rows = [
        SignIn("claude-default", "pc", "ok", "claude.ai", "max", "fp-default", NOW + 60, ""),
        SignIn("claude-b", "pc", "ok", "claude.ai", "max", "fp-b", NOW + 60, ""),
    ]
    account_doctor.write(
        connection,
        fresh_rows,
        config,
        "owner/factory",
        NOW + 60,
        gh={("claude-default", "pc"): account_doctor.GH_OK, ("claude-b", "pc"): account_doctor.GH_OK},
        scoped=True,
    )

    # T = NOW + 110: a slow fleet doctor that started probing at T = NOW finally writes its stale
    # signed-out reading for claude-b@pc alongside codex-default@pc (which has no newer row yet).
    stale_rows = [
        SignIn("claude-default", "pc", "ok", "claude.ai", "max", "fp-default", NOW, ""),
        SignIn("claude-b", "pc", "signed-out", None, None, None, NOW, account_doctor.NOT_LOGGED_IN),
        SignIn("codex-default", "pc", "ok", "chatgpt", None, None, NOW, ""),
    ]
    account_doctor.write(
        connection,
        stale_rows,
        config,
        "owner/factory",
        NOW,
        gh={
            ("claude-default", "pc"): account_doctor.GH_OK,
            ("claude-b", "pc"): account_doctor.GH_OK,
            ("codex-default", "pc"): account_doctor.GH_OK,
        },
    )

    rows = {
        (acct, dev): (status, checked_at, detail)
        for acct, dev, status, checked_at, detail in connection.execute(
            f"SELECT account, device, status, checked_at, detail FROM {account_doctor.TABLE}"
        )
    }
    assert rows[("claude-b", "pc")] == ("ok", NOW + 60, "")
    assert rows[("codex-default", "pc")] == ("ok", NOW, "")
    assert holds(connection) == []
    assert attention_rows(connection) == []


def test_scoped_run_probes_only_requested_device_and_harness(tmp_path: Path) -> None:
    """Scoped account_doctor.run only touches the target (device, harness) and keeps other rows."""
    path = tmp_path / "machines.yml"
    path.write_text(
        DOCTOR_MACHINES
        + PLACEHOLDER_MAC.replace("REPLACE_WITH_SSH_ALIAS", "mac-{bot}").replace(
            "REPLACE_WITH_HOME", "/Users/{bot}"
        ),
        encoding="utf-8",
    )
    config = config_of(path)
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    transport.replies["mac-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    account_doctor.run(connection, config, transport, NOW, "owner/factory")

    transport.exchanges.clear()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "success")
    )
    account_doctor.run(
        connection,
        config,
        transport,
        NOW + 60,
        "owner/factory",
        devices=("pc",),
        harnesses=("claude",),
    )

    assert transport.exchanges == ["pc-claude-bot"]
    rows = {
        (acct, dev): status
        for acct, dev, status in connection.execute(
            f"SELECT account, device, status FROM {account_doctor.TABLE}"
        )
    }
    assert rows[("claude-b", "pc")] == "ok"
    assert rows[("claude-b", "mac")] == "signed-out"
    assert rows[("codex-default", "pc")] == "ok"
    assert [(a, d) for a, d, *_ in holds(connection)] == [("claude-b", "mac")]


def _mac_config(tmp_path: Path, *, mac_enabled: bool) -> MachinesConfig:
    mac_block = PLACEHOLDER_MAC.replace("REPLACE_WITH_SSH_ALIAS", "mac-{bot}").replace(
        "REPLACE_WITH_HOME", "/Users/{bot}"
    )
    if not mac_enabled:
        mac_block = mac_block.replace("    slot_max: 1\n", "    slot_max: 1\n    enabled: false\n")
    path = tmp_path / f"machines-mac-{'on' if mac_enabled else 'off'}.yml"
    path.write_text(DOCTOR_MACHINES + mac_block, encoding="utf-8")
    return config_of(path)


def _gh_rows(connection: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        tuple(row)
        for row in connection.execute(
            f"SELECT account, device, status FROM {account_doctor.GH_TABLE} ORDER BY account, device"
        )
    ]


def test_disabled_device_is_skipped_in_unscoped_and_scoped_runs(tmp_path: Path) -> None:
    config = _mac_config(tmp_path, mac_enabled=False)
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    transport.replies["mac-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )

    unscoped_rows = account_doctor.run(connection, config, transport, NOW, "owner/factory", sleep=lambda _: None)
    assert "mac-claude-bot" not in transport.exchanges
    assert set(transport.exchanges) == {"pc-claude-bot", "pc-codex-bot"}
    assert all(row.device != "mac" for row in unscoped_rows)
    assert all(row[1] != "mac" for row in stored(connection))

    transport.exchanges.clear()
    scoped_disabled = account_doctor.run(
        connection, config, transport, NOW + 60, "owner/factory", devices=("mac",), sleep=lambda _: None
    )
    assert transport.exchanges == []
    assert scoped_disabled == []
    assert all(row[1] != "mac" for row in stored(connection))
    assert any(row[1] == "pc" for row in stored(connection))

    transport.exchanges.clear()
    scoped_mixed = account_doctor.run(
        connection, config, transport, NOW + 120, "owner/factory", devices=("mac", "pc"), sleep=lambda _: None
    )
    assert "mac-claude-bot" not in transport.exchanges
    assert set(transport.exchanges) == {"pc-claude-bot", "pc-codex-bot"}
    assert all(row.device != "mac" for row in scoped_mixed)
    assert all(row[1] != "mac" for row in stored(connection))


def test_flags_and_take_unannounced_exclude_disabled_devices(tmp_path: Path) -> None:
    enabled_config = _mac_config(tmp_path, mac_enabled=True)
    disabled_config = _mac_config(tmp_path, mac_enabled=False)
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    transport.replies["mac-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    rows = account_doctor.run(connection, enabled_config, transport, NOW, "owner/factory", sleep=lambda _: None)

    active_holds = account_doctor._holds(connection)
    flag_map = account_doctor.flags(rows, active_holds, disabled_config, "owner/factory")
    assert set(flag_map) == {("owner/factory", "claude-b@pc", account_doctor.REASON)}

    taken = account_doctor.take_unannounced(connection, disabled_config)
    assert [(item.account, item.device) for item in taken] == [("claude-b", "pc")]
    assert drops(connection) == [("claude-b", "mac", NOW, 0), ("claude-b", "pc", NOW, 1)]


def test_newly_disabled_device_clears_stale_rows_holds_drops_and_flags_on_unscoped_run(tmp_path: Path) -> None:
    enabled_config = _mac_config(tmp_path, mac_enabled=True)
    disabled_config = _mac_config(tmp_path, mac_enabled=False)
    connection = connect(tmp_path / "orch.db")
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    transport.replies["mac-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE), gh=(0, "success")
    )
    account_doctor.run(connection, enabled_config, transport, NOW, "owner/factory", sleep=lambda _: None)
    connection.execute(
        f"INSERT INTO {account_doctor.GH_TABLE} (account, device, status) VALUES (?, ?, ?)",
        ("claude-orphan", "mac", account_doctor.GH_NOT_LOGGED_IN),
    )

    assert any(row[1] == "mac" for row in stored(connection))
    assert any(device == "mac" for _, device, _ in _gh_rows(connection))
    assert any(device == "mac" for _, device, *_ in holds(connection))
    assert any(device == "mac" for _, device, *_ in drops(connection))
    assert ("owner/factory", "claude-b@mac", account_doctor.REASON) in [
        row[:3] for row in attention_rows(connection)
    ]

    transport.exchanges.clear()
    account_doctor.run(connection, disabled_config, transport, NOW + 60, "owner/factory", sleep=lambda _: None)

    assert "mac-claude-bot" not in transport.exchanges
    assert all(row[1] != "mac" for row in stored(connection))
    assert all(device != "mac" for _, device, _ in _gh_rows(connection))
    assert [(a, d) for a, d, *_ in holds(connection)] == [("claude-b", "pc")]
    assert [(a, d) for a, d, *_ in drops(connection)] == [("claude-b", "pc")]
    assert [row[:3] for row in attention_rows(connection)] == [
        ("owner/factory", "claude-b@pc", account_doctor.REASON)
    ]


def test_unscoped_write_clears_stale_disabled_device_state_including_orphan_gh(tmp_path: Path) -> None:
    enabled_config = _mac_config(tmp_path, mac_enabled=True)
    disabled_config = _mac_config(tmp_path, mac_enabled=False)
    connection = connect(tmp_path / "orch.db")

    seeded = [
        SignIn("claude-b", "pc", "signed-out", None, None, None, NOW, account_doctor.NOT_LOGGED_IN),
        SignIn("claude-b", "mac", "signed-out", None, None, None, NOW, account_doctor.NOT_LOGGED_IN),
    ]
    account_doctor.write(
        connection,
        seeded,
        enabled_config,
        "owner/factory",
        NOW,
        gh={("claude-b", "pc"): account_doctor.GH_OK, ("claude-b", "mac"): account_doctor.GH_OK},
    )
    connection.execute(
        f"INSERT INTO {account_doctor.GH_TABLE} (account, device, status) VALUES (?, ?, ?)",
        ("claude-orphan", "mac", account_doctor.GH_NOT_LOGGED_IN),
    )

    updated = [
        SignIn("claude-b", "pc", "signed-out", None, None, None, NOW + 60, account_doctor.NOT_LOGGED_IN),
    ]
    account_doctor.write(
        connection,
        updated,
        disabled_config,
        "owner/factory",
        NOW + 60,
        gh={("claude-b", "pc"): account_doctor.GH_OK},
    )

    assert [(row[0], row[1]) for row in stored(connection)] == [("claude-b", "pc")]
    assert _gh_rows(connection) == [("claude-b", "pc", account_doctor.GH_OK)]
    assert [(a, d) for a, d, *_ in holds(connection)] == [("claude-b", "pc")]
    assert [(a, d) for a, d, *_ in drops(connection)] == [("claude-b", "pc")]
    assert [row[:3] for row in attention_rows(connection)] == [
        ("owner/factory", "claude-b@pc", account_doctor.REASON)
    ]
