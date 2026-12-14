from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from lib import (
    account_doctor,
    harness_env,
    harnesses,
    lane_limit,
    telemetry,
    usage_readings,
)
from lib.brief import render_brief
from lib.brief.skills import pinned_paths
from lib.handoff_marker import handoff_marker, marker_line
from lib.harnesses import AccountIsolation, HarnessDriver, StreamFlags
from lib.harnesses.cursor import CursorDriver
from lib.machines_yml import Account, load_machines_yml
from lib.orch_yml import load_orch_yml
from lib.remote import SSH_UNREACHABLE, Exchanged
from lib.pstack_pin import ROOT, verify_pin
from tests.test_brief import job

NOW = 1_800_000_000.0


def test_cursor_driver_registered_and_satisfies_protocol() -> None:
    assert "cursor" in harnesses.registered_names()
    driver = harnesses.get("cursor")
    assert isinstance(driver, CursorDriver)
    assert isinstance(driver, HarnessDriver)
    assert driver.bot_user == "cursor-bot"
    assert driver.skills_dir == ".cursor/skills"
    assert harnesses.driver_for_bot("cursor-bot") is driver
    assert driver.account_isolation() == AccountIsolation(
        "CURSOR_CONFIG_DIR",
        ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"),
        mode="isolated_home",
        config_dir_subpath=".cursor",
    )
    assert driver.family_for_model("claude-sonnet-4-5") == "anthropic"
    assert driver.family_for_model("gpt-5.4") == "openai"
    assert driver.family_for_model("gemini-3.1-pro") == "google"
    assert driver.family_for_model("grok-4") == "xai"
    assert driver.family_for_model("auto") is None
    assert driver.family_for_model(None) is None
    assert driver.probe_usage({}, NOW) == []
    assert "cursor" not in usage_readings.NOT_TRACKED
    assert "cursor" in usage_readings.RECORDABLE


def test_a_cursor_account_isolates_home_xdg_and_config_dir_while_dropping_tokens() -> None:
    acct_home = "/home/cursor-bot/.factory-accounts/cursor-2"
    assert "cursor" in harness_env.ACCOUNT_ISOLATION
    env = harness_env.harness_env("cursor", acct_home)
    assert env["HOME"] == acct_home
    assert env["XDG_CONFIG_HOME"] == f"{acct_home}/.config"
    assert env["XDG_DATA_HOME"] == f"{acct_home}/.local/share"
    assert env["XDG_STATE_HOME"] == f"{acct_home}/.local/state"
    assert env["XDG_CACHE_HOME"] == f"{acct_home}/.cache"
    assert env["CURSOR_CONFIG_DIR"] == f"{acct_home}/.cursor"

    scrubbed = harness_env.account_environ(
        {"PATH": "/usr/bin", "CURSOR_API_KEY": "secret", "CURSOR_AUTH_TOKEN": "tok", "HOME": "/home/cursor-bot"},
        "cursor",
        acct_home,
    )
    assert "CURSOR_API_KEY" not in scrubbed
    assert "CURSOR_AUTH_TOKEN" not in scrubbed
    assert scrubbed["HOME"] == acct_home
    assert scrubbed["XDG_CONFIG_HOME"] == f"{acct_home}/.config"
    assert scrubbed["CURSOR_CONFIG_DIR"] == f"{acct_home}/.cursor"


@pytest.mark.parametrize(
    ("argv", "bot_harness", "expected"),
    [
        (
            ["cursor-agent", "-p", "hello"],
            "cursor",
            StreamFlags(["cursor-agent", "--output-format", "stream-json", "-p", "hello"], "cursor", True, "cursor"),
        ),
        (
            ["/usr/local/bin/agent", "--print", "hi"],
            None,
            StreamFlags(
                ["/usr/local/bin/agent", "--output-format", "stream-json", "--print", "hi"],
                "cursor",
                True,
                "cursor",
            ),
        ),
        (
            ["cursor-agent", "-p", "--output-format", "stream-json", "hi"],
            "cursor",
            StreamFlags(
                ["cursor-agent", "-p", "--output-format", "stream-json", "hi"],
                "cursor",
                False,
                "output format already set",
            ),
        ),
        (
            ["cursor-agent", "status"],
            "cursor",
            StreamFlags(["cursor-agent", "status"], "cursor", False, "not print mode"),
        ),
        (
            ["/srv/bin/wrap-cursor", "-p", "prompt"],
            "cursor",
            StreamFlags(
                ["/srv/bin/wrap-cursor", "--output-format", "stream-json", "-p", "prompt"],
                "cursor",
                True,
                "cursor wrapper",
            ),
        ),
    ],
)
def test_cursor_stream_flags(argv: list[str], bot_harness: str | None, expected: StreamFlags) -> None:
    assert telemetry.stream_flags(argv, bot_harness) == expected


def test_cursor_summary_parses_stream_events_and_handoff() -> None:
    summary = telemetry.Summary("cursor", lambda value, limit=40: str(value))
    summary.feed({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}, NOW)
    summary.feed({"type": "thinking", "text": "planning"}, NOW + 1)
    summary.feed(
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c1",
            "tool_call": {"shellToolCall": {"args": {"command": "pytest tests/test_a.py"}}},
        },
        NOW + 2,
    )
    summary.feed(
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c1",
            "tool_call": {
                "shellToolCall": {"result": {"success": {"exitCode": 0, "stdout": "3 passed in 0.2s"}}}
            },
        },
        NOW + 3,
    )
    summary.feed(
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c2",
            "tool_call": {"editToolCall": {"args": {"path": "lib/harnesses/cursor.py"}}},
        },
        NOW + 4,
    )
    summary.feed(
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c2",
            "tool_call": {"editToolCall": {"result": {"success": {}}}},
        },
        NOW + 5,
    )
    result_event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "total_cost_usd": 0.12,
        "usage": {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 20},
        "result": "Done.\nORCH-HANDOFF: {\"kind\": \"ready\"}",
    }
    summary.feed(result_event, NOW + 6)

    assert summary.model == "claude-sonnet-4-5"
    assert summary.commands == 1
    assert summary.test_runs == 1
    assert (summary.tests_passed, summary.tests_failed) == (3, 0)
    assert summary.files_touched == 1
    assert summary.turns == 2
    assert summary.tokens_in == 120
    assert summary.tokens_out == 40
    assert summary.cli_reason == "success"
    assert telemetry.final_message(result_event) == result_event["result"]


CURSOR_HANDOFF_CASES = [
    ("Done.\nORCH-HANDOFF: 7405171502The handoff is posted.", "ORCH-HANDOFF: 7405171502", "7405171502"),
    ("ORCH-HANDOFF: 7412825786[comment-sicko](https://example.com/comment)", "ORCH-HANDOFF: 7412825786", "7412825786"),
    ("ORCH-HANDOFF: 7402388422`npm run test` passed.", "ORCH-HANDOFF: 7402388422", "7402388422"),
    ("ORCH-HANDOFF: 0b8f5c2e-1d2a-4c3b-9e8f-1234567890abDone.",
     "ORCH-HANDOFF: 0b8f5c2e-1d2a-4c3b-9e8f-1234567890ab", "0b8f5c2e-1d2a-4c3b-9e8f-1234567890ab"),
    ("`ORCH-HANDOFF: 42`Done.", "`ORCH-HANDOFF: 42`", "42"),
    ("ORCH-HANDOFF: failedUnable to complete.", "ORCH-HANDOFF: failed", "failed"),
    ("`ORCH-HANDOFF: failed`Unable to complete.", "`ORCH-HANDOFF: failed`", "failed"),
    ("ORCH-HANDOFF: 12345678901234567890Done.", "ORCH-HANDOFF: 12345678901234567890", "12345678901234567890"),
    ("ORCH-HANDOFF: 1\nORCH-HANDOFF: 42Done.", "ORCH-HANDOFF: 42", "42"),
    ("ORCH-HANDOFF: 42`" + "long command " * 12 + "` worked.", "ORCH-HANDOFF: 42", "42"),
    ("ORCH-HANDOFF: 42Done.\n" + "summary\n" * 19 + "\n```text\n```\norch job run: released slot\n",
     "ORCH-HANDOFF: 42", "42"),
    ("ORCH-HANDOFF: 42Done.\n" + "summary\n" * 20, None, None),
    ("", None, None),
    ("ORCH-HANDOFF: $(id)", "ORCH-HANDOFF: $(id)", None),
    ("ORCH-HANDOFF: 12 34", "ORCH-HANDOFF: 12 34", None),
    ("ORCH-HANDOFF:", "ORCH-HANDOFF:", None),
    ("ORCH-HANDOFF: <comment-id>", "ORCH-HANDOFF: <comment-id>", None),
    ("say ORCH-HANDOFF: 5", None, None),
    ("ORCH-HANDOFF: 1\nORCH-HANDOFF: $(id)", "ORCH-HANDOFF: $(id)", None),
    ("ORCH-HANDOFF: 42Done.\nORCH-HANDOFF: $(id)", "ORCH-HANDOFF: $(id)", None),
    ("ORCH-HANDOFF: 123 Done.", "ORCH-HANDOFF: 123 Done.", None),
    ("ORCH-HANDOFF: 123 $(id)", "ORCH-HANDOFF: 123 $(id)", None),
    ("ORCH-HANDOFF: 123$(id)", "ORCH-HANDOFF: 123$(id)", None),
    ("ORCH-HANDOFF: 123;echo done", "ORCH-HANDOFF: 123;echo done", None),
    ("ORCH-HANDOFF: 123[not a link]", "ORCH-HANDOFF: 123[not a link]", None),
    ("ORCH-HANDOFF: 123`unclosed", "ORCH-HANDOFF: 123`unclosed", None),
    ("ORCH-HANDOFF: 123`", "ORCH-HANDOFF: 123`", None),
    ("`ORCH-HANDOFF: 123", "`ORCH-HANDOFF: 123", None),
    ("`ORCH-HANDOFF: 123Done.", "`ORCH-HANDOFF: 123Done.", None),
    ("``ORCH-HANDOFF: 123`Done.", "``ORCH-HANDOFF: 123`Done.", None),
    ("`ORCH-HANDOFF: 123` Done.", "`ORCH-HANDOFF: 123` Done.", None),
    ("ORCH-HANDOFF: 123456789012345678901Done.", "ORCH-HANDOFF: 123456789012345678901Done.", None),
    ("ORCH-HANDOFF: " + "9" * 200, "ORCH-HANDOFF: " + "9" * 106, None),
    ("ORCH-HANDOFF: 0B8F5C2E-1D2A-4C3B-9E8F-1234567890ABDone.",
     "ORCH-HANDOFF: 0B8F5C2E-1D2A-4C3B-9E8F-1234567890ABDone.", None),
    ("ORCH-HANDOFF: 0b8f5c2e-1d2a-4c3b-9e8f-1234567890aDone.",
     "ORCH-HANDOFF: 0b8f5c2e-1d2a-4c3b-9e8f-1234567890aDone.", None),
]


@pytest.mark.parametrize(("result", "line", "comment_id"), CURSOR_HANDOFF_CASES)
def test_cursor_recovers_only_glued_handoff_prose(result: str, line: str | None, comment_id: str | None) -> None:
    extracted = CursorDriver().handoff_marker({"type": "result", "result": result})
    assert extracted == (line if comment_id is not None else result)
    assert marker_line(extracted) == line
    assert handoff_marker(extracted) == comment_id


@pytest.mark.parametrize("event", [
    {"type": "assistant", "result": "ORCH-HANDOFF: 42Done."},
    {"type": "result", "result": ["ORCH-HANDOFF: 42Done."]},
    {"type": "result", "result": None},
    {"type": "result"},
])
def test_cursor_handoff_extraction_requires_a_string_result_event(event: dict) -> None:
    assert CursorDriver().handoff_marker(event) is None


def test_cursor_preserves_ordinary_final_message() -> None:
    result = "Done.\nORCH-HANDOFF: 42\nSummary."
    assert CursorDriver().handoff_marker({"type": "result", "result": result}) == result


def test_cursor_runtime_signout_and_limit_detection() -> None:
    err = {"type": "result", "is_error": True, "result": "Not logged in. Run cursor-agent login."}
    assert account_doctor.detect_signout("cursor", err) is True
    assert lane_limit.error_text("cursor", err) == err["result"]
    limit_event = {"type": "result", "is_error": True, "result": "Usage limit reached. Try again at Jan 2 at 3pm."}
    assert lane_limit.detect("cursor", limit_event, NOW) is not None


def _status_json(status: str, message: str | None = None, **user: object) -> str:
    reply: dict[str, object] = {"status": status, "isAuthenticated": status == "authenticated"}
    if message is not None:
        reply["message"] = message
    if user:
        reply["userInfo"] = user
    return json.dumps(reply, indent=2)


SIGNED_IN_REPLIES = {
    "email": _status_json("authenticated", email="cursor.canary@example.com", userId=42, teamName="Canary Team"),
    "user-id": _status_json("authenticated", "Logged in (user details not available)", userId="synthetic-user-a"),
    "no-details": _status_json("authenticated", "Logged in (user details not available)"),
    "lookup-failed": _status_json("authenticated", "Logged in (unable to fetch user details)"),
}
SIGNED_OUT_REPLIES = {
    "not-logged-in": (_status_json("unauthenticated", "Not logged in"), account_doctor.NOT_LOGGED_IN),
    "partial": (_status_json("partially-authenticated", "Partially authenticated (missing refresh token)"),
                account_doctor.PARTIAL_LOGIN),
}


def _judged(*probes: tuple[str, str, int, str]) -> list[account_doctor.SignIn]:
    return account_doctor.judge(
        [account_doctor.parse_cursor(account, device, code, reply.encode()) for account, device, code, reply in probes],
        NOW,
    )


@pytest.mark.parametrize("reply", SIGNED_IN_REPLIES.values(), ids=SIGNED_IN_REPLIES.keys())
def test_every_signed_in_status_reply_reads_ok(reply: str) -> None:
    [row] = _judged(("cursor-ultra", "pc", 0, reply))
    assert (row.status, row.detail, row.auth_method) == ("ok", "", "login")


@pytest.mark.parametrize(("reply", "detail"), SIGNED_OUT_REPLIES.values(), ids=SIGNED_OUT_REPLIES.keys())
def test_every_signed_out_status_reply_reads_signed_out(reply: str, detail: str) -> None:
    [row] = _judged(("cursor-ultra", "pc", 0, reply))
    assert (row.status, row.detail) == ("signed-out", detail)


def test_a_status_error_or_unknown_reply_is_inconclusive() -> None:
    error, junk = _judged(
        ("cursor-ultra", "pc", 1, _status_json("error", "Status check error: fetch failed")),
        ("cursor-ultra", "box", 0, "\u2713 Logged in as cursor.canary@example.com\n"),
    )
    assert (error.status, error.detail) == ("signed-out", account_doctor.EXIT_NONZERO)
    assert (junk.status, junk.detail) == ("signed-out", account_doctor.NOT_UNDERSTOOD)


def test_different_user_ids_are_different_sign_ins() -> None:
    a, b = _judged(
        ("cursor-a", "pc", 0, SIGNED_IN_REPLIES["user-id"]),
        ("cursor-b", "pc", 0, SIGNED_IN_REPLIES["user-id"].replace("synthetic-user-a", "synthetic-user-b")),
    )
    assert (a.status, b.status) == ("ok", "ok")
    assert a.fingerprint and b.fingerprint and a.fingerprint != b.fingerprint


def test_one_account_signed_in_as_two_users_is_a_mismatch() -> None:
    box, mac = _judged(
        ("cursor-ultra", "box", 0, SIGNED_IN_REPLIES["user-id"]),
        ("cursor-ultra", "mac", 0, SIGNED_IN_REPLIES["user-id"].replace("synthetic-user-a", "synthetic-user-b")),
    )
    assert (box.status, mac.status) == ("mismatch", "mismatch")
    assert box.detail == account_doctor.SPLIT_IDENTITY.format("mac")


def test_two_accounts_on_one_user_are_a_mismatch_and_the_email_is_never_kept() -> None:
    email = SIGNED_IN_REPLIES["email"]
    a, b = _judged(("cursor-a", "pc", 0, email), ("cursor-b", "box", 0, email))
    assert (a.status, b.status) == ("mismatch", "mismatch")
    assert a.fingerprint == hashlib.sha256(b"cursor\x0042").hexdigest()[:12]
    assert "canary" not in repr((a, b)).lower()


def test_the_login_step_unsets_the_token_variables() -> None:
    assert (
        account_doctor.login_command("cursor", None)
        == "env -u CURSOR_API_KEY -u CURSOR_AUTH_TOKEN -u CURSOR_CONFIG_DIR cursor-agent login"
    )


ULTRA_MACHINES = """\
orch_host: pc
accounts:
  - {id: cursor-ultra, harness: cursor, plan: ultra, label: "Cursor Ultra"}
devices:
""" + "".join(
    f"""\
  - name: {name}
    tailscale_name: {name}.example.ts.net
    slot_max: 2
    harnesses: {{cursor: {{bot: cursor-bot, account: cursor-ultra}}}}
    workdir_root: /home/{{bot}}/work
    ssh_alias: {name}-{{bot}}
    factory_root: /home/{{bot}}/factory
"""
    for name in ("box", "mac", "pc")
)


def _load(tmp_path: Path, text: str) -> tuple[object, list[object]]:
    path = tmp_path / "machines.yml"
    path.write_text(text, encoding="utf-8")
    return load_machines_yml(path, overlay=False)


def test_one_cursor_account_is_each_devices_cursor_login(tmp_path: Path) -> None:
    config, findings = _load(tmp_path, ULTRA_MACHINES)
    assert config is not None and findings == []
    for device in ("box", "mac", "pc"):
        assert config.accounts_on(device, "cursor") == ("cursor-ultra",)
        assert config.account_home(device, "cursor", "cursor-ultra") is None


def test_multiple_cursor_accounts_can_run_from_isolated_folders_on_one_device(tmp_path: Path) -> None:
    text = ULTRA_MACHINES.replace('label: "Cursor Ultra"', 'label: "Cursor Ultra", signed_in_on: [pc]')
    text = text.replace("{bot: cursor-bot, account: cursor-ultra}", "cursor-bot").replace(
        "factory_root: /home/{bot}/factory\n", "factory_root: /home/{bot}/factory\n    home: /home/{bot}\n"
    )
    config, findings = _load(tmp_path, text)
    assert config is not None and findings == []
    assert config.accounts_on("pc", "cursor") == ("cursor-default", "cursor-ultra")
    assert config.account_home("pc", "cursor", "cursor-default") is None
    assert config.account_home("pc", "cursor", "cursor-ultra") == "/home/cursor-bot/.factory-accounts/cursor-ultra"
    script = account_doctor.status_script(
        "cursor",
        [None, "/home/cursor-bot/.factory-accounts/cursor-ultra"],
    )
    assert "HOME=/home/cursor-bot/.factory-accounts/cursor-ultra" in script
    assert "XDG_CONFIG_HOME=/home/cursor-bot/.factory-accounts/cursor-ultra/.config" in script
    assert "CURSOR_CONFIG_DIR=/home/cursor-bot/.factory-accounts/cursor-ultra/.cursor" in script


class CursorTransport:
    def __init__(self) -> None:
        self.scripts: dict[str, str] = {}

    def run(self, argv: object, *, timeout: float) -> int:
        return 0

    def exchange(self, argv: list[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        alias, script = argv[-2], argv[-1]
        self.scripts[alias] = script
        if alias == "mac-cursor-bot":
            return Exchanged(SSH_UNREACHABLE, b"", "")
        reply = SIGNED_IN_REPLIES["user-id"] if alias == "box-cursor-bot" else SIGNED_OUT_REPLIES["not-logged-in"][0]
        return Exchanged(0, b"\nORCH-ACCOUNTS-BEGIN\n" + reply.encode() + b"\nORCH-ACCOUNT 0 0\n", "")


def test_the_doctor_checks_the_account_on_every_device_and_writes_its_rows(tmp_path: Path) -> None:
    config, _ = _load(tmp_path, ULTRA_MACHINES)
    transport = CursorTransport()
    with contextlib.closing(sqlite3.connect(tmp_path / "orch.db", isolation_level=None)) as connection:
        account_doctor.run(connection, config, transport, NOW, None)
        rows = set(connection.execute(f"SELECT account, device, status FROM {account_doctor.TABLE}"))
    assert rows == {
        ("cursor-ultra", "box", "ok"),
        ("cursor-ultra", "mac", "unreachable"),
        ("cursor-ultra", "pc", "signed-out"),
    }
    for script in transport.scripts.values():
        assert "cursor-agent status" in script
        assert "unset " in script and "CURSOR_API_KEY" in script and "CURSOR_AUTH_TOKEN" in script
        assert "CURSOR_CONFIG_DIR=" not in script
        assert "auth.json" not in script and "security " not in script


def test_cursor_pstack_adapter_is_pinned_and_rendered_in_brief() -> None:
    assert verify_pin(ROOT) == []
    brief = render_brief(
        job("build", "cursor"),
        bot="cursor-bot",
        context=None,
        factory_root="/home/cursor-bot/factory",
    )
    assert "## Skills" in brief
    assert "`/home/cursor-bot/factory/skills/factory/harness/cursor.md`" in brief
    assert pinned_paths(brief)[-1] == "/home/cursor-bot/factory/skills/factory/harness/cursor.md"
    assert "inherit-parent" in brief


def test_the_shipped_machines_yml_does_not_declare_the_account_yet() -> None:
    config, _ = load_machines_yml(ROOT / "machines.yml", overlay=False)
    assert config is not None and config.accounts == ()


def test_the_example_declares_the_cursor_login_beside_the_shared_pool() -> None:
    config, findings = load_machines_yml(ROOT / "config" / "machines.example.yml", overlay=False)
    assert config is not None and not [item for item in findings if item.severity == "error"]
    for device in ("box", "pc"):
        assert config.accounts_on(device, "cursor") == ("cursor-ultra",)
    assert config.account("cursor-grok-ultra").harness == "external"


def test_shipped_orch_yml_runs_cursor() -> None:
    shipped, findings = load_orch_yml(ROOT / "orch.yml", allow_placeholders=True)
    assert shipped is not None and not [item for item in findings if item.severity == "error"]
    assert "cursor" not in shipped.refused_harnesses
