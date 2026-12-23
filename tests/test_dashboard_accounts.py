from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from lib import account_doctor, signin_broker, usage_readings, usage_record, usage_refresh
from lib.account_doctor import SignIn
from lib.dashboard import AUDIT_RESULTS, collect_snapshot
from lib.dashboard_accounts import attention_count, attention_pairs, needs_pair_attention, read_accounts
from lib.usage_readings import UNREAD, Freshness, Reading, StoredRow, freshness_by_pair
from tests.test_dashboard import add_job, make_db
from tests.test_remote_start import config_of
from tests.test_usage_readings import reply

NOW = 1_800_000_000.0
FIVE_HOUR_RESET = int(NOW) + 3600
SEVEN_DAY_RESET = int(NOW) + 86_400

EMAIL = "bot-one@example.com"
ORG = "4b0c6c5e-0000-4000-8000-00000000a001"
FINGERPRINT = "9f3e2a1b7c6d"
TOKEN = "sk-ant-oat01-Zq7vW2xK9mP4rT8sY1uN6bH3cJ5dF0gL"
PLANTED = (EMAIL, ORG, FINGERPRINT, TOKEN)

MACHINES = """\
accounts:
  - {id: claude-b, harness: claude, signed_in_on: [pc, mac], max_jobs: 2, paused: true}
  - {id: ext-grok, harness: external}
devices:
  - name: box
    local: true
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot}
    home: /home/{bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: mac
    tailscale_name: mac.example.ts.net
    slot_max: 1
    harnesses: {claude: claude-bot}
    workdir_root: /Users/{bot}/work
    ssh_alias: mac-{bot}
    factory_root: /srv/factory
    home: /Users/{bot}
"""
CLAUDE_B_PC = "/home/claude-bot/.factory-accounts/claude-b"
CLAUDE_B_MAC = "/Users/claude-bot/.factory-accounts/claude-b"


def sign_in(account: str, device: str, status: str, detail: str = "", *, method: str | None = "claude.ai",
            subscription: str | None = "max", fingerprint: str | None = None) -> SignIn:
    return SignIn(account, device, status, method, subscription, fingerprint, NOW - 300, detail)


SIGN_INS = (
    sign_in("claude-default", "box", "ok", fingerprint="aaaaaaaaaaaa"),
    sign_in("claude-default", "pc", "ok", fingerprint="aaaaaaaaaaaa"),
    sign_in("claude-default", "mac", "unreachable", account_doctor.SSH_DOWN, method=None, subscription=None),
    sign_in("claude-b", "pc", "mismatch", "same sign-in as account claude-default", fingerprint="aaaaaaaaaaaa"),
    sign_in("claude-b", "mac", "signed-out", account_doctor.NOT_LOGGED_IN, method="none", subscription=None),
    sign_in("codex-default", "box", "ok", method="chatgpt", subscription=None),
)


def world(tmp_path: Path, sign_ins: tuple[SignIn, ...] = SIGN_INS) -> tuple[Path, Path]:
    db = tmp_path / "orch.db"
    queue = make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(MACHINES, encoding="utf-8")
    config = config_of(machines)
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        account_doctor.write(connection, sign_ins, config, None, NOW - 300)
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, harness TEXT NOT NULL, "
            "os_user TEXT NOT NULL, placed_at REAL NOT NULL, account TEXT)"
        )
        for job_id, ticket, action, recipient, device, account in (
            ("job-b-pc", "41", "build", "claude", "pc", "claude-b"),
            ("job-default-box", "42", "fix", "claude", "box", None),
            ("job-codex-pc", "43", "review", "codex", "pc", "codex-default"),
        ):
            add_job(connection, job_id, action=action, recipient=recipient, state="running", ticket_id=ticket)
            connection.execute("INSERT INTO device_slots VALUES (?, ?, ?, ?, ?, ?)",
                               (job_id, device, recipient, f"{recipient}-bot", NOW - 120, account))
        usage_readings.store(
            connection, harness="claude", bot="claude-bot", device="box", job_id="job-default-box",
            readings=[Reading("five_hour", 0.25, FIVE_HOUR_RESET, NOW - 60),
                      Reading("seven_day", 0.6, SEVEN_DAY_RESET, NOW - 60)],
        )
    del queue
    return db, machines


ULTRA_MACHINES = """\
accounts:
  - {id: cursor-ultra, harness: cursor, plan: ultra, label: "Cursor Ultra"}
devices:
  - name: box
    local: true
    slot_max: 2
    harnesses: {claude: claude-bot, cursor: {bot: cursor-bot, account: cursor-ultra}}
  - name: mac
    tailscale_name: mac.example.ts.net
    slot_max: 1
    harnesses: {cursor: {bot: cursor-bot, account: cursor-ultra}}
    workdir_root: /Users/{bot}/work
    ssh_alias: mac-{bot}
    factory_root: /srv/factory
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {cursor: {bot: cursor-bot, account: cursor-ultra}}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
"""
CURSOR_SIGN_INS = (
    sign_in("cursor-ultra", "box", "ok", method=None, subscription=None),
    sign_in("cursor-ultra", "mac", "signed-out", account_doctor.NOT_LOGGED_IN, method=None, subscription=None),
    sign_in("cursor-ultra", "pc", "unreachable", account_doctor.SSH_DOWN, method=None, subscription=None),
)


def cursor_world(tmp_path: Path, *, usage_tables: bool) -> tuple[Path, Path]:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(ULTRA_MACHINES, encoding="utf-8")
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        account_doctor.write(connection, CURSOR_SIGN_INS, config_of(machines), None, NOW - 300)
        if usage_tables:
            usage_readings.ensure_table(connection)
    return db, machines


def cursor_snapshot(tmp_path: Path, *, usage_tables: bool = False) -> dict:
    db, machines = cursor_world(tmp_path, usage_tables=usage_tables)
    return collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)


CURSOR_RESET = int(NOW) + 3 * 86_400


def record_cursor(db: Path, machines: Path, *, used: str = "0.01", window: str = "weekly",
                  observed_at: float = NOW - 60, resets_at: int = CURSOR_RESET) -> None:
    """What `orch usage record --account cursor-ultra` stores, clocked at NOW."""
    reading = usage_record.parse(config_of(machines), account="cursor-ultra", window=window, used=used,
                                 resets_at=str(resets_at), observed_at=str(observed_at), now=NOW)
    assert usage_record.store(db, reading)


def recorded_cursor_snapshot(tmp_path: Path, **kwargs: object) -> dict:
    db, machines = cursor_world(tmp_path, usage_tables=True)
    record_cursor(db, machines, **kwargs)
    return collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)


def stale_world(tmp_path: Path) -> tuple[Path, Path]:
    db, machines = world(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        usage_readings.store(
            connection, harness="claude", bot="claude-bot", device="pc", job_id="job-default-pc",
            readings=[Reading("five_hour", 0.1, FIVE_HOUR_RESET, NOW - 90_000)],
        )
    return db, machines


def empty_reply_world(tmp_path: Path) -> tuple[Path, Path]:
    db, machines = world(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        usage_readings.store(connection, harness="claude", bot="claude-bot", device="pc", job_id="j",
                             readings=[Reading("seven_day", 0.61, SEVEN_DAY_RESET, NOW - 120)])
        usage_readings.store(connection, harness="claude", bot="claude-bot", device="box", job_id="j",
                             readings=[usage_readings.missing("five_hour", NOW - 30),
                                       usage_readings.missing("seven_day", NOW - 30)])
    return db, machines


def half_reset_world(tmp_path: Path) -> tuple[Path, Path]:
    db, machines = world(tmp_path)
    limits = {"five_hour": {"utilization": 10, "resets_at": "2027-01-15T09:00:00+00:00"},
              "seven_day": {"utilization": 70}}
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        usage_readings.store(connection, harness="claude", bot="claude-bot", device="pc", job_id="j",
                             readings=[Reading("seven_day", 0.61, SEVEN_DAY_RESET, NOW - 120)])
        usage_readings.store(connection, harness="claude", bot="claude-bot", device="box", job_id="j",
                             readings=usage_readings.parse_get_usage(reply(limits), NOW - 30))
    return db, machines


def snapshot_accounts(tmp_path: Path, **kwargs: object) -> list[dict]:
    db, machines = world(tmp_path, **kwargs)
    return collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"]


def by_id(accounts: list[dict]) -> dict[str, dict]:
    return {account["id"]: account for account in accounts}


def test_accounts_list_every_account_with_its_settings_and_read_only_reason(tmp_path: Path) -> None:
    accounts = snapshot_accounts(tmp_path)
    assert [(a["id"], a["harness"], a["max_jobs"], a["paused"], a["read_only"]) for a in accounts] == [
        ("claude-default", "claude", None, False, "default"),
        ("codex-default", "codex", None, False, "default"),
        ("claude-b", "claude", 2, True, None),
        ("ext-grok", "external", None, False, "external"),
    ]
    assert by_id(accounts)["ext-grok"]["signed_in_on"] == []


def test_each_signed_in_device_carries_the_doctor_status_and_a_sign_in_command_when_not_ok(
    tmp_path: Path,
) -> None:
    accounts = by_id(snapshot_accounts(tmp_path))
    assert accounts["claude-b"]["signed_in_on"] == [
        {
            "device": "pc",
            "device_hash": hashlib.sha256(b"pc").hexdigest()[:16],
            "device_enabled": True,
            "primary": False,
            "status": "mismatch",
            "auth_method": "claude.ai",
            "subscription_type": "max",
            "checked_at": NOW - 300,
            "same_login_as": ["claude-default"],
            "command": f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={CLAUDE_B_PC} claude auth login",
            "login": "claude-bot",
            "reading": "no reading",
            "reading_age": None,
            "reading_reason": None,
            "held": False,
            "hold_reason": None,
            "gh_status": None,
            "signin_supported": True,
            "signin_flow": "paste_code",
            "signin_href": "accounts.html#signin=claude-b@pc",
            "diagnostic": {
                "source": "doctor",
                "updated_at": NOW - 300,
                "cli_version": None,
                "fingerprint_short": hashlib.sha256(b"aaaaaaaaaaaa").hexdigest()[:8],
                "gh_status": None,
                "detail": "same sign-in as account claude-default",
                "redacted_output": None,
            },
            "refreshed_at": None,
            "headroom_pct": None,
            "resets_at": None,
            "refresh_failure": None,
        },
        {
            "device": "mac",
            "device_hash": hashlib.sha256(b"mac").hexdigest()[:16],
            "device_enabled": True,
            "primary": False,
            "status": "signed-out",
            "auth_method": "none",
            "subscription_type": None,
            "checked_at": NOW - 300,
            "same_login_as": [],
            "command": f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={CLAUDE_B_MAC} claude auth login",
            "login": "claude-bot",
            "reading": "no reading",
            "reading_age": None,
            "reading_reason": None,
            "held": True,
            "hold_reason": account_doctor.NOT_LOGGED_IN,
            "gh_status": None,
            "signin_supported": True,
            "signin_flow": "paste_code",
            "signin_href": "accounts.html#signin=claude-b@mac",
            "diagnostic": {
                "source": "doctor",
                "updated_at": NOW - 300,
                "cli_version": None,
                "fingerprint_short": None,
                "gh_status": None,
                "detail": account_doctor.NOT_LOGGED_IN,
                "redacted_output": None,
            },
            "refreshed_at": None,
            "headroom_pct": None,
            "resets_at": None,
            "refresh_failure": None,
        },
    ]
    default = accounts["claude-default"]["signed_in_on"]
    assert [(d["device"], d["status"], d["command"]) for d in default] == [
        ("box", "ok", None),
        ("pc", "ok", None),
        ("mac", "unreachable", "env -u CLAUDE_CODE_OAUTH_TOKEN -u CLAUDE_CONFIG_DIR claude auth login"),
    ]
    codex = accounts["codex-default"]["signed_in_on"]
    assert [(d["device"], d["status"], d["auth_method"], d["command"]) for d in codex] == [
        ("box", "ok", "chatgpt", None),
        ("pc", None, None, "env -u CODEX_HOME codex login --device-auth"),
    ]


ENTRY_KEYS = [
    "device", "device_hash", "device_enabled", "primary", "status", "auth_method", "subscription_type",
    "checked_at", "same_login_as", "command",
    "login", "reading", "reading_age", "reading_reason",
    "held", "hold_reason", "gh_status", "signin_supported", "signin_flow", "signin_href", "diagnostic",
    "refreshed_at", "headroom_pct", "resets_at", "refresh_failure",
]
ACCOUNT_KEYS = [
    "id", "account_hash", "harness", "label", "plan", "auth_mode", "endpoint", "endpoint_scope",
    "placement", "shard_count", "recommended_devices", "not_tracked", "max_jobs", "paused", "read_only",
    "signed_in_on", "five_hour_used", "seven_day_used", "headroom", "floor", "running",
]


def test_an_expected_pair_carries_its_sign_in_state_and_reading_age(tmp_path: Path) -> None:
    accounts = by_id(snapshot_accounts(tmp_path))
    box = accounts["claude-default"]["signed_in_on"][0]
    assert (box["device"], box["status"], box["reading"], box["reading_age"]) == ("box", "ok", "ok", 60)
    assert all(list(entry) == ENTRY_KEYS for a in accounts.values() for entry in a["signed_in_on"])
    assert all(list(a) == ACCOUNT_KEYS for a in accounts.values())
    unrecorded = cursor_snapshot(tmp_path / "unrecorded")["accounts"]
    recorded = recorded_cursor_snapshot(tmp_path / "recorded")["accounts"]
    for cursor in (by_id(unrecorded)["cursor-ultra"], by_id(recorded)["cursor-ultra"]):
        assert [(d["reading"], d["reading_age"]) for d in cursor["signed_in_on"]] == [("no reading", None)] * 3


def test_a_pair_with_no_row_says_no_reading_and_an_old_one_says_stale(tmp_path: Path) -> None:
    db, machines = stale_world(tmp_path)
    accounts = by_id(collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"])
    default = accounts["claude-default"]
    assert [(d["device"], d["reading"], d["reading_age"]) for d in default["signed_in_on"]] == [
        ("box", "ok", 60), ("pc", "stale", 90_000), ("mac", "no reading", None)]
    assert (default["five_hour_used"], default["seven_day_used"]) == (0.25, 0.6)
    assert [(d["device"], d["reading"], d["reading_age"]) for d in accounts["claude-b"]["signed_in_on"]] == [
        ("pc", "no reading", None), ("mac", "no reading", None)]


def test_a_pair_whose_reply_had_no_numbers_says_why_while_the_other_device_keeps_its_number(
    tmp_path: Path,
) -> None:
    db, machines = empty_reply_world(tmp_path)
    default = by_id(collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"])[
        "claude-default"]
    assert [(d["device"], d["reading"], d["reading_age"], d["reading_reason"]) for d in default["signed_in_on"]] == [
        ("box", "no reading", 30, "get_usage replied without usable rate limits"),
        ("pc", "ok", 120, None),
        ("mac", "no reading", None, None)]
    assert default["seven_day_used"] == 0.61


def test_a_pair_with_one_window_unusable_says_which_beside_its_ok(tmp_path: Path) -> None:
    db, machines = half_reset_world(tmp_path)
    default = by_id(collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"])[
        "claude-default"]
    assert [(d["device"], d["reading"], d["reading_reason"]) for d in default["signed_in_on"]][0] == (
        "box", "ok", "get_usage replied without a usable seven_day limit")
    assert default["seven_day_used"] == 0.61


def test_each_account_carries_its_usage_floor_and_running_jobs(tmp_path: Path) -> None:
    accounts = by_id(snapshot_accounts(tmp_path))
    default = accounts["claude-default"]
    assert (default["five_hour_used"], default["seven_day_used"], default["headroom"], default["floor"]) == (
        0.25, 0.6, pytest.approx(0.4), 0.0,
    )
    assert all(account["floor"] == 0.0 for account in accounts.values())
    assert accounts["claude-b"]["five_hour_used"] is None
    assert accounts["claude-b"]["headroom"] is None
    assert default["running"] == [{"ticket": "42", "kind": "fix", "device": "box"}]
    assert accounts["claude-b"]["running"] == [{"ticket": "41", "kind": "build", "device": "pc"}]
    assert accounts["codex-default"]["running"] == [{"ticket": "43", "kind": "review", "device": "pc"}]
    assert accounts["ext-grok"]["running"] == []


def test_dashboard_accounts_report_configured_headroom_floor(tmp_path: Path) -> None:
    db, machines = world(tmp_path)
    machines.write_text("headroom_floor: 0.05\n" + MACHINES, encoding="utf-8")
    accounts = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"]
    assert accounts
    assert all(account["floor"] == 0.05 for account in accounts)


@pytest.mark.parametrize("usage_tables", [False, True], ids=["no-usage-tables", "usage-tables"])
def test_a_cursor_account_carries_its_plan_each_device_doctor_status_and_is_tracked(
    tmp_path: Path, usage_tables: bool
) -> None:
    accounts = by_id(cursor_snapshot(tmp_path, usage_tables=usage_tables)["accounts"])
    cursor = accounts["cursor-ultra"]
    assert (cursor["harness"], cursor["plan"], cursor["not_tracked"]) == ("cursor", "ultra", None)
    assert [(d["device"], d["status"]) for d in cursor["signed_in_on"]] == [
        ("box", "ok"), ("mac", "signed-out"), ("pc", "unreachable")]
    claude = accounts["claude-default"]
    assert (claude["plan"], claude["not_tracked"]) == (None, None)


def test_the_operator_step_and_the_dashboard_share_one_login_command(tmp_path: Path) -> None:
    config = config_of_machines(tmp_path)
    (flag,) = account_doctor.flags(
        [sign_in("claude-b", "pc", "signed-out", account_doctor.NOT_LOGGED_IN)], {}, config, "o/r"
    ).values()
    assert account_doctor.login_command("claude", CLAUDE_B_PC) in flag
    assert account_doctor.login_command("codex", None) == "env -u CODEX_HOME codex login --device-auth"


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
"""


def test_a_cursor_account_shows_its_doctor_status_and_the_cursor_login_command(tmp_path: Path) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(CURSOR_MACHINES, encoding="utf-8")
    config = config_of(machines)
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db")) as connection:
        with connection:
            account_doctor.write(connection, (
                sign_in("cursor-default", "box", "signed-out", "partly signed in", method=None, subscription=None),
                sign_in("cursor-default", "pc", "ok", method="login", subscription=None, fingerprint="bbbbbbbbbbbb"),
            ), config, None, NOW - 300)
        accounts = by_id(read_accounts(connection, NOW, config))
    assert accounts["cursor-default"]["signed_in_on"] == [
        {"device": "box", "device_hash": hashlib.sha256(b"box").hexdigest()[:16],
         "device_enabled": True, "primary": True, "status": "signed-out",
         "auth_method": None, "subscription_type": None,
         "checked_at": NOW - 300, "same_login_as": [], "login": "cursor-bot",
         "command": "env -u CURSOR_API_KEY -u CURSOR_AUTH_TOKEN -u CURSOR_CONFIG_DIR cursor-agent login",
         "reading": "no reading", "reading_age": None, "reading_reason": None,
         "held": False, "hold_reason": None, "gh_status": None, "signin_supported": False,
         "signin_flow": "device_approval", "signin_href": "accounts.html#signin=cursor-default@box",
         "diagnostic": {"source": "doctor", "updated_at": NOW - 300, "cli_version": None,
                        "fingerprint_short": None, "gh_status": None, "detail": "partly signed in",
                        "redacted_output": None},
         "refreshed_at": None, "headroom_pct": None, "resets_at": None, "refresh_failure": None},
        {"device": "pc", "device_hash": hashlib.sha256(b"pc").hexdigest()[:16],
         "device_enabled": True, "primary": True, "status": "ok",
         "auth_method": "login", "subscription_type": None,
         "checked_at": NOW - 300, "same_login_as": [], "login": "cursor-bot", "command": None,
         "reading": "no reading", "reading_age": None, "reading_reason": None,
         "held": False, "hold_reason": None, "gh_status": None, "signin_supported": True,
         "signin_flow": "device_approval", "signin_href": "accounts.html#signin=cursor-default@pc",
         "diagnostic": {"source": "doctor", "updated_at": NOW - 300, "cli_version": None,
                        "fingerprint_short": hashlib.sha256(b"bbbbbbbbbbbb").hexdigest()[:8],
                        "gh_status": None, "detail": None, "redacted_output": None},
         "refreshed_at": None, "headroom_pct": None, "resets_at": None, "refresh_failure": None},
    ]


def test_a_cursor_card_carries_its_plan_and_its_usage_is_tracked(tmp_path: Path) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "accounts:\n  - {id: cursor-ultra, harness: cursor, plan: ultra}\n  - {id: claude-b, harness: claude, "
        "plan: max, signed_in_on: [pc]}\n"
        + CURSOR_MACHINES.replace("harnesses: {cursor: cursor-bot}\n    workdir_root",
                                  "harnesses: {claude: claude-bot, cursor: {bot: cursor-bot, account: cursor-ultra}}"
                                  "\n    home: /home/{bot}\n    workdir_root"),
        encoding="utf-8")
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db")) as connection:
        accounts = by_id(read_accounts(connection, NOW, config_of(machines)))
    assert {a: (accounts[a]["plan"], accounts[a]["not_tracked"]) for a in accounts} == {
        "claude-default": (None, None),
        "cursor-default": (None, None),
        "cursor-ultra": ("ultra", None),
        "claude-b": ("max", None),
    }


def config_of_machines(tmp_path: Path):
    machines = tmp_path / "machines.yml"
    machines.write_text(MACHINES, encoding="utf-8")
    return config_of(machines)


PLANTED_SIGN_INS = (
    sign_in("claude-b", "pc", "mismatch", f"same sign-in as account claude-default, {EMAIL}; {ORG}; {TOKEN}",
            method=TOKEN, subscription=EMAIL, fingerprint=FINGERPRINT),
    sign_in("claude-default", "pc", "ok", f"{EMAIL} {ORG} {FINGERPRINT}", method=ORG, subscription=TOKEN,
            fingerprint=FINGERPRINT),
    sign_in("codex-default", "box", "signed-out", TOKEN, method=EMAIL, subscription=FINGERPRINT,
            fingerprint=TOKEN),
)


def plant(db: Path) -> None:
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        add_job(connection, "job-planted", state="running", repo=f"{EMAIL}/{TOKEN}",
                detail=json.dumps({"email": EMAIL, "org": ORG, "fingerprint": FINGERPRINT, "token": TOKEN}))
        connection.execute("INSERT INTO device_slots VALUES (?, ?, ?, ?, ?, ?)",
                           ("job-planted", "pc", "claude", "claude-bot", NOW - 60, "claude-b"))
        usage_readings.store(
            connection, harness="claude", bot=EMAIL, device=ORG, job_id=TOKEN,
            readings=[Reading("five_hour", 0.5, FIVE_HOUR_RESET, NOW - 30)],
        )


def test_no_planted_secret_reaches_accounts_or_status_json(tmp_path: Path) -> None:
    db, machines = world(tmp_path, sign_ins=PLANTED_SIGN_INS)
    plant(db)
    with contextlib.closing(sqlite3.connect(db)) as connection:
        stored = " ".join(str(value) for row in connection.execute(
            f"SELECT * FROM {account_doctor.TABLE}") for value in row)
        unscrubbed = json.dumps(read_accounts(connection, NOW, config_of(machines)))
    assert all(secret in stored for secret in PLANTED)
    snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    published = json.dumps(snapshot)
    for secret in PLANTED:
        assert secret not in unscrubbed
        assert secret not in published
    claude_b_pc = by_id(snapshot["accounts"])["claude-b"]["signed_in_on"][0]
    assert (claude_b_pc["auth_method"], claude_b_pc["subscription_type"]) == (None, None)
    assert claude_b_pc["same_login_as"] == ["claude-default"]
    assert {"ticket": "12", "kind": "build", "device": "pc"} in by_id(snapshot["accounts"])["claude-b"]["running"]


def test_a_database_without_jobs_slots_doctor_or_readings_lists_accounts_with_nothing_read(
    tmp_path: Path,
) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "empty.db")) as connection:
        accounts = by_id(read_accounts(connection, NOW, config_of_machines(tmp_path)))
    assert accounts["claude-b"]["running"] == []
    assert accounts["claude-b"]["headroom"] is None
    assert [d["status"] for d in accounts["claude-b"]["signed_in_on"]] == [None, None]


@pytest.mark.parametrize(("slots", "state"), [
    ("1", "enabled: true"),
    ("1", "enabled: false"),
    ("1", "drain: true"),
    ("REPLACE_WITH_SLOTS", "enabled: true"),
])
def test_a_device_that_stops_taking_work_keeps_its_account_sign_in_and_running_job(
    tmp_path: Path, slots: str, state: str
) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(
        f"devices:\n  - name: box\n    local: true\n    slot_max: {slots}\n    harnesses: {{claude: claude-bot}}\n"
        f"    {state}\n",
        encoding="utf-8",
    )
    config = config_of(machines)
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        account_doctor.write(
            connection,
            (sign_in("claude-default", "box", "signed-out", account_doctor.NOT_LOGGED_IN, method="none",
                     subscription=None),),
            config, None, NOW - 300,
        )
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, harness TEXT NOT NULL, "
            "os_user TEXT NOT NULL, placed_at REAL NOT NULL, account TEXT)"
        )
        add_job(connection, "job-17", action="build", recipient="claude", state="running", ticket_id="17")
        connection.execute("INSERT INTO device_slots VALUES (?, ?, ?, ?, ?, ?)",
                           ("job-17", "box", "claude", "claude-bot", NOW - 120, "claude-default"))

    accounts = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)["accounts"]

    assert [(a["id"], a["signed_in_on"], a["running"]) for a in accounts] == [(
        "claude-default",
        [{"device": "box", "device_hash": hashlib.sha256(b"box").hexdigest()[:16],
          "device_enabled": state != "enabled: false", "primary": True, "status": "signed-out",
          "auth_method": "none", "subscription_type": None,
          "checked_at": NOW - 300, "same_login_as": [], "command": "env -u CLAUDE_CODE_OAUTH_TOKEN -u CLAUDE_CONFIG_DIR claude auth login",
          "login": "claude-bot", "reading": "no reading", "reading_age": None,
          "reading_reason": None,
          "held": True, "hold_reason": account_doctor.NOT_LOGGED_IN, "gh_status": None,
          "signin_supported": False, "signin_flow": "paste_code",
          "signin_href": "accounts.html#signin=claude-default@box",
          "diagnostic": {"source": "doctor", "updated_at": NOW - 300, "cli_version": None,
                         "fingerprint_short": None, "gh_status": None,
                         "detail": account_doctor.NOT_LOGGED_IN, "redacted_output": None},
          "refreshed_at": None, "headroom_pct": None, "resets_at": None, "refresh_failure": None}],
        [{"ticket": "17", "kind": "build", "device": "box"}],
    )]


def test_a_recorded_cursor_reading_fills_the_cursor_card(tmp_path: Path) -> None:
    db, machines = cursor_world(tmp_path, usage_tables=True)
    record_cursor(db, machines)
    with contextlib.closing(sqlite3.connect(db)) as connection:
        accounts = by_id(read_accounts(connection, NOW, config_of(machines)))
    cursor = accounts["cursor-ultra"]
    assert (cursor["not_tracked"], cursor["seven_day_used"], cursor["five_hour_used"]) == (None, 0.01, None)
    assert cursor["headroom"] == 0.99


def stored_row(window: str, used: float | None, resets_at: int | None, observed_at: float,
               account: object = "claude-default", device: object = "box") -> StoredRow:
    return StoredRow(account, device, "claude", "claude-bot", window, used, resets_at, observed_at, 0, None, None, None)


DAY = 86_400


@pytest.mark.parametrize(("rows", "expected"), [
    ([], {}),
    ([stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW - 252)], {("claude-default", "box"): Freshness("ok", 252)}),
    ([stored_row("five_hour", 0.2, int(NOW) - 60, NOW - 21_600),
      stored_row("seven_day", 0.4, SEVEN_DAY_RESET, NOW - 21_600)],
     {("claude-default", "box"): Freshness("ok", 21_600)}),
    ([stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW - DAY - 3600),
      stored_row("seven_day", 0.4, SEVEN_DAY_RESET, NOW - DAY - 7200)],
     {("claude-default", "box"): Freshness("stale", DAY + 3600)}),
    ([stored_row("five_hour", 0.2, int(NOW) - 60, NOW - 72_000),
      stored_row("seven_day", 0.4, int(NOW) - 60, NOW - 72_000)],
     {("claude-default", "box"): Freshness("stale", 72_000)}),
    ([stored_row("seven_day", 0.4, SEVEN_DAY_RESET, NOW - DAY)], {("claude-default", "box"): Freshness("ok", DAY)}),
    ([stored_row("five_hour", None, None, NOW - 60), stored_row("seven_day", None, None, NOW - 60)],
     {("claude-default", "box"): Freshness("no reading", 60, "get_usage replied without usable rate limits")}),
    ([stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW + 30)], {("claude-default", "box"): Freshness("ok", 0)}),
    ([stored_row("hourly", 0.2, FIVE_HOUR_RESET, NOW - 60), stored_row("five_hour", 0.2, FIVE_HOUR_RESET, "soon"),
      stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW - 60, account=7),
      stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW - 60, device=None)], {}),
    ([stored_row("five_hour", 0.2, FIVE_HOUR_RESET, NOW - 60),
      stored_row("five_hour", 0.3, FIVE_HOUR_RESET, NOW - 90, device="pc"),
      stored_row("five_hour", 0.3, FIVE_HOUR_RESET, NOW - DAY - 60, account="claude-b", device="pc")],
     {("claude-default", "box"): Freshness("ok", 60), ("claude-default", "pc"): Freshness("ok", 90),
      ("claude-b", "pc"): Freshness("stale", DAY + 60)}),
], ids=["no-row", "fresh", "five-hour-reset", "older-than-a-day", "all-windows-reset", "exactly-a-day",
        "only-no-reading-rows", "clock-skew", "ignored-cells", "per-pair"])
def test_freshness_by_pair_reads_each_pair_from_its_numbers(rows: list[StoredRow], expected: dict) -> None:
    found = freshness_by_pair(rows, NOW)
    assert found == expected
    assert found.get(("claude-default", "mac"), UNREAD) == Freshness("no reading", None)


def test_dashboard_accounts_shows_gh_repair_command_for_gh_failure_and_survives_inconclusive_probe(
    tmp_path: Path,
) -> None:
    from tests.test_account_doctor import EMAIL_B, ORG_B, DoctorTransport, claude_reply, framed, poller_config

    db = tmp_path / "orch.db"
    make_db(db)
    config = poller_config(tmp_path)
    transport = DoctorTransport()
    transport.replies["pc-claude-bot"] = framed(
        (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "error"))
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor.run(connection, config, transport, NOW, "Owner/Factory")
        accounts = by_id(read_accounts(connection, NOW, config))
        entry = accounts["claude-b"]["signed_in_on"][0]
        assert entry["status"] == "signed-out"
        assert entry["command"] == (
            "env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh auth login"
        )
        assert "claude auth login" not in (entry["command"] or "")

        transport.replies["pc-claude-bot"] = framed(
            (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(0, "timeout"))
        account_doctor.run(connection, config, transport, NOW + 120, "Owner/Factory")
        after_timeout = by_id(read_accounts(connection, NOW + 120, config))["claude-b"]["signed_in_on"][0]
        assert after_timeout["status"] == "signed-out"
        assert after_timeout["command"] == (
            "env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh auth login"
        )

        transport.replies["pc-claude-bot"] = framed(
            (0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B)), gh=(127, "unclear"))
        account_doctor.run(connection, config, transport, NOW + 240, "Owner/Factory")
        missing_cli = by_id(read_accounts(connection, NOW + 240, config))["claude-b"]["signed_in_on"][0]
        assert missing_cli["status"] == "signed-out"
        assert missing_cli["command"] is None


MULTI_HARNESS_MACHINES = """\
accounts:
  - {id: claude-b, harness: claude, signed_in_on: [box, pc, mac]}
  - {id: codex-b, harness: codex, signed_in_on: [pc]}
  - {id: cursor-b, harness: cursor}
  - {id: gemini-b, harness: gemini}
  - {id: ext-grok, harness: external}
devices:
  - name: box
    local: true
    slot_max: 2
    harnesses: {claude: claude-bot}
    home: /home/{bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses:
      claude: claude-bot
      codex: codex-bot
      cursor: {bot: cursor-bot, account: cursor-b}
      gemini: {bot: gemini-bot, account: gemini-b}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: mac
    tailscale_name: mac.example.ts.net
    slot_max: 1
    harnesses: {claude: claude-bot}
    workdir_root: /Users/{bot}/work
    ssh_alias: mac-{bot}
    factory_root: /srv/factory
    home: /Users/{bot}
"""


def _entry(accounts: dict[str, dict], account_id: str, device: str) -> dict:
    return next(item for item in accounts[account_id]["signed_in_on"] if item["device"] == device)


def test_signed_in_on_publishes_health_eligibility_and_refresh_fields(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(MULTI_HARNESS_MACHINES, encoding="utf-8")
    config = config_of(machines)
    long_failure = "probe failed: " + "x" * 130
    assert 100 < len(long_failure) <= usage_refresh.FAILURE_REASON_MAX

    rows = (
        sign_in("claude-default", "pc", "ok"),
        sign_in("claude-b", "box", "ok"),
        sign_in("claude-b", "pc", "signed-out", account_doctor.NOT_LOGGED_IN, method="none", subscription=None),
        sign_in("claude-b", "mac", "signed-out", account_doctor.GH_NOT_LOGGED_IN, method="claude.ai", subscription="max"),
        sign_in("codex-default", "pc", "ok", method="chatgpt", subscription=None),
        sign_in("codex-b", "pc", "ok", method="chatgpt", subscription=None),
        sign_in("cursor-b", "pc", "ok", method="login", subscription=None),
        sign_in("gemini-b", "pc", "ok", method="login", subscription=None),
    )
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor.write(
            connection,
            rows,
            config,
            "owner/repo",
            NOW - 300,
            gh={("claude-b", "mac"): account_doctor.GH_NOT_LOGGED_IN},
        )
        connection.execute(
            f"INSERT INTO {account_doctor.HOLDS} "
            "(account, device, since, seen, source, reason, harness_seen, harness_source, harness_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("codex-b", "pc", NOW - 200, NOW - 200, "runtime", "custom raw reason",
             NOW - 200, "runtime", "custom raw reason"),
        )
        without_refresh = by_id(read_accounts(connection, NOW, config))
        assert all(
            (e["refreshed_at"], e["headroom_pct"], e["resets_at"], e["refresh_failure"]) == (None, None, None, None)
            for account in without_refresh.values()
            for e in account["signed_in_on"]
        )

        connection.execute(usage_refresh._STATUS_SCHEMA)
        connection.executemany(
            f"INSERT INTO {usage_refresh.STATUS_TABLE} "
            "(account, device, harness, refreshed_at, outcome, headroom_pct, resets_at, failure_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("claude-default", "pc", "claude", NOW - 45, "read", 62.5, FIVE_HOUR_RESET, ""),
                ("claude-b", "pc", "claude", NOW - 90, "probe failed", None, None, long_failure),
                ("codex-b", "pc", "codex", NOW - 120, "read", 100.0, SEVEN_DAY_RESET, ""),
            ],
        )
        accounts = by_id(read_accounts(connection, NOW, config))

    assert all(list(e) == ENTRY_KEYS for account in accounts.values() for e in account["signed_in_on"])

    claude_default_pc = _entry(accounts, "claude-default", "pc")
    assert (
        claude_default_pc["status"],
        claude_default_pc["held"],
        claude_default_pc["hold_reason"],
        claude_default_pc["signin_supported"],
        claude_default_pc["signin_href"],
        claude_default_pc["refreshed_at"],
        claude_default_pc["headroom_pct"],
        claude_default_pc["resets_at"],
        claude_default_pc["refresh_failure"],
    ) == (
        "ok", False, None, True, "accounts.html#signin=claude-default@pc",
        NOW - 45, 62.5, FIVE_HOUR_RESET, None,
    )

    claude_b_box = _entry(accounts, "claude-b", "box")
    assert (claude_b_box["signin_supported"], claude_b_box["signin_href"]) == (
        False, "accounts.html#signin=claude-b@box",
    )

    claude_b_pc = _entry(accounts, "claude-b", "pc")
    assert (
        claude_b_pc["status"],
        claude_b_pc["held"],
        claude_b_pc["hold_reason"],
        claude_b_pc["signin_supported"],
        claude_b_pc["signin_href"],
        claude_b_pc["refreshed_at"],
        claude_b_pc["headroom_pct"],
        claude_b_pc["resets_at"],
        claude_b_pc["refresh_failure"],
    ) == (
        "signed-out", True, account_doctor.NOT_LOGGED_IN, True, "accounts.html#signin=claude-b@pc",
        NOW - 90, None, None, long_failure,
    )

    claude_b_mac = _entry(accounts, "claude-b", "mac")
    assert (
        claude_b_mac["status"],
        claude_b_mac["held"],
        claude_b_mac["hold_reason"],
        claude_b_mac["signin_supported"],
        claude_b_mac["signin_href"],
        claude_b_mac["command"],
    ) == (
        "signed-out", True, account_doctor.GH_NOT_LOGGED_IN, False, "accounts.html#signin=claude-b@mac",
        account_doctor.gh_login_command(),
    )

    codex_b_pc = _entry(accounts, "codex-b", "pc")
    assert (
        codex_b_pc["status"],
        codex_b_pc["held"],
        codex_b_pc["hold_reason"],
        codex_b_pc["signin_supported"],
        codex_b_pc["signin_href"],
        codex_b_pc["headroom_pct"],
        codex_b_pc["resets_at"],
        codex_b_pc["refresh_failure"],
    ) == (
        "signed-out", True, "signed-out", True, "accounts.html#signin=codex-b@pc",
        100.0, SEVEN_DAY_RESET, None,
    )

    assert (_entry(accounts, "cursor-b", "pc")["signin_supported"], _entry(accounts, "cursor-b", "pc")["signin_href"]) == (
        True, "accounts.html#signin=cursor-b@pc",
    )
    assert (_entry(accounts, "gemini-b", "pc")["signin_supported"], _entry(accounts, "gemini-b", "pc")["signin_href"]) == (
        True, "accounts.html#signin=gemini-b@pc",
    )


def test_attention_helpers_dedupe_and_filter_pairs() -> None:
    assert needs_pair_attention({"status": "ok", "held": False}) is False
    assert needs_pair_attention({"status": "unreachable", "held": False}) is False
    assert needs_pair_attention({"status": "mismatch", "held": False}) is False
    assert needs_pair_attention({"status": "signed-out", "held": False}) is True
    assert needs_pair_attention({"status": "ok", "held": True}) is True
    assert needs_pair_attention({"status": "signed-out", "held": True}) is True

    accounts = [
        {
            "id": "claude-b",
            "harness": "claude",
            "signed_in_on": [
                {
                    "device": "pc",
                    "status": "signed-out",
                    "held": True,
                    "hold_reason": account_doctor.NOT_LOGGED_IN,
                    "signin_supported": True,
                    "signin_href": "accounts.html#signin=claude-b@pc",
                    "secret_extra": "must-not-leak",
                },
                {
                    "device": "pc",
                    "status": "signed-out",
                    "held": True,
                    "hold_reason": account_doctor.NOT_LOGGED_IN,
                    "signin_supported": True,
                    "signin_href": "accounts.html#signin=claude-b@pc",
                },
                {
                    "device": "mac",
                    "status": "unreachable",
                    "held": False,
                    "hold_reason": None,
                    "signin_supported": True,
                    "signin_href": "accounts.html#signin=claude-b@mac",
                },
                {
                    "device": "box",
                    "status": "ok",
                    "held": False,
                    "hold_reason": None,
                    "signin_supported": False,
                    "signin_href": "accounts.html#signin=claude-b@box",
                },
            ],
        },
        {
            "id": "cursor-default",
            "harness": "cursor",
            "signed_in_on": [
                {
                    "device": "box",
                    "status": "signed-out",
                    "held": False,
                    "hold_reason": None,
                    "signin_supported": False,
                    "signin_href": "accounts.html#signin=cursor-default@box",
                },
            ],
        },
    ]

    pairs = attention_pairs(accounts)
    assert pairs == [
        {
            "account": "claude-b",
            "harness": "claude",
            "device": "pc",
            "status": "signed-out",
            "held": True,
            "hold_reason": account_doctor.NOT_LOGGED_IN,
            "signin_supported": True,
            "signin_href": "accounts.html#signin=claude-b@pc",
        },
        {
            "account": "cursor-default",
            "harness": "cursor",
            "device": "box",
            "status": "signed-out",
            "held": False,
            "hold_reason": None,
            "signin_supported": False,
            "signin_href": "accounts.html#signin=cursor-default@box",
        },
    ]
    assert attention_count(accounts) == 2


def test_attention_adds_signin_links_dedupes_pairs_and_leaves_malformed_or_other_rows_alone(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(MACHINES, encoding="utf-8")
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS needs_attention ("
            "repo TEXT NOT NULL, ticket_id TEXT NOT NULL, reason TEXT NOT NULL, "
            "detail TEXT NOT NULL, raised_at REAL NOT NULL, "
            "PRIMARY KEY (repo, ticket_id, reason))"
        )
        connection.executemany(
            "INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("owner/repo-a", "claude-b@pc", account_doctor.REASON, "first detail", NOW - 200),
                ("owner/repo-b", "claude-b@pc", account_doctor.REASON, "duplicate later detail", NOW - 100),
                ("owner/repo-a", "not-a-pair", account_doctor.REASON, "bad 1", NOW - 190),
                ("owner/repo-a", "claude-b@external", account_doctor.REASON, "bad 2", NOW - 180),
                ("owner/repo-a", "../bad@pc", account_doctor.REASON, "bad 3", NOW - 170),
                ("owner/repo-a", "a@b@c", account_doctor.REASON, "bad 4", NOW - 160),
                ("owner/repo-a", "99", "ship-failed", "merge conflict", NOW - 150),
            ],
        )

    snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    items = snapshot["attention"]["items"]
    assert snapshot["attention"]["count"] == 6

    valid_items = [item for item in items if item["ticket_id"] == "claude-b@pc"]
    assert len(valid_items) == 1
    assert valid_items[0]["repo"] == "owner/repo-a"
    assert valid_items[0]["link"] == "accounts.html#signin=claude-b@pc"
    assert "component" not in valid_items[0]
    assert "first detail" in valid_items[0]["detail"]

    malformed = [item for item in items if item["ticket_id"] in {"not-a-pair", "claude-b@external", "../bad@pc", "a@b@c"}]
    assert [item["ticket_id"] for item in malformed] == ["not-a-pair", "claude-b@external", "../bad@pc", "a@b@c"]
    assert all("link" not in item and "component" not in item for item in malformed)

    other = [item for item in items if item["ticket_id"] == "99"]
    assert len(other) == 1
    assert "link" not in other[0]


def test_account_doctor_ok_clears_hold_attention_count_and_signin_attention_row(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(MACHINES, encoding="utf-8")
    config = config_of(machines)

    bad_rows = (
        sign_in("claude-default", "box", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", "pc", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", "mac", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-b", "pc", "ok", fingerprint="bbbbbbbbbbbb"),
        sign_in("claude-b", "mac", "signed-out", account_doctor.NOT_LOGGED_IN, method="none", subscription=None),
        sign_in("codex-default", "box", "ok", method="chatgpt", subscription=None),
        sign_in("codex-default", "pc", "ok", method="chatgpt", subscription=None),
    )
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor.write(connection, bad_rows, config, "owner/repo", NOW - 300)
        before_accounts = read_accounts(connection, NOW, config)

    before_entry = _entry(by_id(before_accounts), "claude-b", "mac")
    assert (before_entry["status"], before_entry["held"], before_entry["hold_reason"]) == (
        "signed-out", True, account_doctor.NOT_LOGGED_IN,
    )
    assert attention_count(before_accounts) == 1
    before_snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    before_signin_items = [
        item for item in before_snapshot["attention"]["items"] if item["ticket_id"] == "claude-b@mac"
    ]
    assert len(before_signin_items) == 1
    assert before_signin_items[0]["link"] == "accounts.html#signin=claude-b@mac"

    ok_rows = (
        sign_in("claude-default", "box", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", "pc", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", "mac", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-b", "pc", "ok", fingerprint="bbbbbbbbbbbb"),
        SignIn("claude-b", "mac", "ok", "claude.ai", "max", "bbbbbbbbbbbb", NOW - 60, ""),
        sign_in("codex-default", "box", "ok", method="chatgpt", subscription=None),
        sign_in("codex-default", "pc", "ok", method="chatgpt", subscription=None),
    )
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor.write(connection, ok_rows, config, "owner/repo", NOW - 60)
        after_accounts = read_accounts(connection, NOW, config)

    after_entry = _entry(by_id(after_accounts), "claude-b", "mac")
    assert (after_entry["status"], after_entry["held"], after_entry["hold_reason"]) == ("ok", False, None)
    assert attention_count(after_accounts) == 0
    after_snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    assert [item for item in after_snapshot["attention"]["items"] if item["ticket_id"] == "claude-b@mac"] == []


def test_planted_secrets_in_holds_and_refresh_status_never_reach_read_accounts_or_snapshot(
    tmp_path: Path,
) -> None:
    secret_url = "https://secret.example.com/oauth/callback?code=abc"
    bearer_secret = "CanaryBearerSecret998877"
    all_secrets = (*PLANTED, secret_url, bearer_secret)

    db, machines = world(tmp_path, sign_ins=PLANTED_SIGN_INS)
    plant(db)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor._ensure_holds(connection)
        connection.execute(
            f"INSERT OR REPLACE INTO {account_doctor.HOLDS} "
            "(account, device, since, seen, source, reason, harness_seen, harness_source, harness_reason, "
            "gh_seen, gh_source, gh_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "claude-b", "mac", NOW - 200, NOW - 200, "runtime",
                f"{EMAIL} {ORG} {FINGERPRINT} {TOKEN} {secret_url} Bearer {bearer_secret}",
                NOW - 200, "runtime", f"harness {EMAIL} {ORG} {FINGERPRINT} {TOKEN}",
                NOW - 200, "doctor", f"gh {secret_url} Bearer {bearer_secret}",
            ),
        )
        connection.execute(usage_refresh._STATUS_SCHEMA)
        connection.execute(
            f"INSERT OR REPLACE INTO {usage_refresh.STATUS_TABLE} "
            "(account, device, harness, refreshed_at, outcome, headroom_pct, resets_at, failure_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "claude-b", "pc", "claude", NOW - 50, "probe failed", None, None,
                f"err {EMAIL} {TOKEN} {secret_url} Bearer {bearer_secret} token={ORG} credential={FINGERPRINT}",
            ),
        )
        unscrubbed = json.dumps(read_accounts(connection, NOW, config_of(machines)))

    snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    published = json.dumps(snapshot)
    for secret in all_secrets:
        assert secret not in unscrubbed
        assert secret not in published


def test_read_accounts_marks_declared_reserved_default_account_not_signin_supported(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "accounts:\n"
        "  - id: named\n"
        "    harness: claude\n"
        "  - id: claude-default\n"
        "    harness: claude\n"
        "    signed_in_on: [pc]\n"
        "  - id: claude-extra\n"
        "    harness: claude\n"
        "    signed_in_on: [pc]\n"
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 1\n"
        "    harnesses:\n"
        "      claude: claude-bot\n"
        "  - name: pc\n"
        "    tailscale_name: pc\n"
        "    slot_max: 2\n"
        "    workdir_root: /home/{bot}/work\n"
        "    factory_root: /home/{bot}/factory\n"
        "    ssh_alias: pc-{bot}\n"
        "    home: /home/{bot}\n"
        "    harnesses:\n"
        "      claude:\n"
        "        bot: claude-bot\n"
        "        account: named\n",
        encoding="utf-8",
    )
    config = config_of(machines)
    assert config.accounts_on("pc", "claude") == ("named", "claude-default", "claude-extra")

    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        accounts = by_id(read_accounts(connection, NOW, config))

    assert _entry(accounts, "claude-default", "box")["signin_supported"] is False
    assert _entry(accounts, "named", "pc")["signin_supported"] is True
    assert _entry(accounts, "claude-default", "pc")["signin_supported"] is True
    assert _entry(accounts, "claude-default", "pc")["signin_href"] == "accounts.html#signin=claude-default@pc"
    assert _entry(accounts, "claude-extra", "pc")["signin_supported"] is True


def test_attention_links_and_dedupes_long_account_signin_pairs_using_full_identity(
    tmp_path: Path,
) -> None:
    long_account = "claude-research-team-shared-subscription"
    runner_device = "engineering-macos-build-runner"
    worker_device = "engineering-macos-build-worker"
    runner_pair = f"{long_account}@{runner_device}"
    worker_pair = f"{long_account}@{worker_device}"
    assert len(runner_pair) == 71
    assert len(worker_pair) == 71

    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "accounts:\n"
        f"  - id: {long_account}\n"
        "    harness: claude\n"
        f"    signed_in_on: [{runner_device}, {worker_device}]\n"
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 1\n"
        "    harnesses:\n"
        "      claude: claude-bot\n"
        f"  - name: {runner_device}\n"
        f"    tailscale_name: {runner_device}\n"
        "    slot_max: 2\n"
        "    workdir_root: /home/{bot}/work\n"
        "    factory_root: /home/{bot}/factory\n"
        f"    ssh_alias: {runner_device}-{{bot}}\n"
        "    home: /home/{bot}\n"
        "    harnesses:\n"
        "      claude: claude-bot\n"
        f"  - name: {worker_device}\n"
        f"    tailscale_name: {worker_device}\n"
        "    slot_max: 2\n"
        "    workdir_root: /home/{bot}/work\n"
        "    factory_root: /home/{bot}/factory\n"
        f"    ssh_alias: {worker_device}-{{bot}}\n"
        "    home: /home/{bot}\n"
        "    harnesses:\n"
        "      claude: claude-bot\n",
        encoding="utf-8",
    )
    config = config_of(machines)

    rows = (
        sign_in("claude-default", "box", "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", runner_device, "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in("claude-default", worker_device, "ok", fingerprint="aaaaaaaaaaaa"),
        sign_in(long_account, runner_device, "signed-out", account_doctor.NOT_LOGGED_IN, method="none", subscription=None),
        sign_in(long_account, worker_device, "signed-out", account_doctor.NOT_LOGGED_IN, method="none", subscription=None),
    )
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as connection:
        account_doctor.write(connection, rows, config, "owner/repo-a", NOW - 200)
        connection.executemany(
            "INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("owner/repo-b", runner_pair, account_doctor.REASON, "duplicate repo detail", NOW - 100),
                ("owner/repo-a", "  claude-b@pc  ", account_doctor.REASON, "padded invalid pair", NOW - 50),
            ],
        )

    snapshot = collect_snapshot(db, tmp_path / "poll.log", now=NOW, machines_path=machines)
    items = [item for item in snapshot["attention"]["items"] if item["kind"] == "needs-attention"]
    linked = [item for item in items if "link" in item]
    assert [item["link"] for item in linked] == [
        signin_broker.action_href(long_account, runner_device),
        signin_broker.action_href(long_account, worker_device),
    ]
    assert all("signin_pair" not in item for item in items)
    assert all("signin_pair" not in entry for entry in snapshot["driver_inbox"])

    padded = [item for item in items if item["detail"].endswith("padded invalid pair")]
    assert len(padded) == 1
    assert "link" not in padded[0]


def test_audit_results_carry_every_signin_and_signout_result() -> None:
    assert set(AUDIT_RESULTS) >= {"ok", "signed-out", "mismatch", "expired", "cancelled", "failed", "refused",
                                  "applied", "pending"}
