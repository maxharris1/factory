from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from lib import (
    account_doctor,
    cli,
    codex_app_server,
    cursor_usage as cursor_usage_lib,
    dashboard_usage,
    health,
    lane_limit,
    live_settings,
    schema,
    self_deploy,
    usage_probe,
    usage_readings,
    usage_refresh,
)
from lib.commands import ops as ops_command
from lib.dashboard_pages import machine
from lib.device_pool import DevicePool
from lib.queue import JobRequest, SQLiteJobQueue
from lib.remote import SSH_UNREACHABLE, Exchanged
from lib.usage_probe import REQUEST
from tests.pool_helpers import poller_adopts
from tests.test_account_doctor import EMAIL_B, ORG_B, SIGNED_OUT_CLAUDE, claude_reply, framed, poller
from tests.test_remote_start import config_of

NOW = 1_800_000_000.0
RESET = "2027-01-15T10:00:00Z"

MACHINES = """\
accounts:
  - {id: claude-b, harness: claude, signed_in_on: [far]}
devices:
  - name: pc
    local: true
    slot_max: 4
    home: /home/{bot}
    harnesses: {claude: claude-bot}
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses: {claude: claude-bot, codex: codex-bot, cursor: cursor-bot, gemini: gemini-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: far-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""

CURSOR_SIGNED_IN = json.dumps(
    {"status": "authenticated", "isAuthenticated": True, "userInfo": {"userId": 7}}
).encode()
GEMINI_MODELS = b"gemini-3.1-pro  Gemini 3.1 Pro\nORCH-ACCOUNT-STDERR\n"


def get_usage(percent: float) -> bytes:
    window = {"utilization": percent, "resets_at": RESET}
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "orch-usage",
        "response": {"rate_limits_available": True, "rate_limits": {"five_hour": window, "seven_day": window}},
    }}).encode() + b"\n"


def rollout(percent: float) -> bytes:
    limits = {key: {"used_percent": percent, "window_minutes": minutes, "resets_in_seconds": 7200}
              for key, minutes in (("primary", 300), ("secondary", 10080))}
    return json.dumps({"rate_limits": limits, "timestamp": "2027-01-15T07:00:00Z"}).encode() + b"\n"


APP_SERVER = Path(__file__).parent / "fixtures" / "usage" / "codex-0.172.0-app-server-rate-limits.jsonl"
APP_SERVER_LIMITS = json.loads(APP_SERVER.read_text(encoding="utf-8").splitlines()[-1])["result"]["rateLimits"]


def live(percent: float) -> bytes:
    windows = codex_app_server._windows(APP_SERVER_LIMITS)
    for window in windows.values():
        window["usedPercent"] = percent
        window["resetsAt"] = int(NOW) + 7200
    return json.dumps({"rateLimits": windows}).encode() + b"\n"


def agy_usage(remaining: float) -> bytes:
    buckets = [{"id": f"gemini-{w}", "window": w, "reset_time": RESET, "remaining_fraction": remaining}
               for w in ("5h", "weekly")]
    return b"Warning: a banner\n" + json.dumps({"status": "SUCCESS", "command": {
        "name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": buckets}]}}}).encode()


def cursor_usage(used: float = 0.25, *, via: str = "cli") -> bytes:
    return json.dumps({"weekly": {"used": used, "resetsAt": int(NOW) + 7200}, "via": via}).encode() + b"\n"


class Transport:
    def __init__(self) -> None:
        self.status: dict[str, bytes | Exchanged] = {
            "far-claude-bot": framed((0, 0, claude_reply()), (1, 0, claude_reply(org=ORG_B, email=EMAIL_B))),
            "far-codex-bot": framed((0, 0, b"Logged in using ChatGPT\n")),
            "far-cursor-bot": framed((0, 0, CURSOR_SIGNED_IN)),
            "far-gemini-bot": framed((0, 0, GEMINI_MODELS)),
        }
        self.usage: dict[tuple[str, str | None], bytes | Exchanged] = {
            ("far-claude-bot", None): get_usage(20),
            ("far-claude-bot", "claude-b"): get_usage(40),
            ("far-codex-bot", None): live(30) + rollout(50),
            ("far-cursor-bot", None): cursor_usage(0.25),
            ("far-gemini-bot", None): agy_usage(0.9),
        }
        self.reads: list[tuple[str, str, str | None, bytes]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        return 0

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        alias, script = argv[-2], argv[-1]
        if "ORCH-ACCOUNTS-BEGIN" in script:
            reply = self.status[alias]
        else:
            assert timeout <= usage_refresh.DEADLINE_SECONDS
            found = re.search(r"\.factory-accounts/([\w-]+)", script)
            home = found[1] if found else None
            self.reads.append((argv[argv.index("-l") + 1], alias, home, input))
            reply = self.usage[alias, home]
        return reply if isinstance(reply, Exchanged) else Exchanged(0, reply, "")


@pytest.fixture
def world(tmp_path: Path) -> tuple[SQLiteJobQueue, sqlite3.Connection, Path]:
    path = tmp_path / "machines.yml"
    path.write_text(MACHINES, encoding="utf-8")
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: NOW)
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")
    with contextlib.closing(queue.connect()) as connection:
        yield queue, connection, path


def refresh(world: tuple[SQLiteJobQueue, sqlite3.Connection, Path], transport: Transport,
            now: float = NOW) -> dict[tuple[str, str], usage_refresh.Result]:
    _, connection, path = world
    results = usage_refresh.run(connection, config_of(path), transport, now, None)
    return {(r.account, r.device): r for r in results}


def stored(connection: sqlite3.Connection) -> dict[tuple[str, str, str], tuple[object, ...]]:
    return {
        (str(row.account), str(row.device), str(row.window)): (row.harness, row.bot, row.used, row.observed_at)
        for row in usage_readings.stored(connection) or []
    }


def test_one_pass_reads_every_harness_for_the_signed_in_pairs(world) -> None:
    transport = Transport()
    results = refresh(world, transport)

    assert {key: (r.outcome, r.source) for key, r in results.items() if r.outcome == "read"} == {
        ("claude-default", "far"): ("read", "get_usage"),
        ("claude-b", "far"): ("read", "get_usage"),
        ("codex-default", "far"): ("read", "live"),
        ("cursor-default", "far"): ("read", "live"),
        ("gemini-default", "far"): ("read", "agy /usage"),
    }
    assert sorted(transport.reads, key=str) == sorted([
        ("claude-bot", "far-claude-bot", None, REQUEST),
        ("claude-bot", "far-claude-bot", "claude-b", REQUEST),
        ("codex-bot", "far-codex-bot", None, b""),
        ("cursor-bot", "far-cursor-bot", None, b""),
        ("gemini-bot", "far-gemini-bot", None, b""),
    ], key=str)
    _, connection, _ = world
    assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_readings_land_under_their_account_and_device(world) -> None:
    refresh(world, Transport())
    _, connection, _ = world

    rows = stored(connection)
    assert rows[("claude-default", "far", "five_hour")][:3] == ("claude", "claude-bot", 0.2)
    assert rows[("claude-b", "far", "five_hour")][:3] == ("claude", "claude-bot", 0.4)
    assert rows[("codex-default", "far", "seven_day")][:3] == ("codex", "codex-bot", 0.3)
    assert rows[("gemini-default", "far", "five_hour")][:3] == ("gemini", "gemini-bot", pytest.approx(0.1))
    assert rows[("cursor-default", "far", "seven_day")][:3] == ("cursor", "cursor-bot", 0.25)
    assert {account for account, _, _ in rows} == {
        "claude-default", "claude-b", "codex-default", "cursor-default", "gemini-default"}
    jobs = {job for (job,) in connection.execute(f"SELECT job_id FROM {usage_readings.ACCOUNT_READINGS}")}
    assert jobs == {"orch-usage-refresh"}


def test_a_second_pass_keeps_the_newer_reading(world) -> None:
    _, connection, _ = world
    transport = Transport()
    refresh(world, transport, NOW)
    usage_readings.store(
        connection, harness="claude", bot="claude-bot", device="far", job_id="job-7",
        readings=usage_readings.parse_get_usage(get_usage(60), NOW + 120), account="claude-default",
    )
    connection.commit()

    transport.usage["far-claude-bot", None] = get_usage(10)
    refresh(world, transport, NOW + 60)

    assert stored(connection)[("claude-default", "far", "five_hour")] == ("claude", "claude-bot", 0.6, NOW + 120)
    assert stored(connection)[("claude-b", "far", "five_hour")][3] == NOW + 60


def test_a_signed_out_or_unreachable_pair_is_not_probed(world) -> None:
    transport = Transport()
    transport.status["far-claude-bot"] = framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE))
    transport.status["far-codex-bot"] = Exchanged(SSH_UNREACHABLE, b"", "down")
    transport.status["far-gemini-bot"] = framed((0, 0, claude_reply()))
    transport.status["far-cursor-bot"] = framed((0, 0, claude_reply(org=ORG_B, email=EMAIL_B)))
    results = refresh(world, transport)

    assert {key: r.outcome for key, r in results.items()} == {
        ("claude-default", "pc"): "unreachable",
        ("claude-default", "far"): "read",
        ("claude-b", "far"): "signed-out",
        ("codex-default", "far"): "unreachable",
        ("cursor-default", "far"): "signed-out",
        ("gemini-default", "far"): "signed-out",
    }
    assert [(alias, home) for _, alias, home, _ in transport.reads] == [("far-claude-bot", None)]


def test_a_mismatched_pair_is_not_probed(world) -> None:
    transport = Transport()
    transport.status["far-claude-bot"] = framed((0, 0, claude_reply()), (1, 0, claude_reply()))
    results = refresh(world, transport)

    assert results["claude-b", "far"].outcome == "mismatch"
    assert results["claude-default", "far"].outcome == "mismatch"
    assert results["cursor-default", "far"].outcome == "read"
    assert {alias for _, alias, _, _ in transport.reads} == {"far-codex-bot", "far-cursor-bot", "far-gemini-bot"}


def test_a_failed_probe_fails_only_its_own_pair(world) -> None:
    transport = Transport()
    transport.usage["far-claude-bot", "claude-b"] = Exchanged(1, b"", "boom")
    transport.usage["far-codex-bot", None] = Exchanged(SSH_UNREACHABLE, b"", "", timed_out=True)
    transport.usage["far-gemini-bot", None] = b"not json"
    results = refresh(world, transport)

    assert {key: (r.outcome, r.source or r.detail) for key, r in results.items() if r.device == "far"} == {
        ("claude-default", "far"): ("read", "get_usage"),
        ("claude-b", "far"): ("probe failed", "ssh exit 1"),
        ("codex-default", "far"): ("probe failed", "timed out after 30s"),
        ("cursor-default", "far"): ("read", "live"),
        ("gemini-default", "far"): ("probe failed", usage_refresh.NO_READING),
    }
    _, connection, _ = world
    assert {account for account, _, _ in stored(connection)} == {"claude-default", "cursor-default"}


def codex_reads(transport: Transport) -> int:
    return sum(alias == "far-codex-bot" for _, alias, _, _ in transport.reads)


@pytest.mark.parametrize(("reply", "why"), [
    (b"", "no reply"),
    (b'{"rateLimits": null, "why": "timed out"}\n', "timed out"),
    (b'{"rateLimits": null, "why": "refused", "code": -32600}\n', "refused"),
    (b'{"rateLimits": {}}\n', "no number"),
    (b'{"rateLimits": null, "why": "made up"}\n', "no number"),
])
def test_codex_falls_back_to_the_rollout_when_the_live_read_gives_no_number(world, reply: bytes, why: str) -> None:
    transport = Transport()
    transport.usage["far-codex-bot", None] = reply + rollout(50)
    result = refresh(world, transport)["codex-default", "far"]

    assert (result.outcome, result.source, result.detail) == ("read", "rollout", f"live: {why}")
    _, connection, _ = world
    assert stored(connection)[("codex-default", "far", "seven_day")][:3] == ("codex", "codex-bot", 0.5)
    assert codex_reads(transport) == 1


def reported(world: tuple[SQLiteJobQueue, sqlite3.Connection, Path], transport: Transport,
             now: float) -> usage_refresh.PairUsage:
    _, connection, _ = world
    results = list(refresh(world, transport, now).values())
    pairs = usage_refresh.report(results, usage_readings.stored(connection) or [], now)
    return next(pair for pair in pairs if (pair.account, pair.device) == ("codex-default", "far"))


def dashboard_source(world: tuple[SQLiteJobQueue, sqlite3.Connection, Path], now: float) -> tuple[object, object]:
    _, connection, path = world
    usage = dashboard_usage.read_usage(connection, now, config_of(path))
    entry = next(entry for entry in usage["accounts"] if entry["account"] == "codex-default")
    return entry["five_hour"]["used"], entry["source"]


@pytest.mark.parametrize("later", [
    Exchanged(1, b"", ""),
    b'{"rateLimits": null, "why": "timed out"}\n' + rollout(96),
])
def test_a_live_reading_a_later_pass_keeps_is_still_shown_as_live(world, later: bytes | Exchanged) -> None:
    transport = Transport()
    transport.usage["far-codex-bot", None] = live(12) + rollout(96)
    first = reported(world, transport, NOW)
    assert (first.five_hour, first.reading_age, first.source) == (0.12, 0, "live")
    assert dashboard_source(world, NOW) == (0.12, "live")

    transport.usage["far-codex-bot", None] = later
    kept = reported(world, transport, NOW + 60)
    assert (kept.five_hour, kept.reading_age, kept.source) == (0.12, 60, "live")
    assert dashboard_source(world, NOW + 60) == (0.12, "live")


def test_a_rollout_reading_that_replaces_a_live_one_is_shown_as_rollout(world) -> None:
    transport = Transport()
    assert reported(world, transport, NOW - 7200).source == "live"

    transport.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + rollout(50)
    replaced = reported(world, transport, NOW)
    assert (replaced.five_hour, replaced.reading_age, replaced.source) == (0.5, 3600, "rollout")
    assert dashboard_source(world, NOW) == (0.5, "rollout")


OLDER_UPSERTS = {
    usage_readings.TABLE: f"""
        INSERT INTO {usage_readings.TABLE}
            (harness, bot, device, window, used, resets_at, observed_at, job_id, absent, source_at, account)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (harness, bot, device, window) DO UPDATE SET
            used = excluded.used, resets_at = excluded.resets_at, observed_at = excluded.observed_at,
            job_id = excluded.job_id, absent = excluded.absent, source_at = excluded.source_at,
            account = excluded.account
        WHERE excluded.source_at > COALESCE({usage_readings.TABLE}.source_at, {usage_readings.TABLE}.observed_at)
    """,
    usage_readings.ACCOUNT_READINGS: f"""
        INSERT INTO {usage_readings.ACCOUNT_READINGS}
            (harness, bot, device, window, used, resets_at, observed_at, job_id, absent, source_at, account)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (account, device, window) DO UPDATE SET
            harness = excluded.harness, bot = excluded.bot, used = excluded.used, resets_at = excluded.resets_at,
            observed_at = excluded.observed_at, job_id = excluded.job_id, absent = excluded.absent,
            source_at = excluded.source_at
        WHERE excluded.source_at > {usage_readings.updated_at(usage_readings.ACCOUNT_READINGS)}
    """,
}


@pytest.mark.parametrize("tables", [
    (usage_readings.TABLE, usage_readings.ACCOUNT_READINGS),
    (usage_readings.TABLE,),
    (usage_readings.ACCOUNT_READINGS,),
])
def test_a_reading_an_older_writer_replaces_is_shown_by_its_harness_source(world, tables: tuple[str, ...]) -> None:
    transport = Transport()
    assert reported(world, transport, NOW).source == "live"

    _, connection, _ = world
    observed = NOW + 120
    for table in tables:
        for window, used in (("five_hour", 0.42), ("seven_day", 0.63)):
            connection.execute(OLDER_UPSERTS[table], (
                "codex", "codex-bot", "far", window, used, int(NOW) + 7320, observed, "old-job", 0, observed,
                "codex-default",
            ))
    connection.commit()

    transport.usage["far-codex-bot", None] = Exchanged(1, b"", "")
    replaced = reported(world, transport, NOW + 180)
    shown = (replaced.five_hour, replaced.seven_day, replaced.reading_age, replaced.source)
    assert shown == (0.42, 0.63, 60, "rollout")
    assert dashboard_source(world, NOW + 180) == (0.42, "rollout")


def test_codex_with_no_live_number_and_no_rollout_is_a_failed_probe(world) -> None:
    transport = Transport()
    transport.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n'
    result = refresh(world, transport)["codex-default", "far"]

    assert (result.outcome, result.detail) == ("probe failed", f"live: timed out; rollout: {usage_refresh.NO_READING}")
    _, connection, _ = world
    assert "codex-default" not in {account for account, _, _ in stored(connection)}


def test_a_harness_has_a_reader_or_a_not_tracked_reason() -> None:
    for harness in schema.HARNESSES:
        assert (harness in usage_refresh.READERS) != (harness in usage_readings.NOT_TRACKED), harness


def test_a_usage_held_account_takes_work_after_a_refresh(world) -> None:
    queue, connection, path = world
    poller_adopts(queue, path)
    config = config_of(path)
    for account in ("claude-default", "claude-b"):
        usage_readings.store(
            connection, harness="claude", bot="claude-bot", device="far", job_id="job-1",
            readings=usage_readings.parse_get_usage(get_usage(100), NOW - 60), account=account,
        )
    connection.execute(lane_limit.ACCOUNT_DDL)
    connection.execute(
        f"INSERT INTO {lane_limit.ACCOUNT_TABLE} (account, harness, bot, recipient, limited_at, until, source, job_id)"
        " VALUES ('claude-default', 'claude', 'claude-bot', 'claude', ?, ?, 'usage limit', 'job-1')",
        (NOW - 30, NOW + 7200),
    )
    connection.commit()
    queue.enqueue(JobRequest("owner/repo", "t", "build", "claude", "go-t", 600), dedupe_key="claude:t")
    pool = DevicePool(queue, config)
    assert pool.claim("claude") is None
    assert "claude-default" in lane_limit.account_limits(connection, NOW)

    transport = Transport()
    transport.usage["far-claude-bot", None] = get_usage(1)
    refresh(world, transport)

    assert "claude-default" not in lane_limit.account_limits(connection, NOW)
    claimed = pool.claim("claude")
    assert claimed is not None
    assert claimed[1].account == "claude-default"


def test_a_codex_account_held_at_96_percent_takes_work_after_a_refresh_reads_1_percent(world) -> None:
    queue, connection, path = world
    path.write_text("headroom_floor: 0.05\n" + MACHINES, encoding="utf-8")
    poller_adopts(queue, path)
    usage_readings.store(
        connection, harness="codex", bot="codex-bot", device="far", job_id="job-1",
        readings=usage_readings.parse_codex(json.loads(rollout(96)), NOW), account="codex-default",
    )
    connection.commit()
    queue.enqueue(JobRequest("owner/repo", "t", "build", "codex", "go-t", 600), dedupe_key="codex:t")
    pool = DevicePool(queue, config_of(path))
    assert pool.claim("codex") is None

    transport = Transport()
    transport.usage["far-codex-bot", None] = live(1) + rollout(96)
    assert refresh(world, transport)["codex-default", "far"].source == "live"

    claimed = pool.claim("codex")
    assert claimed is not None
    assert claimed[1].account == "codex-default"


def test_a_read_still_running_at_the_deadline_fails_only_its_own_pair(world, monkeypatch) -> None:
    monkeypatch.setattr(usage_refresh, "DEADLINE_SECONDS", 0.2)
    release = threading.Event()

    class Stuck(Transport):
        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            if argv[-2] == "far-codex-bot" and "ORCH-ACCOUNTS-BEGIN" not in argv[-1]:
                release.wait(5)
            return super().exchange(argv, timeout=timeout, input=input)

    try:
        results = refresh(world, Stuck())
    finally:
        release.set()

    assert (results["codex-default", "far"].outcome, results["codex-default", "far"].detail) == (
        "probe failed", "timed out after 0.2s")
    assert results["claude-default", "far"].outcome == "read"
    _, connection, _ = world
    assert "codex-default" not in {account for account, _, _ in stored(connection)}


REFRESHED = [
    "claude-default@pc unreachable 5h - 7d - unreachable: no ssh_alias for claude on pc",
    "claude-default@far ok 5h 20% 7d 20% read now",
    "claude-b@far signed-out 5h 40% 7d 40% 2h old (get_usage); signed-out: not logged in",
    "codex-default@far ok 5h 30% 7d 30% read now",
    "cursor-default@far ok 5h - 7d 25% read now",
    "gemini-default@far ok 5h - 7d - probe failed: ssh exit 1",
    "6 pairs: 3 read, 1 signed-out, 1 unreachable, 1 probe failed",
]


def test_orch_usage_refresh_prints_the_pairs_and_creates_no_job_row(world, monkeypatch, capsys) -> None:
    queue, connection, path = world
    transport = Transport()
    transport.status["far-claude-bot"] = framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE))
    transport.usage["far-gemini-bot", None] = Exchanged(1, b"", "boom")
    usage_readings.store(
        connection, harness="claude", bot="claude-bot", device="far", job_id="job-1",
        readings=usage_readings.parse_get_usage(get_usage(40), NOW - 7200), account="claude-b",
    )
    connection.commit()
    monkeypatch.setattr(ops_command, "SshTransport", lambda: transport)
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: "owner/factory")
    argv = ["usage", "refresh", "--db", str(queue.path), "--machines", str(path)]

    assert cli.main(argv) == 0
    assert capsys.readouterr().out.splitlines() == REFRESHED
    assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    assert cli.main([*argv, "--json"]) == 0
    pairs = {(p["account"], p["device"]): p for p in json.loads(capsys.readouterr().out)}
    assert len(pairs) == 6
    assert all(set(p) == {"account", "device", "harness", "status", "outcome", "detail",
                          "five_hour", "seven_day", "reading_age", "source"} for p in pairs.values())
    assert {key: pairs["claude-b", "far"][key] for key in ("status", "five_hour", "reading_age", "source")} == {
        "status": "signed-out", "five_hour": 0.4, "reading_age": 7200, "source": "get_usage"}
    assert {key: pairs["cursor-default", "far"][key] for key in ("status", "five_hour", "seven_day", "source")} == {
        "status": "ok", "five_hour": None, "seven_day": 0.25, "source": "live"}
    assert (pairs["codex-default", "far"]["source"], pairs["codex-default", "far"]["reading_age"]) == ("live", 0)


def test_orch_usage_refresh_exit_codes(world, tmp_path: Path, monkeypatch) -> None:
    queue, _, path = world
    monkeypatch.setattr(ops_command, "SshTransport", Transport)
    db, machines = ["--db", str(queue.path)], ["--machines", str(path)]

    assert cli.main(["usage", "refresh", *db, *machines, "--bogus"]) == 2
    assert cli.main(["usage", "refresh", *db, "--machines", str(tmp_path / "absent.yml")]) == 2
    assert cli.main(["usage", "refresh", "--db", str(tmp_path / "missing-dir" / "d.db"), *machines]) == 1
    assert cli.main(["usage", "refresh", "--db", str(tmp_path), *machines]) == 1


SLOT = usage_refresh.SLOT_SECONDS


def started_at(queue: SQLiteJobQueue) -> list[tuple[object, ...]]:
    with contextlib.closing(queue.connect()) as connection:
        return [tuple(row) for row in connection.execute(f"SELECT started_at FROM {usage_refresh.TABLE}")]


class SeesTheStamp(Transport):
    def __init__(self, queue: SQLiteJobQueue) -> None:
        super().__init__()
        self.queue = queue
        self.seen: list[list[tuple[object, ...]]] = []

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.seen.append(started_at(self.queue))
        return super().exchange(argv, timeout=timeout, input=input)


def test_a_pass_is_due_once_per_half_hour_slot(world) -> None:
    queue, connection, _ = world
    assert NOW % SLOT == 0
    assert usage_refresh.due(connection, NOW)

    transport = SeesTheStamp(queue)
    refresh(world, transport, NOW + 60)
    assert len(transport.seen) == 9 and all(rows == [(NOW + 60,)] for rows in transport.seen), \
        "the stamp is committed before the first ssh call"
    assert not usage_refresh.due(connection, NOW + SLOT - 1)
    assert usage_refresh.due(connection, NOW + SLOT)

    refresh(world, Transport(), NOW + SLOT + 45)
    assert not usage_refresh.due(connection, NOW + 2 * SLOT - 1)
    assert usage_refresh.due(connection, NOW + 2 * SLOT), "due by the clock slot, 1755 seconds after the last start"


def test_a_restart_does_not_rerun_the_pass(tmp_path: Path) -> None:
    first = poller(tmp_path)
    first.poll(0.0)
    assert len(first.transport.reads) == 3

    restarted = poller(tmp_path)
    restarted.poll(600.0)
    assert sorted(restarted.transport.exchanges) == ["pc-claude-bot", "pc-codex-bot"]
    assert restarted.transport.reads == []
    restarted.poll(float(SLOT))
    assert len(restarted.transport.reads) == 3


def test_an_on_demand_run_keeps_the_next_slot(world, monkeypatch) -> None:
    queue, connection, path = world
    refresh(world, Transport(), NOW + 10)
    monkeypatch.setattr(ops_command, "SshTransport", Transport)
    monkeypatch.setattr(time, "time", lambda: NOW + 1500)
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: "owner/factory")

    assert cli.main(["usage", "refresh", "--db", str(queue.path), "--machines", str(path)]) == 0
    assert started_at(queue) == [(NOW + 1500,)]
    assert not usage_refresh.due(connection, NOW + SLOT - 1)
    assert usage_refresh.due(connection, NOW + SLOT)

    refresh(world, Transport(), NOW + 100)
    assert started_at(queue) == [(NOW + 1500,)], "an older start never moves the stamp back"


ROOT = Path(__file__).resolve().parents[1]


def test_usage_refresh_is_in_the_help_text() -> None:
    text = " ".join(cli.USAGE.split())

    for phrase in ("usage refresh [--db PATH] [--machines PATH] [--json]", "orch usage record",
                   "reads no credential file"):
        assert phrase in text, phrase


def get_usage_windows(five_hour: tuple[float, str], seven_day: tuple[float, str]) -> bytes:
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "orch-usage",
        "response": {"rate_limits_available": True, "rate_limits": {
            "five_hour": {"utilization": five_hour[0], "resets_at": five_hour[1]},
            "seven_day": {"utilization": seven_day[0], "resets_at": seven_day[1]},
        }},
    }}).encode() + b"\n"


def status_map(connection: sqlite3.Connection) -> dict[tuple[str, str], usage_refresh.RefreshStatus]:
    return {(row.account, row.device): row for row in usage_refresh.read_statuses(connection)}


def test_refresh_records_standardized_status_across_all_four_harnesses(world) -> None:
    _, connection, _ = world
    transport = Transport()
    early_reset = "2027-01-15T09:00:00Z"
    late_reset = "2027-01-20T09:00:00Z"
    transport.usage["far-claude-bot", None] = get_usage_windows((25, early_reset), (70, late_reset))
    transport.usage["far-claude-bot", "claude-b"] = get_usage_windows((40, early_reset), (40, late_reset))

    refresh(world, transport, NOW)
    statuses = usage_refresh.read_statuses(connection)
    assert [(s.account, s.device) for s in statuses] == sorted((s.account, s.device) for s in statuses)

    by_pair = {(s.account, s.device): s for s in statuses}
    assert by_pair["claude-default", "far"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=30.0,
        resets_at=int(usage_readings.iso_time(late_reset)),
        failure_reason="",
    )
    assert by_pair["claude-b", "far"] == usage_refresh.RefreshStatus(
        account="claude-b",
        device="far",
        harness="claude",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=60.0,
        resets_at=int(usage_readings.iso_time(early_reset)),
        failure_reason="",
    )
    assert by_pair["codex-default", "far"] == usage_refresh.RefreshStatus(
        account="codex-default",
        device="far",
        harness="codex",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=70.0,
        resets_at=int(NOW) + 7200,
        failure_reason="",
    )
    assert by_pair["gemini-default", "far"] == usage_refresh.RefreshStatus(
        account="gemini-default",
        device="far",
        harness="gemini",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=90.0,
        resets_at=int(usage_readings.iso_time(RESET)),
        failure_reason="",
    )
    assert by_pair["cursor-default", "far"] == usage_refresh.RefreshStatus(
        account="cursor-default",
        device="far",
        harness="cursor",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=75.0,
        resets_at=int(NOW) + 7200,
        failure_reason="",
    )
    assert by_pair["claude-default", "pc"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="pc",
        harness="claude",
        refreshed_at=None,
        outcome="unreachable",
        headroom_pct=None,
        resets_at=None,
        failure_reason="no ssh_alias for claude on pc",
    )


def test_cursor_status_evaluates_stored_usage_record_without_reading_credentials(world) -> None:
    _, connection, _ = world
    transport = Transport()
    transport.usage["far-cursor-bot", None] = b'{"weekly": null, "why": "no login"}\n'
    refresh(world, transport, NOW)
    assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
        account="cursor-default",
        device="far",
        harness="cursor",
        refreshed_at=None,
        outcome="probe failed",
        headroom_pct=None,
        resets_at=None,
        failure_reason="no login",
    )

    recorded_at = NOW + 120
    resets_at = int(NOW) + 86400
    usage_readings.store(
        connection,
        harness="cursor",
        bot=usage_readings.EXTERNAL,
        device=usage_readings.EXTERNAL_DEVICE,
        job_id=usage_readings.EXTERNAL_JOB,
        readings=[usage_readings.Reading("seven_day", 0.35, resets_at, recorded_at)],
        account="cursor-default",
        own_login=False,
        source=usage_readings.SOURCES["cursor"],
    )
    connection.commit()

    transport.reads.clear()
    refresh(world, transport, NOW + 180)
    assert ("cursor-bot", "far-cursor-bot", None, b"") in transport.reads
    assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
        account="cursor-default",
        device="far",
        harness="cursor",
        refreshed_at=recorded_at,
        outcome="probe failed",
        headroom_pct=65.0,
        resets_at=resets_at,
        failure_reason="no login",
    )


def test_manual_cursor_record_between_refreshes_clears_staleness(world) -> None:
    _, connection, path = world
    transport = Transport()
    transport.usage["far-cursor-bot", None] = b'{"weekly": null, "why": "no login"}\n'
    refresh(world, transport, NOW)

    def cursor_stale(now: float) -> list[tuple[str, str, float | None]]:
        return [
            (item.account, item.device, item.refreshed_at)
            for item in usage_refresh.stale_accounts(connection, config_of(path), now)
            if item.harness == "cursor"
        ]

    assert cursor_stale(NOW) == [("cursor-default", "far", None)]

    usage_readings.store(
        connection,
        harness="cursor",
        bot=usage_readings.EXTERNAL,
        device=usage_readings.EXTERNAL_DEVICE,
        job_id=usage_readings.EXTERNAL_JOB,
        readings=[usage_readings.Reading("seven_day", 0.35, int(NOW) + 86400, NOW + 1)],
        account="cursor-default",
        own_login=False,
        source=usage_readings.SOURCES["cursor"],
    )
    connection.commit()

    assert cursor_stale(NOW + 2) == []
    assert cursor_stale(NOW + 1 + usage_refresh.STALE_SECONDS + 1) == [
        ("cursor-default", "far", NOW + 1)
    ]


def test_status_preserves_monotonic_refreshed_at_across_failures_and_older_codex_rollout(world) -> None:
    _, connection, _ = world
    transport = Transport()
    transport.usage["far-codex-bot", None] = live(12) + rollout(96)
    refresh(world, transport, NOW)

    initial = status_map(connection)
    assert initial["codex-default", "far"].refreshed_at == NOW
    assert initial["codex-default", "far"].headroom_pct == 88.0
    assert initial["claude-default", "far"].refreshed_at == NOW
    assert initial["claude-default", "far"].headroom_pct == 80.0
    assert initial["claude-b", "far"].refreshed_at == NOW
    assert initial["claude-b", "far"].headroom_pct == 60.0

    transport.status["far-claude-bot"] = framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE))
    transport.usage["far-claude-bot", None] = Exchanged(1, b"", "boom")
    transport.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + rollout(50)
    refresh(world, transport, NOW + 60)

    after = status_map(connection)
    assert after["codex-default", "far"] == usage_refresh.RefreshStatus(
        account="codex-default",
        device="far",
        harness="codex",
        refreshed_at=NOW,
        outcome="read",
        headroom_pct=88.0,
        resets_at=int(NOW) + 7200,
        failure_reason="",
    )
    assert after["claude-default", "far"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW,
        outcome="probe failed",
        headroom_pct=80.0,
        resets_at=int(usage_readings.iso_time(RESET)),
        failure_reason="ssh exit 1",
    )
    assert after["claude-b", "far"] == usage_refresh.RefreshStatus(
        account="claude-b",
        device="far",
        harness="claude",
        refreshed_at=NOW,
        outcome="signed-out",
        headroom_pct=60.0,
        resets_at=int(usage_readings.iso_time(RESET)),
        failure_reason="not logged in",
    )


def test_read_statuses_handles_missing_table_and_filters_malformed_rows_read_only(tmp_path: Path) -> None:
    db_path = tmp_path / "ro.db"
    with contextlib.closing(sqlite3.connect(db_path)) as writer:
        writer.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        writer.commit()

    with contextlib.closing(sqlite3.connect(db_path)) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert usage_refresh.read_statuses(reader) == []

    with contextlib.closing(sqlite3.connect(db_path)) as writer:
        writer.execute(f"""
            CREATE TABLE {usage_refresh.STATUS_TABLE} (
                account TEXT, device TEXT, harness TEXT, refreshed_at REAL,
                outcome TEXT, headroom_pct REAL, resets_at INTEGER, failure_reason TEXT
            )
        """)
        writer.executemany(
            f"INSERT INTO {usage_refresh.STATUS_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("claude-default", "far", "claude", NOW, "read", 75.5, int(NOW) + 3600, ""),
                ("bad-outcome", "far", "claude", NOW, "unknown", 50.0, None, ""),
                ("", "far", "claude", NOW, "read", 50.0, None, ""),
                ("bad-refreshed", "far", "claude", "not-a-float", "read", 50.0, None, ""),
                ("inf-refreshed", "far", "claude", float("inf"), "read", 50.0, None, ""),
                ("low-headroom", "far", "claude", NOW, "read", -0.1, None, ""),
                ("high-headroom", "far", "claude", NOW, "read", 100.1, None, ""),
                ("float-reset", "far", "claude", NOW, "read", 50.0, 123.5, ""),
                ("null-reason", "far", "claude", NOW, "probe failed", None, None, None),
            ],
        )
        writer.commit()

    with contextlib.closing(sqlite3.connect(db_path)) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert usage_refresh.read_statuses(reader) == [
            usage_refresh.RefreshStatus(
                account="claude-default",
                device="far",
                harness="claude",
                refreshed_at=NOW,
                outcome="read",
                headroom_pct=75.5,
                resets_at=int(NOW) + 3600,
                failure_reason="",
            )
        ]


STALE_MACHINES = """\
accounts:
  - {id: claude-b, harness: claude, signed_in_on: [far]}
  - {id: claude-paused, harness: claude, signed_in_on: [far], paused: true}
devices:
  - name: pc
    local: true
    slot_max: 4
    home: /home/{bot}
    harnesses: {claude: claude-bot}
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses: {claude: claude-bot, codex: codex-bot, cursor: cursor-bot, gemini: gemini-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: far-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: disabled-box
    tailscale_name: disabled.example.ts.net
    enabled: false
    slot_max: 4
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: disabled-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: stub
    tailscale_name: REPLACE_WITH_HOST
    slot_max: 4
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: stub-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""


def test_stale_accounts_enforces_exact_age_boundary_filters_and_live_readings(tmp_path: Path) -> None:
    machines_path = tmp_path / "machines.yml"
    machines_path.write_text(STALE_MACHINES, encoding="utf-8")
    config = config_of(machines_path)
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: NOW)

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        initial = usage_refresh.stale_accounts(reader, config, NOW)
    assert [(item.account, item.device, item.harness, item.refreshed_at, item.age_seconds, item.outcome)
            for item in initial] == [
        ("claude-b", "far", "claude", None, None, None),
        ("claude-default", "far", "claude", None, None, None),
        ("codex-default", "far", "codex", None, None, None),
        ("cursor-default", "far", "cursor", None, None, None),
        ("gemini-default", "far", "gemini", None, None, None),
    ]

    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")
    with contextlib.closing(queue.connect()) as writer:
        writer.execute(f"""
            CREATE TABLE IF NOT EXISTS {usage_refresh.STATUS_TABLE} (
                account TEXT NOT NULL, device TEXT NOT NULL, harness TEXT NOT NULL,
                refreshed_at REAL, outcome TEXT NOT NULL, headroom_pct REAL,
                resets_at INTEGER, failure_reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (account, device)
            )
        """)
        writer.executemany(
            f"INSERT INTO {usage_refresh.STATUS_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("claude-default", "far", "claude", NOW - 3600, "read", 80.0, int(NOW) + 3600, ""),
                ("claude-b", "far", "claude", NOW - 3601, "probe failed", 60.0, int(NOW) + 3600, "ssh exit 1"),
                ("codex-default", "far", "codex", NOW - 5000, "read", 50.0, int(NOW) + 3600, ""),
                ("gemini-default", "far", "gemini", NOW - 5000, "read", 90.0, int(NOW) + 3600, ""),
            ],
        )
        usage_readings.store(
            writer,
            harness="codex",
            bot="codex-bot",
            device="far",
            job_id="job-live",
            readings=[usage_readings.Reading("five_hour", 0.2, int(NOW) + 7200, NOW - 120)],
            account="codex-default",
        )
        usage_readings.store(
            writer,
            harness="gemini",
            bot="gemini-bot",
            device="far",
            job_id="job-missing",
            readings=[usage_readings.missing("five_hour", NOW - 60)],
            account="gemini-default",
        )
        writer.commit()

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        flagged = usage_refresh.stale_accounts(reader, config, NOW)
        assert flagged == [
            usage_refresh.StaleAccount(
                account="claude-b",
                device="far",
                harness="claude",
                refreshed_at=NOW - 3601,
                age_seconds=3601.0,
                outcome="probe failed",
                failure_reason="ssh exit 1",
            ),
            usage_refresh.StaleAccount(
                account="cursor-default",
                device="far",
                harness="cursor",
                refreshed_at=None,
                age_seconds=None,
                outcome=None,
                failure_reason="",
            ),
            usage_refresh.StaleAccount(
                account="gemini-default",
                device="far",
                harness="gemini",
                refreshed_at=NOW - 5000,
                age_seconds=5000.0,
                outcome="read",
                failure_reason="",
            ),
        ]
        refused = usage_refresh.stale_accounts(reader, config, NOW, refused_harnesses={"gemini"})
        assert [item.account for item in refused] == ["claude-b", "cursor-default"]


def test_failure_reason_sanitizes_secrets_and_never_stores_canary_bytes(
    world, monkeypatch, capsys, caplog
) -> None:
    queue, connection, path = world
    canary_tokens = [
        "ghp_CanaryGitHubToken99887766",
        "sk-CanaryOpenAIKey55443322",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJjYW5hcnkifQ.CanarySig11",
        "AIzaSyCanaryGoogleKey001122",
        "ya29.CanaryOAuthToken3344",
        "xoxb-Canary-Slack-Token",
        "lin_api_CanaryLinearKey",
        "github_pat_CanaryPatToken",
        "CanaryBearerSecret",
        "CanaryBasicSecret",
        "CanaryAssignedSecret",
        "CanaryApiKeyVal",
        "canary.user@secret.example.com",
        "https://secret.example.com/private/path?k=1",
        "ssh://secret.example.com/repo",
        "MIIECanaryPemBodyPayload",
        "MIIECanaryLonePemPayload",
    ]
    dirty_samples = [
        "err ghp_CanaryGitHubToken99887766 sk-CanaryOpenAIKey55443322",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJjYW5hcnkifQ.CanarySig11 AIzaSyCanaryGoogleKey001122 ya29.CanaryOAuthToken3344",
        "slack xoxb-Canary-Slack-Token lin_api_CanaryLinearKey github_pat_CanaryPatToken",
        "auth Bearer CanaryBearerSecret and Basic CanaryBasicSecret",
        "env token=CanaryAssignedSecret api_key:CanaryApiKeyVal",
        "contact canary.user@secret.example.com at https://secret.example.com/private/path?k=1 or ssh://secret.example.com/repo",
        "pem -----BEGIN PRIVATE KEY-----\nMIIECanaryPemBodyPayload\n-----END PRIVATE KEY----- after",
        "lone -----BEGIN RSA PRIVATE KEY-----\nMIIECanaryLonePemPayload",
        "ctrl\x00\x07\t\n  " + "x" * 220,
    ]
    preserved_diagnostics = [
        "gh auth missing or expired",
        "live: timed out; rollout: no reading in the reply",
        "the Cursor CLI reports no usage without reading its login token; "
        "record its weekly usage with orch usage record",
    ]

    refresh(world, Transport(), NOW)
    for idx, raw in enumerate(dirty_samples):
        connection.execute(
            f"INSERT OR REPLACE INTO {usage_refresh.STATUS_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (f"acct-dirty-{idx}", "far", "claude", None, "probe failed", None, None, raw),
        )
    for idx, diag in enumerate(preserved_diagnostics):
        connection.execute(
            f"INSERT OR REPLACE INTO {usage_refresh.STATUS_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (f"acct-clean-{idx}", "far", "claude", None, "probe failed", None, None, diag),
        )
    connection.commit()

    by_account = {row.account: row.failure_reason for row in usage_refresh.read_statuses(connection)}
    for idx in range(len(dirty_samples)):
        reason = by_account[f"acct-dirty-{idx}"]
        assert len(reason) <= usage_refresh.FAILURE_REASON_MAX
        assert re.fullmatch(r"[A-Za-z0-9 ._:/()=,;-]*", reason), reason
        for canary in canary_tokens:
            assert canary not in reason, (canary, reason)
    for idx, diag in enumerate(preserved_diagnostics):
        assert by_account[f"acct-clean-{idx}"] == diag

    connection.execute(f"DELETE FROM {usage_refresh.STATUS_TABLE}")
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    leaked = "probe failed: Bearer CanaryLiveBearer999 token=CanaryLiveAssign888 https://canary.invalid/x"

    def leaking_read(*_args, **_kwargs):
        raise usage_refresh.ProbeFailed(leaked)

    monkeypatch.setattr(usage_refresh, "_read", leaking_read)
    monkeypatch.setattr(ops_command, "SshTransport", Transport)
    monkeypatch.setattr(time, "time", lambda: NOW + 60)
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: "owner/factory")
    assert cli.main(["usage", "refresh", "--db", str(queue.path), "--machines", str(path)]) == 0
    captured = capsys.readouterr()
    log_and_cli_output = captured.out + captured.err + caplog.text

    stored_reason = status_map(connection)["claude-default", "far"].failure_reason
    for token in ("CanaryLiveBearer999", "CanaryLiveAssign888", "canary.invalid"):
        assert token not in stored_reason
        assert token not in log_and_cli_output
        for suffix in ("", "-wal", "-shm"):
            db_file = Path(f"{queue.path}{suffix}")
            if db_file.exists():
                assert token.encode() not in db_file.read_bytes(), db_file


def test_missing_numeric_usage_readings_never_count_as_fresh(world, tmp_path: Path) -> None:
    queue, connection, path = world
    config = config_of(path)
    unavailable = Path(__file__).parent / "fixtures" / "usage" / "claude-2.1.322-get_usage-unavailable.jsonl"
    empty_claude = json.dumps({
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": "orch-usage",
            "response": {"rate_limits_available": True, "rate_limits": {}},
        },
    }).encode() + b"\n"
    null_codex_rollout = json.dumps({"rate_limits": None, "timestamp": "2027-01-15T07:00:00Z"}).encode() + b"\n"
    empty_gemini = json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": []}]}},
    }).encode()

    transport = Transport()
    transport.usage["far-claude-bot", None] = unavailable.read_bytes()
    transport.usage["far-claude-bot", "claude-b"] = empty_claude
    transport.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + null_codex_rollout
    transport.usage["far-gemini-bot", None] = empty_gemini

    results = refresh(world, transport, NOW)
    rows = stored(connection)
    assert rows[("claude-default", "far", "five_hour")][2] is None
    assert rows[("claude-default", "far", "seven_day")][2] is None
    assert usage_readings.freshness_by_pair(usage_readings.stored(connection) or [], NOW)[
        "claude-default", "far"
    ].state == "no reading"

    expected_codex_detail = f"live: timed out; rollout: {usage_refresh.NO_READING}"
    assert {
        key: (results[key].outcome, results[key].detail)
        for key in (("claude-default", "far"), ("claude-b", "far"), ("codex-default", "far"), ("gemini-default", "far"))
    } == {
        ("claude-default", "far"): ("probe failed", usage_refresh.NO_READING),
        ("claude-b", "far"): ("probe failed", usage_refresh.NO_READING),
        ("codex-default", "far"): ("probe failed", expected_codex_detail),
        ("gemini-default", "far"): ("probe failed", usage_refresh.NO_READING),
    }
    statuses = status_map(connection)
    assert statuses["claude-default", "far"] == usage_refresh.RefreshStatus(
        "claude-default", "far", "claude", None, "probe failed", None, None, usage_refresh.NO_READING
    )
    assert statuses["claude-b", "far"] == usage_refresh.RefreshStatus(
        "claude-b", "far", "claude", None, "probe failed", None, None, usage_refresh.NO_READING
    )
    assert statuses["codex-default", "far"] == usage_refresh.RefreshStatus(
        "codex-default", "far", "codex", None, "probe failed", None, None, expected_codex_detail
    )
    assert statuses["gemini-default", "far"] == usage_refresh.RefreshStatus(
        "gemini-default", "far", "gemini", None, "probe failed", None, None, usage_refresh.NO_READING
    )

    expected_pairs = {("claude-default", "far"), ("claude-b", "far"), ("codex-default", "far"), ("gemini-default", "far")}
    assert {(item.account, item.device) for item in usage_refresh.stale_accounts(connection, config, NOW)} == expected_pairs
    broken = machine.broken_items(health.report_json(health.load_report(queue.path, NOW, machines=config), NOW))
    assert {(item["what"], item["device"]) for item in broken} >= {
        (f"{health.ACCOUNT_USAGE} · {account}", "far")
        for account in ("claude-default", "claude-b", "codex-default", "gemini-default")
    }

    preserve_dir = tmp_path / "preserve"
    (preserve_dir / "state").mkdir(parents=True)
    preserve_queue = SQLiteJobQueue(preserve_dir / "state" / "d.db", clock=lambda: NOW)
    usage_readings.migrate(preserve_queue.path, preserve_queue.connect, directory=preserve_dir / "backups")
    with contextlib.closing(preserve_queue.connect()) as preserve_conn:
        preserve_world = (preserve_queue, preserve_conn, path)
        refresh(preserve_world, Transport(), NOW - 4000)

        later = Transport()
        later.usage["far-claude-bot", None] = unavailable.read_bytes()
        refresh(preserve_world, later, NOW)

        assert status_map(preserve_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW - 4000,
            outcome="probe failed",
            headroom_pct=80.0,
            resets_at=int(usage_readings.iso_time(RESET)),
            failure_reason=usage_refresh.NO_READING,
        )
        stale_by_pair = {
            (item.account, item.device): item for item in usage_refresh.stale_accounts(preserve_conn, config, NOW)
        }
        assert stale_by_pair["claude-default", "far"] == usage_refresh.StaleAccount(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW - 4000,
            age_seconds=4000.0,
            outcome="probe failed",
            failure_reason=usage_refresh.NO_READING,
        )


def test_cursor_status_reads_manual_record_regardless_of_auth_outcome(tmp_path: Path, monkeypatch) -> None:
    from tests.test_usage_record import record as record_usage

    machines = """\
accounts:
  - {id: cursor-default, harness: cursor}
  - {id: cursor-b, harness: cursor}
devices:
  - name: pc
    local: true
    slot_max: 4
    home: /home/{bot}
    harnesses: {cursor: cursor-bot}
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses: {cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: far-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
  - name: far2
    tailscale_name: far2.example.ts.net
    slot_max: 4
    harnesses: {cursor: {bot: cursor-bot, account: cursor-b}}
    workdir_root: /home/{bot}/work
    ssh_alias: far2-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""
    path = tmp_path / "machines.yml"
    path.write_text(machines, encoding="utf-8")
    config = config_of(path)
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: NOW)
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")

    resets_at = int(NOW) + 86400
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert record_usage(
        queue.path,
        path,
        account="cursor-default",
        window="weekly",
        used=0.35,
        resets_at=resets_at,
        observed_at=int(NOW),
    ) == 0

    cursor_b_ok = json.dumps(
        {"status": "authenticated", "isAuthenticated": True, "userInfo": {"userId": 99}}
    ).encode()
    with contextlib.closing(queue.connect()) as connection:
        transport = Transport()
        transport.status["far-cursor-bot"] = Exchanged(SSH_UNREACHABLE, b"", "down")
        transport.status["far2-cursor-bot"] = framed((0, 0, cursor_b_ok))
        unreachable_results = usage_refresh.run(connection, config, transport, NOW + 30, None)
        assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            "cursor-default", "far", "cursor", float(int(NOW)), "unreachable", 65.0, resets_at, account_doctor.SSH_DOWN
        )
        assert status_map(connection)["cursor-default", "pc"] == usage_refresh.RefreshStatus(
            "cursor-default",
            "pc",
            "cursor",
            float(int(NOW)),
            "unreachable",
            65.0,
            resets_at,
            "no ssh_alias for cursor on pc",
        )
        reported_pairs = {
            (pair.account, pair.device): pair
            for pair in usage_refresh.report(unreachable_results, usage_readings.stored(connection) or [], NOW + 30)
        }
        assert (
            reported_pairs["cursor-default", "far"].seven_day,
            reported_pairs["cursor-default", "far"].reading_age,
            reported_pairs["cursor-default", "far"].source,
        ) == (0.35, 30, "usage record")

        unauth = json.dumps({"status": "unauthenticated"}).encode()
        transport.status["far-cursor-bot"] = framed((0, 0, unauth))
        usage_refresh.run(connection, config, transport, NOW + 60, None)
        assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            "cursor-default",
            "far",
            "cursor",
            float(int(NOW)),
            "signed-out",
            65.0,
            resets_at,
            account_doctor.NOT_LOGGED_IN,
        )

        transport.status["far-cursor-bot"] = framed((0, 0, CURSOR_SIGNED_IN))
        transport.status["far2-cursor-bot"] = framed((0, 0, CURSOR_SIGNED_IN))
        usage_refresh.run(connection, config, transport, NOW + 90, None)
        assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            "cursor-default",
            "far",
            "cursor",
            float(int(NOW)),
            "mismatch",
            65.0,
            resets_at,
            account_doctor.SHARED_IDENTITY.format("cursor-b"),
        )
        assert status_map(connection)["cursor-b", "far2"] == usage_refresh.RefreshStatus(
            "cursor-b",
            "far2",
            "cursor",
            None,
            "mismatch",
            None,
            None,
            account_doctor.SHARED_IDENTITY.format("cursor-default"),
        )


def test_stale_accounts_respects_live_settings_effective_switches(tmp_path: Path) -> None:
    dashboard_path = tmp_path / "dashboard-machines.yml"
    dashboard_path.write_text(STALE_MACHINES, encoding="utf-8")
    dashboard_config = config_of(dashboard_path)
    poller_path = tmp_path / "poller-machines.yml"
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: NOW)

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert [item.account for item in usage_refresh.stale_accounts(reader, dashboard_config, NOW)] == [
            "claude-b",
            "claude-default",
            "codex-default",
            "cursor-default",
            "gemini-default",
        ]

    poller_path.write_text(
        STALE_MACHINES.replace(
            "- {id: claude-b, harness: claude, signed_in_on: [far]}",
            "- {id: claude-b, harness: claude, signed_in_on: [far], paused: true}",
        ),
        encoding="utf-8",
    )
    with contextlib.closing(queue.connect()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        live_settings.adopted(writer, poller_path)
        live_settings.recorded(writer, dashboard_path)
        writer.commit()

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert [item.account for item in usage_refresh.stale_accounts(reader, dashboard_config, NOW)] == [
            "claude-default",
            "codex-default",
            "cursor-default",
            "gemini-default",
        ]

    poller_path.write_text(
        STALE_MACHINES.replace(
            "accounts:\n",
            "accounts:\n  - {id: claude-default, harness: claude, paused: true}\n",
        ),
        encoding="utf-8",
    )
    with contextlib.closing(queue.connect()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        live_settings.adopted(writer, poller_path)
        live_settings.recorded(writer, dashboard_path)
        writer.commit()

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert [item.account for item in usage_refresh.stale_accounts(reader, dashboard_config, NOW)] == [
            "claude-b",
            "codex-default",
            "cursor-default",
            "gemini-default",
        ]

    poller_path.write_text(
        STALE_MACHINES.replace(
            "  - name: far\n",
            "  - name: far\n    enabled: false\n",
        ),
        encoding="utf-8",
    )
    with contextlib.closing(queue.connect()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        live_settings.adopted(writer, poller_path)
        live_settings.recorded(writer, dashboard_path)
        writer.commit()

    with contextlib.closing(queue.connect()) as reader:
        reader.execute("PRAGMA query_only = ON")
        assert usage_refresh.stale_accounts(reader, dashboard_config, NOW) == []


def _fresh_world(tmp_path: Path, name: str, machines_path: Path) -> tuple[SQLiteJobQueue, sqlite3.Connection, Path]:
    base = tmp_path / name
    (base / "state").mkdir(parents=True)
    queue = SQLiteJobQueue(base / "state" / "d.db", clock=lambda: NOW)
    usage_readings.migrate(queue.path, queue.connect, directory=base / "backups")
    return queue, queue.connect(), machines_path


def test_failed_refresh_preserves_recent_job_reading_freshness_until_staleness_cutoff(world) -> None:
    queue, connection, path = world
    config = config_of(path)
    unavailable = (
        Path(__file__).parent / "fixtures" / "usage" / "claude-2.1.322-get_usage-unavailable.jsonl"
    ).read_bytes()
    resets_at = int(NOW) + 7200

    refresh(world, Transport(), NOW - 4000)
    usage_readings.store(
        connection,
        harness="claude",
        bot="claude-bot",
        device="far",
        job_id="job-recent",
        readings=[usage_readings.Reading("five_hour", 0.45, resets_at, NOW - 60)],
        account="claude-default",
    )
    connection.commit()

    assert ("claude-default", "far") not in {
        (item.account, item.device) for item in usage_refresh.stale_accounts(connection, config, NOW)
    }
    broken_before = machine.broken_items(health.report_json(health.load_report(queue.path, NOW, machines=config), NOW))
    assert (f"{health.ACCOUNT_USAGE} · claude-default", "far") not in {
        (item["what"], item["device"]) for item in broken_before
    }

    failing = Transport()
    failing.usage["far-claude-bot", None] = unavailable
    refresh(world, failing, NOW)

    assert stored(connection)[("claude-default", "far", "five_hour")][2] is None
    assert usage_readings.freshness_by_pair(usage_readings.stored(connection) or [], NOW)[
        "claude-default", "far"
    ].state == "no reading"
    assert status_map(connection)["claude-default", "far"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW - 60,
        outcome="probe failed",
        headroom_pct=55.0,
        resets_at=resets_at,
        failure_reason=usage_refresh.NO_READING,
    )
    assert ("claude-default", "far") not in {
        (item.account, item.device) for item in usage_refresh.stale_accounts(connection, config, NOW)
    }
    broken_at_now = machine.broken_items(health.report_json(health.load_report(queue.path, NOW, machines=config), NOW))
    assert (f"{health.ACCOUNT_USAGE} · claude-default", "far") not in {
        (item["what"], item["device"]) for item in broken_at_now
    }

    refresh(world, failing, NOW + 1800)
    assert status_map(connection)["claude-default", "far"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW - 60,
        outcome="probe failed",
        headroom_pct=55.0,
        resets_at=resets_at,
        failure_reason=usage_refresh.NO_READING,
    )
    assert ("claude-default", "far") not in {
        (item.account, item.device) for item in usage_refresh.stale_accounts(connection, config, NOW + 1800)
    }

    stale_after = {
        (item.account, item.device): item for item in usage_refresh.stale_accounts(connection, config, NOW + 3600)
    }
    assert stale_after["claude-default", "far"] == usage_refresh.StaleAccount(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW - 60,
        age_seconds=3660.0,
        outcome="probe failed",
        failure_reason=usage_refresh.NO_READING,
    )
    broken_after = machine.broken_items(
        health.report_json(health.load_report(queue.path, NOW + 3600, machines=config), NOW + 3600)
    )
    assert (f"{health.ACCOUNT_USAGE} · claude-default", "far") in {
        (item["what"], item["device"]) for item in broken_after
    }


def test_failed_and_older_refreshes_preserve_recent_readings_across_harnesses_and_edge_paths(
    world, tmp_path: Path
) -> None:
    _, connection, path = world
    config = config_of(path)
    unavailable = (
        Path(__file__).parent / "fixtures" / "usage" / "claude-2.1.322-get_usage-unavailable.jsonl"
    ).read_bytes()
    empty_claude = json.dumps({
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": "orch-usage",
            "response": {"rate_limits_available": True, "rate_limits": {}},
        },
    }).encode() + b"\n"
    null_codex_rollout = json.dumps({"rate_limits": None, "timestamp": "2027-01-15T07:59:30Z"}).encode() + b"\n"
    empty_gemini = json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": []}]}},
    }).encode()
    resets_at = int(NOW) + 7200

    refresh(world, Transport(), NOW - 4000)
    for harness, bot, account, own_login, used in (
        ("claude", "claude-bot", "claude-b", False, 0.55),
        ("codex", "codex-bot", "codex-default", True, 0.35),
        ("gemini", "gemini-bot", "gemini-default", True, 0.25),
    ):
        usage_readings.store(
            connection,
            harness=harness,
            bot=bot,
            device="far",
            job_id=f"job-{account}",
            readings=[usage_readings.Reading("five_hour", used, resets_at, NOW - 60)],
            account=account,
            own_login=own_login,
        )
    connection.commit()

    failing = Transport()
    failing.usage["far-claude-bot", "claude-b"] = empty_claude
    failing.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + null_codex_rollout
    failing.usage["far-gemini-bot", None] = empty_gemini
    refresh(world, failing, NOW)

    rows = stored(connection)
    statuses = status_map(connection)
    expected_codex_reason = f"live: timed out; rollout: {usage_refresh.NO_READING}"
    for account, harness, headroom, reason in (
        ("claude-b", "claude", 45.0, usage_refresh.NO_READING),
        ("codex-default", "codex", 65.0, expected_codex_reason),
        ("gemini-default", "gemini", 75.0, usage_refresh.NO_READING),
    ):
        assert rows[(account, "far", "five_hour")][2] is None
        assert statuses[account, "far"] == usage_refresh.RefreshStatus(
            account=account,
            device="far",
            harness=harness,
            refreshed_at=NOW - 60,
            outcome="probe failed",
            headroom_pct=headroom,
            resets_at=resets_at,
            failure_reason=reason,
        )
    assert usage_refresh.stale_accounts(connection, config, NOW) == []

    rollout_queue, rollout_conn, _ = _fresh_world(tmp_path, "older-rollout", path)
    with contextlib.closing(rollout_conn):
        rollout_world = (rollout_queue, rollout_conn, path)
        refresh(rollout_world, Transport(), NOW - 4000)
        usage_readings.store(
            rollout_conn,
            harness="codex",
            bot="codex-bot",
            device="far",
            job_id="job-codex",
            readings=[usage_readings.Reading("five_hour", 0.35, resets_at, NOW - 60)],
            account="codex-default",
        )
        rollout_conn.commit()
        older_rollout = Transport()
        older_rollout.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + rollout(50)
        refresh(rollout_world, older_rollout, NOW)
        rollout_pair = _pair_readings(rollout_conn, "codex-default", "far")
        assert round(usage_readings.headroom(rollout_pair, NOW) * 100, 2) == 50.0
        assert status_map(rollout_conn)["codex-default", "far"] == usage_refresh.RefreshStatus(
            account="codex-default",
            device="far",
            harness="codex",
            refreshed_at=NOW - 60,
            outcome="read",
            headroom_pct=50.0,
            resets_at=int(NOW) + 3600,
            failure_reason="",
        )
        assert ("codex-default", "far") not in {
            (item.account, item.device) for item in usage_refresh.stale_accounts(rollout_conn, config, NOW)
        }

    truly_older_queue, truly_older_conn, _ = _fresh_world(tmp_path, "truly-older-rollout", path)
    with contextlib.closing(truly_older_conn):
        truly_older_world = (truly_older_queue, truly_older_conn, path)
        refresh(truly_older_world, Transport(), NOW - 3000)
        usage_readings.store(
            truly_older_conn,
            harness="codex",
            bot="codex-bot",
            device="far",
            job_id="job-codex-newer",
            readings=[usage_readings.Reading("five_hour", 0.35, resets_at, NOW - 60)],
            account="codex-default",
        )
        truly_older_conn.commit()
        truly_older_rollout = Transport()
        truly_older_rollout.usage["far-codex-bot", None] = b'{"rateLimits": null, "why": "timed out"}\n' + rollout(50)
        refresh(truly_older_world, truly_older_rollout, NOW)
        assert status_map(truly_older_conn)["codex-default", "far"] == usage_refresh.RefreshStatus(
            account="codex-default",
            device="far",
            harness="codex",
            refreshed_at=NOW - 60,
            outcome="read",
            headroom_pct=65.0,
            resets_at=resets_at,
            failure_reason="",
        )
        assert ("codex-default", "far") not in {
            (item.account, item.device) for item in usage_refresh.stale_accounts(truly_older_conn, config, NOW)
        }

    brand_new_queue, brand_new_conn, _ = _fresh_world(tmp_path, "brand-new", path)
    with contextlib.closing(brand_new_conn):
        brand_new_world = (brand_new_queue, brand_new_conn, path)
        usage_readings.store(
            brand_new_conn,
            harness="claude",
            bot="claude-bot",
            device="far",
            job_id="job-first",
            readings=[usage_readings.Reading("five_hour", 0.45, resets_at, NOW - 60)],
            account="claude-default",
        )
        brand_new_conn.commit()
        brand_new_failing = Transport()
        brand_new_failing.usage["far-claude-bot", None] = unavailable
        refresh(brand_new_world, brand_new_failing, NOW)
        assert status_map(brand_new_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW - 60,
            outcome="probe failed",
            headroom_pct=55.0,
            resets_at=resets_at,
            failure_reason=usage_refresh.NO_READING,
        )
        assert ("claude-default", "far") not in {
            (item.account, item.device) for item in usage_refresh.stale_accounts(brand_new_conn, config, NOW)
        }

    non_writing_queue, non_writing_conn, _ = _fresh_world(tmp_path, "non-writing", path)
    with contextlib.closing(non_writing_conn):
        non_writing_world = (non_writing_queue, non_writing_conn, path)
        refresh(non_writing_world, Transport(), NOW - 4000)
        usage_readings.store(
            non_writing_conn,
            harness="claude",
            bot="claude-bot",
            device="far",
            job_id="job-default",
            readings=[usage_readings.Reading("five_hour", 0.45, resets_at, NOW - 60)],
            account="claude-default",
        )
        usage_readings.store(
            non_writing_conn,
            harness="claude",
            bot="claude-bot",
            device="far",
            job_id="job-side",
            readings=[usage_readings.Reading("five_hour", 0.55, resets_at, NOW - 60)],
            account="claude-b",
            own_login=False,
        )
        non_writing_conn.commit()

        non_writing = Transport()
        non_writing.status["far-claude-bot"] = framed((0, 0, claude_reply()), (1, 1, SIGNED_OUT_CLAUDE))
        non_writing.usage["far-claude-bot", None] = Exchanged(1, b"", "boom")
        refresh(non_writing_world, non_writing, NOW)
        assert status_map(non_writing_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW - 60,
            outcome="probe failed",
            headroom_pct=55.0,
            resets_at=resets_at,
            failure_reason="ssh exit 1",
        )
        assert status_map(non_writing_conn)["claude-b", "far"] == usage_refresh.RefreshStatus(
            account="claude-b",
            device="far",
            harness="claude",
            refreshed_at=NOW - 60,
            outcome="signed-out",
            headroom_pct=45.0,
            resets_at=resets_at,
            failure_reason="not logged in",
        )

        later_unavailable = Transport()
        later_unavailable.usage["far-claude-bot", None] = unavailable
        later_unavailable.usage["far-claude-bot", "claude-b"] = empty_claude
        refresh(non_writing_world, later_unavailable, NOW + 60)
        assert status_map(non_writing_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW - 60,
            outcome="probe failed",
            headroom_pct=55.0,
            resets_at=resets_at,
            failure_reason=usage_refresh.NO_READING,
        )
        assert status_map(non_writing_conn)["claude-b", "far"] == usage_refresh.RefreshStatus(
            account="claude-b",
            device="far",
            harness="claude",
            refreshed_at=NOW - 60,
            outcome="probe failed",
            headroom_pct=45.0,
            resets_at=resets_at,
            failure_reason=usage_refresh.NO_READING,
        )
        assert usage_refresh.stale_accounts(non_writing_conn, config, NOW + 60) == []


def _rate_limit_event(window: str, utilization: float, resets_at: int) -> dict[str, object]:
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "unifiedWindows": {
                window: {"utilization": utilization, "resetsAt": resets_at},
            }
        },
    }


def _pair_readings(connection: sqlite3.Connection, account: str, device: str) -> list[usage_readings.Reading]:
    return [
        reading
        for row in usage_readings.stored(connection) or ()
        if (row.account, row.device) == (account, device) and (reading := row.reading()) is not None
    ]


def test_refresh_status_summarizes_tightest_window_across_concurrent_partial_updates(
    world, tmp_path: Path
) -> None:
    queue, connection, path = world
    five_hour_reset = "2027-01-15T10:00:00Z"
    seven_day_reset = "2027-01-20T10:00:00Z"

    class ConcurrentTransport(Transport):
        def __init__(self, on_default_claude) -> None:
            super().__init__()
            self._on_default_claude = on_default_claude
            self._fired = False

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            alias, script = argv[-2], argv[-1]
            if (
                not self._fired
                and "ORCH-ACCOUNTS-BEGIN" not in script
                and alias == "far-claude-bot"
                and ".factory-accounts/" not in script
            ):
                self._fired = True
                self._on_default_claude()
            return super().exchange(argv, timeout=timeout, input=input)

    def commit_five_hour_event() -> None:
        with contextlib.closing(queue.connect()) as writer:
            usage_readings.store(
                writer,
                harness="claude",
                bot="claude-bot",
                device="far",
                job_id="job-event-5h",
                readings=usage_readings.parse_rate_limit_event(
                    _rate_limit_event("five_hour", 0.35, int(NOW) + 7200), NOW + 1
                ),
                account="claude-default",
            )
            writer.commit()

    transport = ConcurrentTransport(commit_five_hour_event)
    transport.usage["far-claude-bot", None] = get_usage_windows((30, five_hour_reset), (97, seven_day_reset))
    refresh(world, transport, NOW)

    rows = stored(connection)
    assert rows["claude-default", "far", "five_hour"][2:] == (0.35, NOW + 1)
    assert rows["claude-default", "far", "seven_day"][2:] == (0.97, NOW)
    pair_rows = _pair_readings(connection, "claude-default", "far")
    expected_headroom = round(usage_readings.headroom(pair_rows, NOW + 1) * 100, 2)
    assert expected_headroom == 3.0
    assert status_map(connection)["claude-default", "far"] == usage_refresh.RefreshStatus(
        account="claude-default",
        device="far",
        harness="claude",
        refreshed_at=NOW + 1,
        outcome="read",
        headroom_pct=expected_headroom,
        resets_at=int(usage_readings.iso_time(seven_day_reset)),
        failure_reason="",
    )

    sym_queue, sym_conn, _ = _fresh_world(tmp_path, "symmetric-7d", path)
    with contextlib.closing(sym_conn):
        sym_world = (sym_queue, sym_conn, path)

        def commit_seven_day_event() -> None:
            with contextlib.closing(sym_queue.connect()) as writer:
                usage_readings.store(
                    writer,
                    harness="claude",
                    bot="claude-bot",
                    device="far",
                    job_id="job-event-7d",
                    readings=usage_readings.parse_rate_limit_event(
                        _rate_limit_event("seven_day", 0.25, int(NOW) + 86400), NOW + 1
                    ),
                    account="claude-default",
                )
                writer.commit()

        sym_transport = ConcurrentTransport(commit_seven_day_event)
        sym_transport.usage["far-claude-bot", None] = get_usage_windows((90, five_hour_reset), (20, seven_day_reset))
        refresh(sym_world, sym_transport, NOW)

        sym_rows = stored(sym_conn)
        assert sym_rows["claude-default", "far", "five_hour"][2:] == (0.9, NOW)
        assert sym_rows["claude-default", "far", "seven_day"][2:] == (0.25, NOW + 1)
        sym_pair = _pair_readings(sym_conn, "claude-default", "far")
        assert round(usage_readings.headroom(sym_pair, NOW + 1) * 100, 2) == 10.0
        assert status_map(sym_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW + 1,
            outcome="read",
            headroom_pct=10.0,
            resets_at=int(usage_readings.iso_time(five_hour_reset)),
            failure_reason="",
        )

    cursor_queue, cursor_conn, _ = _fresh_world(tmp_path, "cursor-mixed", path)
    with contextlib.closing(cursor_conn):
        cursor_world = (cursor_queue, cursor_conn, path)
        five_reset_epoch = int(NOW) + 7200
        seven_reset_epoch = int(NOW) + 86400
        usage_readings.store(
            cursor_conn,
            harness="cursor",
            bot="cursor-bot",
            device="far",
            job_id="job-cursor-own",
            readings=[usage_readings.Reading("five_hour", 0.20, five_reset_epoch, NOW)],
            account="cursor-default",
        )
        usage_readings.store(
            cursor_conn,
            harness="cursor",
            bot="cursor-bot",
            device=usage_readings.EXTERNAL_DEVICE,
            job_id="job-cursor-ext",
            readings=[usage_readings.Reading("seven_day", 0.85, seven_reset_epoch, NOW - 60)],
            account="cursor-default",
            source="usage record",
        )
        cursor_conn.commit()
        cursor_transport = Transport()
        cursor_transport.usage["far-cursor-bot", None] = b'{"weekly": null, "why": "no login"}\n'
        refresh(cursor_world, cursor_transport, NOW)
        assert status_map(cursor_conn)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            account="cursor-default",
            device="far",
            harness="cursor",
            refreshed_at=NOW,
            outcome="probe failed",
            headroom_pct=15.0,
            resets_at=seven_reset_epoch,
            failure_reason="no login",
        )

    unavail_queue, unavail_conn, _ = _fresh_world(tmp_path, "concurrent-unavailable", path)
    with contextlib.closing(unavail_conn):
        unavail_world = (unavail_queue, unavail_conn, path)
        seed_transport = Transport()
        seed_transport.usage["far-claude-bot", None] = get_usage_windows((20, five_hour_reset), (80, seven_day_reset))
        refresh(unavail_world, seed_transport, NOW - 4000)

        unavailable = (
            Path(__file__).parent / "fixtures" / "usage" / "claude-2.1.322-get_usage-unavailable.jsonl"
        ).read_bytes()
        event_reset = int(NOW) + 7200

        def commit_newer_five_hour_during_unavailable() -> None:
            with contextlib.closing(unavail_queue.connect()) as writer:
                usage_readings.store(
                    writer,
                    harness="claude",
                    bot="claude-bot",
                    device="far",
                    job_id="job-event-unavail",
                    readings=usage_readings.parse_rate_limit_event(
                        _rate_limit_event("five_hour", 0.45, event_reset), NOW + 1
                    ),
                    account="claude-default",
                )
                writer.commit()

        unavail_transport = ConcurrentTransport(commit_newer_five_hour_during_unavailable)
        unavail_transport.usage["far-claude-bot", None] = unavailable
        refresh(unavail_world, unavail_transport, NOW)

        unavail_rows = stored(unavail_conn)
        assert unavail_rows["claude-default", "far", "five_hour"][2:] == (0.45, NOW + 1)
        assert unavail_rows["claude-default", "far", "seven_day"][2:] == (None, NOW)
        assert status_map(unavail_conn)["claude-default", "far"] == usage_refresh.RefreshStatus(
            account="claude-default",
            device="far",
            harness="claude",
            refreshed_at=NOW + 1,
            outcome="probe failed",
            headroom_pct=55.0,
            resets_at=event_reset,
            failure_reason=usage_refresh.NO_READING,
        )


def test_stale_accounts_uses_consistent_snapshot_across_concurrent_writes(
    world, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, connection, path = world
    config = config_of(path)
    unavailable = (
        Path(__file__).parent / "fixtures" / "usage" / "claude-2.1.322-get_usage-unavailable.jsonl"
    ).read_bytes()
    resets_at = int(NOW) + 7200

    refresh(world, Transport(), NOW - 4000)
    usage_readings.store(
        connection,
        harness="claude",
        bot="claude-bot",
        device="far",
        job_id="job-recent",
        readings=[usage_readings.Reading("five_hour", 0.45, resets_at, NOW - 60)],
        account="claude-default",
    )
    connection.commit()

    real_read_statuses = usage_refresh.read_statuses
    interleaved = False

    def read_statuses_then_fail_refresh(conn: sqlite3.Connection) -> list[usage_refresh.RefreshStatus]:
        nonlocal interleaved
        result = real_read_statuses(conn)
        if not interleaved:
            interleaved = True
            failing = Transport()
            failing.usage["far-claude-bot", None] = unavailable
            with contextlib.closing(queue.connect()) as writer:
                usage_refresh.run(writer, config, failing, NOW, None)
        return result

    monkeypatch.setattr(usage_refresh, "read_statuses", read_statuses_then_fail_refresh)
    ro_uri = f"{queue.path.resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(ro_uri, uri=True, isolation_level=None)) as reader:
        reader.execute("PRAGMA query_only = ON")
        stale = usage_refresh.stale_accounts(reader, config, NOW)
        assert ("claude-default", "far") not in {(item.account, item.device) for item in stale}
        assert reader.in_transaction is False
    assert interleaved is True

    monkeypatch.setattr(usage_refresh, "read_statuses", real_read_statuses)

    live_queue, live_conn, _ = _fresh_world(tmp_path, "snapshot-device-live", path)
    with contextlib.closing(live_conn):
        refresh((live_queue, live_conn, path), Transport(), NOW - 10)
        assert live_settings.peek(live_conn) is None

    paused_path = tmp_path / "paused-machines.yml"
    paused_path.write_text(
        MACHINES.replace(
            "- {id: claude-b, harness: claude, signed_in_on: [far]}",
            "- {id: claude-b, harness: claude, signed_in_on: [far], paused: true}",
        ),
        encoding="utf-8",
    )
    real_peek = live_settings.peek
    live_interleaved = False

    def peek_then_create_device_live(conn: sqlite3.Connection):
        nonlocal live_interleaved
        result = real_peek(conn)
        if not live_interleaved:
            live_interleaved = True
            with contextlib.closing(live_queue.connect()) as writer:
                writer.execute("BEGIN IMMEDIATE")
                live_settings.adopted(writer, paused_path)
                live_settings.recorded(writer, path)
                writer.execute(
                    f"UPDATE {usage_refresh.STATUS_TABLE} SET refreshed_at = ? "
                    "WHERE account = 'claude-b' AND device = 'far'",
                    (NOW - 5000,),
                )
                writer.execute(
                    f"UPDATE {usage_readings.ACCOUNT_READINGS} SET used = NULL, resets_at = NULL, observed_at = ? "
                    "WHERE account = 'claude-b' AND device = 'far'",
                    (NOW,),
                )
                writer.commit()
        return result

    monkeypatch.setattr(live_settings, "peek", peek_then_create_device_live)
    live_ro_uri = f"{live_queue.path.resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(live_ro_uri, uri=True, isolation_level=None)) as reader:
        reader.execute("PRAGMA query_only = ON")
        stale = usage_refresh.stale_accounts(reader, config, NOW)
        assert stale == []
        assert reader.in_transaction is False
    assert live_interleaved is True

    monkeypatch.setattr(live_settings, "peek", real_peek)

    with contextlib.closing(sqlite3.connect(live_ro_uri, uri=True, isolation_level=None)) as reader:
        reader.execute("PRAGMA query_only = ON")
        reader.execute("BEGIN DEFERRED")
        reader.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        assert reader.in_transaction is True
        assert usage_refresh.stale_accounts(reader, config, NOW) == []
        assert reader.in_transaction is True
        reader.execute("ROLLBACK")
        assert reader.in_transaction is False


def _stored_row(
    account: str,
    device: str,
    harness: str,
    window: str,
    used: float | None,
    observed_at: float,
    *,
    source: str | None = None,
    resets_at: int | None = None,
) -> usage_readings.StoredRow:
    reset = None if used is None else (int(NOW) + 7200 if resets_at is None else resets_at)
    return usage_readings.StoredRow(
        account, device, harness, f"{harness}-bot", window, used, reset, observed_at, 0, observed_at,
        source, observed_at if source is not None else None,
    )


def test_report_merges_external_records_for_recordable_harnesses_only() -> None:
    cursor_result = usage_refresh.Result("cursor-default", "far", "cursor", "read", source=usage_readings.LIVE)
    claude_result = usage_refresh.Result("claude-default", "far", "claude", "read", source="get_usage")

    newer_manual_rows = [
        _stored_row("cursor-default", "far", "cursor", "seven_day", 0.2, NOW - 600, source=usage_readings.LIVE),
        _stored_row("cursor-default", usage_readings.EXTERNAL_DEVICE, "cursor", "seven_day", 0.45, NOW - 60),
    ]
    [newer_manual] = usage_refresh.report([cursor_result], newer_manual_rows, NOW)
    assert (newer_manual.seven_day, newer_manual.reading_age, newer_manual.source) == (0.45, 60, "usage record")

    newer_device_rows = [
        _stored_row("cursor-default", "far", "cursor", "seven_day", 0.5, NOW - 30, source=usage_readings.LIVE),
        _stored_row("cursor-default", usage_readings.EXTERNAL_DEVICE, "cursor", "seven_day", 0.45, NOW - 60),
    ]
    [newer_device] = usage_refresh.report([cursor_result], newer_device_rows, NOW)
    assert (newer_device.seven_day, newer_device.reading_age, newer_device.source) == (0.5, 30, usage_readings.LIVE)

    tied_rows = [
        _stored_row("cursor-default", "far", "cursor", "seven_day", 0.5, NOW - 60, source=usage_readings.LIVE),
        _stored_row("cursor-default", usage_readings.EXTERNAL_DEVICE, "cursor", "seven_day", 0.45, NOW - 60),
    ]
    [tied] = usage_refresh.report([cursor_result], tied_rows, NOW)
    assert (tied.seven_day, tied.reading_age, tied.source) == (0.5, 60, usage_readings.LIVE)

    non_recordable_rows = [
        _stored_row("claude-default", "far", "claude", "seven_day", 0.2, NOW - 600, source="get_usage"),
        _stored_row("claude-default", usage_readings.EXTERNAL_DEVICE, "claude", "seven_day", 0.9, NOW - 30),
    ]
    [claude] = usage_refresh.report([claude_result], non_recordable_rows, NOW)
    assert (claude.seven_day, claude.reading_age, claude.source) == (0.2, 600, "get_usage")


@pytest.mark.parametrize(("via", "expected_source"), [
    ("cli", usage_readings.LIVE),
    ("unofficial", usage_readings.CURSOR_UNOFFICIAL),
])
def test_parse_cursor_maps_cli_and_unofficial_replies(via: str, expected_source: str) -> None:
    parsed = usage_refresh._parse_cursor(cursor_usage(0.35, via=via), NOW)
    assert parsed == usage_refresh.Parsed(
        [usage_readings.Reading("seven_day", 0.35, int(NOW) + 7200, NOW, 0, NOW)],
        expected_source,
        "",
    )


@pytest.mark.parametrize("why", cursor_usage_lib.WHY)
def test_parse_cursor_maps_why_words(why: str) -> None:
    payload = json.dumps({"weekly": None, "why": why}).encode() + b"\n"
    assert usage_refresh._parse_cursor(payload, NOW) == usage_refresh.Parsed([], "", why)


def test_parse_cursor_rejects_extra_key_or_canary_reply() -> None:
    payload = json.dumps({
        "weekly": {"used": 0.35, "resetsAt": int(NOW) + 7200},
        "via": "cli",
        "canary": "CANARY-SECRET",
    }).encode() + b"\n"
    assert usage_refresh._parse_cursor(payload, NOW) == usage_refresh.Parsed([], "", "unexpected reply")


def test_parser_exception_fails_only_its_own_pair(world, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_parse(stdout: bytes, now: float) -> usage_refresh.Parsed:
        raise ValueError("boom")

    gemini = usage_refresh.READERS["gemini"]
    monkeypatch.setitem(
        usage_refresh.READERS,
        "gemini",
        usage_refresh.Reader(gemini.script, gemini.stdin, broken_parse),
    )

    results = refresh(world, Transport())

    assert (results["gemini-default", "far"].outcome, results["gemini-default", "far"].detail) == (
        "probe failed", "ValueError"
    )
    assert {key: r.outcome for key, r in results.items() if r.device == "far" and r.harness != "gemini"} == {
        ("claude-default", "far"): "read",
        ("claude-b", "far"): "read",
        ("codex-default", "far"): "read",
        ("cursor-default", "far"): "read",
    }
    _, connection, _ = world
    assert {account for account, _, _ in stored(connection)} == {
        "claude-default", "claude-b", "codex-default", "cursor-default"}


def test_no_reading_failure_detail_is_sanitized_in_result_and_status(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    gemini = usage_refresh.READERS["gemini"]
    monkeypatch.setitem(
        usage_refresh.READERS,
        "gemini",
        usage_refresh.Reader(
            gemini.script,
            gemini.stdin,
            lambda _stdout, _now: usage_refresh.Parsed([], usage_readings.LIVE, "Bearer abc123 secret"),
        ),
    )

    results = refresh(world, Transport())
    result = results["gemini-default", "far"]
    _, connection, _ = world
    status = status_map(connection)["gemini-default", "far"]

    assert result.outcome == "probe failed"
    assert "(redacted)" in result.detail
    assert "abc123" not in result.detail
    assert status.failure_reason == result.detail


def _db_bytes(db_path: Path) -> bytes:
    return b"".join(
        candidate.read_bytes()
        for candidate in (db_path, db_path.with_name(f"{db_path.name}-wal"), db_path.with_name(f"{db_path.name}-shm"))
        if candidate.exists()
    )


def test_cursor_unofficial_read_flows_through_run_report_and_dashboard(world) -> None:
    _, connection, path = world
    transport = Transport()
    transport.usage["far-cursor-bot", None] = cursor_usage(0.42, via="unofficial")

    results = refresh(world, transport, NOW)
    result = results["cursor-default", "far"]

    assert usage_readings.CURSOR_UNOFFICIAL == "cursor dashboard (unofficial)"
    assert (result.outcome, result.source) == ("read", usage_readings.CURSOR_UNOFFICIAL)

    rows = usage_readings.stored(connection) or []
    row = next(r for r in rows if (r.account, r.device, r.window) == ("cursor-default", "far", "seven_day"))
    assert row.used == 0.42
    assert row.source == "cursor dashboard (unofficial)"
    assert row.source_name() == "cursor dashboard (unofficial)"
    assert tuple(connection.execute(
        f"SELECT job_id, used, source FROM {usage_readings.ACCOUNT_READINGS}"
        " WHERE account = 'cursor-default' AND device = 'far' AND window = 'seven_day'"
    ).fetchone()) == (usage_refresh.JOB_ID, 0.42, "cursor dashboard (unofficial)")
    assert tuple(connection.execute(
        f"SELECT job_id, used, source FROM {usage_readings.TABLE}"
        " WHERE harness = 'cursor' AND bot = 'cursor-bot' AND device = 'far' AND window = 'seven_day'"
    ).fetchone()) == (usage_refresh.JOB_ID, 0.42, "cursor dashboard (unofficial)")

    pairs = {(pair.account, pair.device): pair for pair in usage_refresh.report(list(results.values()), rows, NOW)}
    pair = pairs["cursor-default", "far"]
    assert (pair.seven_day, pair.reading_age, pair.source) == (0.42, 0, "cursor dashboard (unofficial)")

    usage = dashboard_usage.read_usage(connection, NOW, config_of(path))
    entry = next(item for item in usage["accounts"] if item["account"] == "cursor-default")
    assert entry["seven_day"]["used"] == 0.42
    assert entry["source"] == "cursor dashboard (unofficial)"


def test_cursor_side_account_passes_isolated_home_to_remote_script(tmp_path: Path) -> None:
    path = tmp_path / "machines.yml"
    path.write_text(
        """\
orch_host: far
accounts:
  - {id: cursor-b, harness: cursor, signed_in_on: [far]}
devices:
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses: {cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: far-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
""",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: NOW)
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")
    config = config_of(path)
    cursor_b_signed_in = json.dumps(
        {"status": "authenticated", "isAuthenticated": True, "userInfo": {"userId": 99}}
    ).encode()

    class RecordingTransport(Transport):
        def __init__(self) -> None:
            super().__init__()
            self.scripts: dict[tuple[str, str | None], str] = {}

        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            alias, script = argv[-2], argv[-1]
            if "ORCH-ACCOUNTS-BEGIN" not in script:
                found = re.search(r"\.factory-accounts/([\w-]+)", script)
                self.scripts[alias, found[1] if found else None] = script
            return super().exchange(argv, timeout=timeout, input=input)

    transport = RecordingTransport()
    transport.status["far-cursor-bot"] = framed((0, 0, CURSOR_SIGNED_IN), (1, 0, cursor_b_signed_in))
    transport.usage["far-cursor-bot", None] = cursor_usage(0.25, via="cli")
    transport.usage["far-cursor-bot", "cursor-b"] = cursor_usage(0.65, via="unofficial")

    with contextlib.closing(queue.connect()) as connection:
        results = usage_refresh.run(connection, config, transport, NOW, None)

        side_home = "/home/cursor-bot/.factory-accounts/cursor-b"
        side_script = transport.scripts["far-cursor-bot", "cursor-b"]
        assert side_script == usage_probe.cursor_usage_remote_script(side_home)
        assert transport.scripts["far-cursor-bot", None] == usage_probe.cursor_usage_remote_script(None)
        assert f"HOME={side_home}" in side_script
        assert f"CURSOR_CONFIG_DIR={side_home}/.cursor" in side_script
        assert f"XDG_CONFIG_HOME={side_home}/.config" in side_script
        assert "-u CURSOR_API_KEY" in side_script
        assert "-u CURSOR_AUTH_TOKEN" in side_script

        rows = usage_readings.stored(connection) or []
        by_account = {(str(r.account), str(r.device), str(r.window)): (r.used, r.source_name()) for r in rows}
        assert by_account["cursor-default", "far", "seven_day"] == (0.25, "live")
        assert by_account["cursor-b", "far", "seven_day"] == (0.65, "cursor dashboard (unofficial)")

        pairs = {(pair.account, pair.device): pair for pair in usage_refresh.report(results, rows, NOW)}
        assert (pairs["cursor-default", "far"].seven_day, pairs["cursor-default", "far"].source) == (0.25, "live")
        assert (pairs["cursor-b", "far"].seven_day, pairs["cursor-b", "far"].source) == (
            0.65, "cursor dashboard (unofficial)"
        )

        usage = dashboard_usage.read_usage(connection, NOW, config)
        entries = {entry["account"]: entry for entry in usage["accounts"]}
        assert (entries["cursor-default"]["seven_day"]["used"], entries["cursor-default"]["source"]) == (0.25, "live")
        assert (entries["cursor-b"]["seven_day"]["used"], entries["cursor-b"]["source"]) == (
            0.65, "cursor dashboard (unofficial)"
        )


@pytest.mark.parametrize(
    ("reply", "expected_detail"),
    [
        *((json.dumps({"weekly": None, "why": why}).encode() + b"\n", why) for why in cursor_usage_lib.WHY),
        (b"", "unexpected reply"),
        (
            json.dumps({
                "weekly": {"used": 0.91, "resetsAt": int(NOW) + 7200},
                "via": "cli",
                "extra": "CANARY-CURSOR-SECRET",
            }).encode() + b"\n",
            "unexpected reply",
        ),
        (
            json.dumps({"weekly": None, "why": "Bearer CANARY-CURSOR-SECRET"}).encode() + b"\n",
            "no number",
        ),
        (Exchanged(1, b"", "Bearer CANARY-CURSOR-SECRET"), "ssh exit 1"),
        (
            Exchanged(SSH_UNREACHABLE, b"", "CANARY-CURSOR-SECRET", timed_out=True),
            f"timed out after {usage_refresh.DEADLINE_SECONDS:g}s",
        ),
    ],
)
def test_cursor_failed_or_empty_read_preserves_prior_reading_and_completes_pass(
    world, reply: bytes | Exchanged, expected_detail: str
) -> None:
    queue, connection, _ = world
    refresh(world, Transport(), NOW - 300)

    fail_transport = Transport()
    fail_transport.usage["far-cursor-bot", None] = reply
    results = refresh(world, fail_transport, NOW)

    result = results["cursor-default", "far"]
    assert (result.outcome, result.detail) == ("probe failed", expected_detail)
    assert tuple(connection.execute(
        f"SELECT used, resets_at, observed_at FROM {usage_readings.TABLE}"
        " WHERE harness = 'cursor' AND device = 'far' AND window = 'seven_day'"
    ).fetchone()) == (0.25, int(NOW) + 7200, NOW - 300)
    assert stored(connection)["cursor-default", "far", "seven_day"] == ("cursor", "cursor-bot", 0.25, NOW - 300)
    assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
        account="cursor-default",
        device="far",
        harness="cursor",
        refreshed_at=NOW - 300,
        outcome="probe failed",
        headroom_pct=75.0,
        resets_at=int(NOW) + 7200,
        failure_reason=result.detail,
    )
    assert {
        key: r.outcome for key, r in results.items() if r.device == "far" and key != ("cursor-default", "far")
    } == {
        ("claude-default", "far"): "read",
        ("claude-b", "far"): "read",
        ("codex-default", "far"): "read",
        ("gemini-default", "far"): "read",
    }
    canary = "CANARY-CURSOR-SECRET"
    assert all(canary not in repr(r) for r in results.values())
    assert all(canary not in repr(s) for s in usage_refresh.read_statuses(connection))
    assert canary.encode() not in _db_bytes(queue.path)


def test_cursor_failure_sanitizes_reason_and_surfaces_unread_pair_in_stale_accounts(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, connection, path = world
    cursor = usage_refresh.READERS["cursor"]
    monkeypatch.setitem(
        usage_refresh.READERS,
        "cursor",
        usage_refresh.Reader(
            cursor.script,
            cursor.stdin,
            lambda _stdout, _now: usage_refresh.Parsed(
                [], "", "Bearer CANARY-BEARER token=CANARY-TOKEN https://user:CANARY-PASS@api.cursor.sh/usage"
            ),
        ),
    )

    results = refresh(world, Transport(), NOW)
    result = results["cursor-default", "far"]
    status = status_map(connection)["cursor-default", "far"]

    assert result.outcome == "probe failed"
    assert "(redacted)" in result.detail
    assert status.failure_reason == result.detail
    db_raw = _db_bytes(queue.path)
    for canary in ("CANARY-BEARER", "CANARY-TOKEN", "CANARY-PASS"):
        assert canary not in result.detail
        assert canary not in status.failure_reason
        assert canary.encode() not in db_raw
    assert usage_refresh.StaleAccount(
        account="cursor-default",
        device="far",
        harness="cursor",
        refreshed_at=None,
        age_seconds=None,
        outcome="probe failed",
        failure_reason=result.detail,
    ) in usage_refresh.stale_accounts(connection, config_of(path), NOW)


def test_cursor_manual_record_fallback_and_live_takeover_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "machines.yml"
    path.write_text(
        """\
orch_host: far
accounts:
  - {id: cursor-default, harness: cursor}
devices:
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses: {cursor: cursor-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: far-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
""",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    clock = [NOW]
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: clock[0])
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")

    transport = Transport()
    monkeypatch.setattr(ops_command, "SshTransport", lambda: transport)
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: "owner/factory")
    monkeypatch.setattr(time, "time", lambda: clock[0])

    manual_reset = int(NOW) + 86400
    assert cli.main([
        "usage", "record",
        "--db", str(queue.path),
        "--machines", str(path),
        "--account", "cursor-default",
        "--window", "weekly",
        "--used", "0.35",
        "--resets-at", str(manual_reset),
        "--observed-at", str(int(NOW)),
    ]) == 0
    capsys.readouterr()

    clock[0] = NOW + 120
    transport.usage["far-cursor-bot", None] = b'{"weekly": null, "why": "timed out"}\n'
    refresh_argv = ["usage", "refresh", "--db", str(queue.path), "--machines", str(path)]

    assert cli.main(refresh_argv) == 0
    assert "cursor-default@far ok 5h - 7d 35% 2m old (usage record); probe failed: timed out" in capsys.readouterr().out

    assert cli.main([*refresh_argv, "--json"]) == 0
    fallback_pairs = {(p["account"], p["device"]): p for p in json.loads(capsys.readouterr().out)}
    assert fallback_pairs["cursor-default", "far"] == {
        "account": "cursor-default",
        "device": "far",
        "harness": "cursor",
        "status": "ok",
        "outcome": "probe failed",
        "detail": "timed out",
        "five_hour": None,
        "seven_day": 0.35,
        "reading_age": 120,
        "source": "usage record",
    }
    with contextlib.closing(queue.connect()) as connection:
        assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            account="cursor-default",
            device="far",
            harness="cursor",
            refreshed_at=NOW,
            outcome="probe failed",
            headroom_pct=65.0,
            resets_at=manual_reset,
            failure_reason="timed out",
        )
        fallback_usage = dashboard_usage.read_usage(connection, NOW + 120, config_of(path))
        fallback_entry = next(item for item in fallback_usage["accounts"] if item["account"] == "cursor-default")
        assert fallback_entry["source"] == "usage record"
        assert fallback_entry["seven_day"]["used"] == 0.35

    clock[0] = NOW + 240
    transport.usage["far-cursor-bot", None] = cursor_usage(0.62, via="cli")

    assert cli.main(refresh_argv) == 0
    assert "cursor-default@far ok 5h - 7d 62% read now" in capsys.readouterr().out

    assert cli.main([*refresh_argv, "--json"]) == 0
    live_pairs = {(p["account"], p["device"]): p for p in json.loads(capsys.readouterr().out)}
    assert live_pairs["cursor-default", "far"] == {
        "account": "cursor-default",
        "device": "far",
        "harness": "cursor",
        "status": "ok",
        "outcome": "read",
        "detail": "",
        "five_hour": None,
        "seven_day": 0.62,
        "reading_age": 0,
        "source": "live",
    }
    with contextlib.closing(queue.connect()) as connection:
        assert status_map(connection)["cursor-default", "far"] == usage_refresh.RefreshStatus(
            account="cursor-default",
            device="far",
            harness="cursor",
            refreshed_at=NOW + 240,
            outcome="read",
            headroom_pct=38.0,
            resets_at=int(NOW) + 7200,
            failure_reason="",
        )
        live_usage = dashboard_usage.read_usage(connection, NOW + 240, config_of(path))
        live_entry = next(item for item in live_usage["accounts"] if item["account"] == "cursor-default")
        assert live_entry["source"] == "live"
        assert live_entry["seven_day"]["used"] == 0.62
