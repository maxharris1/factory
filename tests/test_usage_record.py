import builtins
import io
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

import pytest

from lib import cli, dashboard_usage, usage_readings, usage_record, usage_refresh
from lib.machines_yml import MachinesConfig
from lib.queue import Job, SQLiteJobQueue
from lib.usage_readings import (
    ACCOUNT_READINGS,
    ACCOUNT_READINGS_DDL,
    CLOCK_SKEW_SECONDS,
    RESET_HORIZON_SECONDS,
    Reading,
    ensure_table,
)
from lib.usage_record import ExternalReading
from tests import test_refresh_no_signin as no_signin
from tests.test_remote_start import config_of

MACHINES = """
orch_host: box
accounts:
  - {id: cursor-grok-ultra, harness: external, plan: ultra}
  - {id: codex-a, harness: codex}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses:
      codex: {bot: codex-bot, account: codex-a}
""".lstrip()

PRE_ACCOUNT_DDL = """
CREATE TABLE usage_readings (
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    device TEXT NOT NULL,
    window TEXT NOT NULL,
    used REAL,
    resets_at INTEGER,
    observed_at REAL NOT NULL,
    job_id TEXT NOT NULL,
    absent INTEGER NOT NULL DEFAULT 0,
    source_at REAL,
    PRIMARY KEY (harness, bot, device, window)
)
"""

NOW = int(time.time())
RESETS = NOW + 3 * 24 * 3600
OBSERVED = NOW - 600


@pytest.fixture(autouse=True)
def clock_pinned_to_now(monkeypatch) -> None:
    monkeypatch.setattr(time, "time", lambda: float(NOW))


@pytest.fixture
def machines(tmp_path: Path) -> Path:
    path = tmp_path / "machines.yml"
    path.write_text(MACHINES, encoding="utf-8")
    return path


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "orch.db"
    with closing(sqlite3.connect(path)) as connection:
        ensure_table(connection)
        connection.commit()
    return path


def record(db: Path, machines: Path, *extra: str, **values: object) -> int:
    options = {
        "account": "cursor-grok-ultra",
        "window": "five_hour",
        "used": "0.25",
        "resets-at": str(RESETS),
        "observed-at": str(OBSERVED),
    } | {key.replace("_", "-"): value for key, value in values.items()}
    argv = ["usage", "record", "--db", str(db), "--machines", str(machines)]
    for key, value in options.items():
        if value is not None:
            argv += [f"--{key}", str(value)]
    return cli.main([*argv, *extra])


def rows(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(
            "SELECT harness, bot, device, window, used, resets_at, observed_at, job_id,"
            " absent, source_at, account FROM usage_readings ORDER BY window"
        ).fetchall()


def dump(db: Path) -> str:
    with closing(sqlite3.connect(db)) as connection:
        return "\n".join(connection.iterdump())


def test_records_one_external_reading(db: Path, machines: Path, capsys) -> None:
    assert record(db, machines) == 0

    assert rows(db) == [
        (
            "external",
            "cursor-grok-ultra",
            "external",
            "five_hour",
            0.25,
            RESETS,
            float(OBSERVED),
            "orch-usage-record",
            0,
            float(OBSERVED),
            "cursor-grok-ultra",
        )
    ]
    out = capsys.readouterr().out
    assert "cursor-grok-ultra" in out and "five_hour" in out


def test_database_comes_from_orch_db(db: Path, machines: Path, monkeypatch) -> None:
    monkeypatch.setenv("ORCH_DB", str(db))

    code = cli.main(
        [
            "usage", "record", "--machines", str(machines), "--account", "cursor-grok-ultra",
            "--window", "seven_day", "--used", "0.5", "--resets-at", str(RESETS),
        ]
    )

    assert code == 0
    assert [(row[3], row[4]) for row in rows(db)] == [("seven_day", 0.5)]


def test_observed_at_defaults_to_now(db: Path, machines: Path) -> None:
    assert record(db, machines, observed_at=None) == 0

    (row,) = rows(db)
    assert row[6] == float(NOW)
    assert row[9] == float(NOW)


def test_weekly_is_stored_as_seven_day(db: Path, machines: Path) -> None:
    assert record(db, machines, window="weekly") == 0

    assert [row[3] for row in rows(db)] == ["seven_day"]


def test_an_older_reading_keeps_the_newer_row(db: Path, machines: Path, capsys) -> None:
    assert record(db, machines) == 0
    stored = rows(db)
    capsys.readouterr()

    assert record(db, machines, used="0.9", observed_at=str(OBSERVED - 60)) == 0

    assert rows(db) == stored
    assert "kept newer reading" in capsys.readouterr().out


def test_a_newer_reading_replaces_the_row(db: Path, machines: Path) -> None:
    assert record(db, machines) == 0

    assert record(db, machines, used="0.75", observed_at=str(OBSERVED + 60)) == 0

    assert [(row[4], row[6]) for row in rows(db)] == [(0.75, float(OBSERVED + 60))]


REFUSALS = {
    "unknown account": ({"account": "not-a-declared-account"}, (), "not-a-declared-account"),
    "non-external account": ({"account": "codex-a"}, (), "codex-a"),
    "implicit default account": ({"account": "codex-default"}, (), "codex-default"),
    "negative used": ({"used": "-0.1"}, (), "-0.1"),
    "used above one": ({"used": "1.5"}, (), "1.5"),
    "nan used": ({"used": "nan"}, (), "nan"),
    "infinite used": ({"used": "inf"}, (), "inf"),
    "non-numeric used": ({"used": "abc"}, (), "abc"),
    "reset past the horizon": (
        {"resets_at": str(NOW + RESET_HORIZON_SECONDS + 3600)},
        (),
        str(NOW + RESET_HORIZON_SECONDS + 3600),
    ),
    "reset not an integer": ({"resets_at": f"{RESETS}.5"}, (), f"{RESETS}.5"),
    "bad window": ({"window": "monthly"}, (), "monthly"),
    "future observed_at": (
        {"observed_at": str(NOW + CLOCK_SKEW_SECONDS + 600)},
        (),
        str(NOW + CLOCK_SKEW_SECONDS + 600),
    ),
    "nan observed_at": ({"observed_at": "nan"}, (), "nan"),
    "unknown option": ({}, ("--token", "sk-refused-token-77"), "sk-refused-token-77"),
}


@pytest.mark.parametrize("case", REFUSALS, ids=list(REFUSALS))
def test_refusal_exits_2_and_writes_nothing(db: Path, machines: Path, capsys, case: str) -> None:
    values, extra, refused = REFUSALS[case]
    before = dump(db)

    assert record(db, machines, *extra, **values) == 2

    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    assert dump(db) == before
    assert refused not in dump(db)


def test_refused_values_never_reach_the_database(db: Path, machines: Path, capsys) -> None:
    assert record(db, machines) == 0
    stored = rows(db)

    for values, extra, _ in REFUSALS.values():
        assert record(db, machines, *extra, **values) == 2

    assert rows(db) == stored
    text = dump(db)
    for case, (_, _, refused) in REFUSALS.items():
        assert refused not in text, case
    assert "sk-refused-token-77" not in capsys.readouterr().err


def test_an_unmigrated_table_is_refused(tmp_path: Path, machines: Path, capsys) -> None:
    path = tmp_path / "orch.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(PRE_ACCOUNT_DDL)
        connection.commit()
    before = dump(path)

    assert record(path, machines) == 2

    err = capsys.readouterr().err
    assert "orch usage migrate" in err
    assert len(err.strip().splitlines()) == 1
    assert dump(path) == before


def test_a_missing_database_is_refused(tmp_path: Path, machines: Path) -> None:
    path = tmp_path / "missing.db"

    assert record(path, machines) == 2

    assert not path.exists()


def test_help_lists_usage_record(capsys) -> None:
    assert cli.main(["--help"]) == 0

    out = capsys.readouterr().out
    assert "\n  usage " in out
    assert "usage record --account ID --window" in out


CURSOR_MACHINES = """
orch_host: box
accounts:
  - {id: cursor-grok-ultra, harness: external, plan: ultra}
  - {id: cursor-ultra, harness: cursor, plan: ultra}
  - {id: claude-a, harness: claude}
  - {id: codex-a, harness: codex}
  - {id: gemini-a, harness: gemini}
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses:
      claude: {bot: claude-bot, account: claude-a}
      codex: {bot: codex-bot, account: codex-a}
      cursor: {bot: cursor-bot, account: cursor-ultra}
      gemini: {bot: gemini-bot, account: gemini-a}
""".lstrip()


@pytest.fixture
def cursor_machines(tmp_path: Path) -> Path:
    path = tmp_path / "cursor-machines.yml"
    path.write_text(CURSOR_MACHINES, encoding="utf-8")
    return path


def account_rows(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(
            f"SELECT account, device, window, harness, bot, used, resets_at, job_id FROM {ACCOUNT_READINGS}"
            " ORDER BY account, window"
        ).fetchall()


def test_a_cursor_account_reading_is_stored_under_the_cursor_harness(db: Path, cursor_machines: Path) -> None:
    assert record(db, cursor_machines, account="cursor-ultra", window="weekly", used="0.01") == 0

    assert rows(db) == [
        (
            "cursor",
            "cursor-ultra",
            "external",
            "seven_day",
            0.01,
            RESETS,
            float(OBSERVED),
            "orch-usage-record",
            0,
            float(OBSERVED),
            "cursor-ultra",
        )
    ]


def test_a_cursor_account_reading_reaches_the_account_table_under_the_cursor_harness(
    db: Path, cursor_machines: Path
) -> None:
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(ACCOUNT_READINGS_DDL)
        connection.commit()

    assert record(db, cursor_machines, account="cursor-ultra", window="weekly", used="0.01") == 0

    assert account_rows(db) == [
        ("cursor-ultra", "external", "seven_day", "cursor", "cursor-ultra", 0.01, RESETS, "orch-usage-record")
    ]
    assert "external" not in {row[0] for row in rows(db)}


def test_an_external_account_still_records_beside_a_declared_cursor_account(db: Path, cursor_machines: Path) -> None:
    assert record(db, cursor_machines) == 0

    assert [(row[0], row[1], row[10]) for row in rows(db)] == [
        ("external", "cursor-grok-ultra", "cursor-grok-ultra")
    ]


@pytest.mark.parametrize(
    "account", ["claude-a", "codex-a", "gemini-a", "claude-default", "cursor-default", "not-declared"]
)
def test_an_account_with_an_automatic_source_or_unknown_is_refused(
    db: Path, cursor_machines: Path, capsys, account: str
) -> None:
    before = dump(db)

    assert record(db, cursor_machines, account=account) == 2

    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    assert dump(db) == before


@pytest.mark.parametrize("account", ["claude-default", "codex-default", "gemini-default", "cursor-default"])
def test_an_undeclared_default_account_is_refused_when_no_cursor_account_is_declared(
    db: Path, machines: Path, capsys, account: str
) -> None:
    before = dump(db)

    assert record(db, machines, account=account) == 2

    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    assert dump(db) == before


@pytest.mark.parametrize("account", ["claude-default", "codex-default", "gemini-default", "cursor-default"])
def test_parse_refuses_an_implicit_default_account_with_no_declared_accounts(account: str) -> None:
    with pytest.raises(usage_record.Refused):
        usage_record.parse(
            MachinesConfig(),
            account=account,
            window="weekly",
            used="0.01",
            resets_at=str(RESETS),
            observed_at=None,
            now=float(NOW),
        )


ET = ZoneInfo("America/New_York")


def et(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 11, day, hour, minute, tzinfo=ET).timestamp()


FRI_RECORD = et(27, 17, 22)
WEEK_RESET = int(et(30, 12) + 7 * 24 * 3600)


@dataclass
class Reminders:
    queue: SQLiteJobQueue
    config: MachinesConfig
    db: Path
    now: list[float]

    def store(self, at: float, used: float = 0.4) -> None:
        usage_record.store(self.db, ExternalReading("cursor-ultra", "cursor", "seven_day", used, WEEK_RESET, at))

    def due(self, at: float) -> list[usage_record.Record]:
        with closing(self.queue.connect()) as connection:
            return usage_record.due(connection, self.config, at)

    def remind(self, at: float, repo: str | None = "Owner/Factory") -> list[Job]:
        self.now[0] = at
        return usage_record.remind(self.queue, self.config, repo, at)

    def jobs(self) -> list[tuple]:
        with closing(self.queue.connect()) as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT action, recipient, ticket_id, detail FROM jobs WHERE action = 'usage-record' ORDER BY created_at")]


@pytest.fixture
def reminders(db: Path, cursor_machines: Path) -> Reminders:
    now = [FRI_RECORD]
    return Reminders(SQLiteJobQueue(db, clock=lambda: now[0]), config_of(cursor_machines), db, now)


def test_a_stale_cursor_record_queues_one_grok_wake(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD)

    jobs = reminders.remind(et(28, 18))

    assert [(job.request.action, job.request.recipient, job.request.ticket_id) for job in jobs] == [
        ("usage-record", "grok", "usage-record:cursor-ultra")
    ]
    detail = json.loads(jobs[0].request.detail)
    assert "orch usage record" in detail["detail"]
    assert "cursor-ultra" in detail["detail"]
    assert (detail["account"], detail["harness"], detail["observed_at"], detail["used"]) == (
        "cursor-ultra", "cursor", FRI_RECORD, 0.4)
    assert len(reminders.jobs()) == 1


def test_no_repo_queues_nothing(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD)

    assert reminders.remind(et(28, 18), repo=None) == []
    assert reminders.jobs() == []


def test_a_second_pass_on_the_same_stale_record_queues_nothing(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD)
    reminders.remind(et(28, 18))

    assert reminders.remind(et(28, 18, 30)) == []
    assert reminders.remind(et(29, 9)) == []
    assert len(reminders.jobs()) == 1


def test_a_newer_record_rearms_one_wake(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD)
    reminders.remind(et(28, 18))
    reminders.store(et(29, 10), used=0.5)

    assert reminders.remind(et(29, 12)) == []
    rearmed = reminders.remind(et(30, 10, 30))

    assert [json.loads(job.request.detail)["observed_at"] for job in rearmed] == [et(29, 10)]
    assert len(reminders.jobs()) == 2


def test_a_newer_record_within_the_same_second_rearms_its_own_wake(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD + 0.25)
    reminders.remind(et(28, 18))
    first = reminders.queue.claim("grok")
    assert first is not None
    reminders.queue.finish(first.id, owner="grok", handoff_comment_id="handoff-1")
    reminders.store(FRI_RECORD + 0.75)

    rearmed = reminders.remind(et(29, 18))
    claimed = reminders.queue.claim("grok")

    assert [(job.state, json.loads(job.request.detail)["observed_at"]) for job in rearmed] == [
        ("queued", FRI_RECORD + 0.75)]
    assert claimed is not None and claimed.id == rearmed[0].id


def test_the_hook_is_due_on_saturday_for_a_stale_friday_record(reminders: Reminders) -> None:
    reminders.store(FRI_RECORD)

    assert [record.account for record in reminders.due(et(28, 18))] == ["cursor-ultra"]
    assert len(reminders.remind(et(28, 18))) == 1
    assert reminders.due(et(28, 23, 30)) == []

    assert [record.account for record in reminders.due(et(29, 0, 30))] == ["cursor-ultra"]
    assert reminders.remind(et(29, 0, 30)) == []
    assert reminders.due(et(29, 1)) == []
    assert len(reminders.jobs()) == 1


def test_a_record_from_yesterday_under_a_day_old_is_due_but_waits(reminders: Reminders) -> None:
    reminders.store(et(27, 22))

    assert [record.account for record in reminders.due(et(28, 8))] == ["cursor-ultra"]
    assert reminders.remind(et(28, 8)) == []
    assert [record.account for record in reminders.due(et(28, 9))] == ["cursor-ultra"]
    assert len(reminders.remind(et(28, 22, 30))) == 1


def test_a_fresh_record_from_today_is_not_due(reminders: Reminders) -> None:
    reminders.store(et(28, 7))

    assert reminders.due(et(28, 8)) == []
    assert reminders.remind(et(28, 8)) == []


def test_an_external_account_is_not_reminded(reminders: Reminders) -> None:
    usage_record.store(
        reminders.db, ExternalReading("cursor-grok-ultra", "external", "seven_day", 0.2, WEEK_RESET, FRI_RECORD))

    assert reminders.due(et(28, 18)) == []
    assert reminders.remind(et(28, 18)) == []


@pytest.mark.parametrize(("live", "wakes"), [
    (Reading("seven_day", 0.6, WEEK_RESET, et(28, 17)), []),
    (Reading("seven_day", 0.6, WEEK_RESET, et(27, 17, 40)), [(et(27, 17, 40), 0.6)]),
    (usage_readings.missing("seven_day", et(28, 17), 0, et(28, 17)), [(FRI_RECORD, 0.4)]),
], ids=["fresh live number", "stale live number", "fresh live no-number"])
def test_only_a_fresh_live_number_keeps_the_record_reminder_quiet(
    reminders: Reminders, live: Reading, wakes: list[tuple[float, float]]
) -> None:
    reminders.store(FRI_RECORD)
    with closing(sqlite3.connect(reminders.db)) as connection, connection:
        connection.execute(ACCOUNT_READINGS_DDL)
        usage_readings.store(
            connection, harness="cursor", bot="cursor-bot", device="pc", job_id="refresh", readings=[live],
            account="cursor-ultra", own_login=False, source=usage_readings.CURSOR_UNOFFICIAL,
        )

    jobs = reminders.remind(et(28, 18))

    assert [(json.loads(job.request.detail)["observed_at"], json.loads(job.request.detail)["used"])
            for job in jobs] == wakes


def test_the_hook_opens_no_cursor_credential_file(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "machines.yml"
    machines = no_signin.MACHINES.replace(
        "signed_in_on: [far]}\n", "signed_in_on: [far]}\n  - {id: cursor-ultra, harness: cursor}\n", 1
    ).replace("cursor: cursor-bot", "cursor: {bot: cursor-bot, account: cursor-ultra}", 1)
    path.write_text(machines, encoding="utf-8")
    config = config_of(path)
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "d.db", clock=lambda: no_signin.NOW)
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")
    stale = no_signin.NOW - 2 * 24 * 3600
    usage_record.store(queue.path, ExternalReading("cursor-ultra", "cursor", "seven_day", 0.3, WEEK_RESET, stale))

    opened: list[str] = []

    def recording(real):
        def opener(file, *args, **kwargs):
            opened.append(str(file))
            return real(file, *args, **kwargs)
        return opener

    def path_open(self, *args, **kwargs):
        opened.append(str(self))
        return real_path_open(self, *args, **kwargs)

    real_path_open = Path.open
    monkeypatch.setattr(builtins, "open", recording(builtins.open))
    monkeypatch.setattr(io, "open", recording(io.open))
    monkeypatch.setattr(os, "open", recording(os.open))
    monkeypatch.setattr(Path, "open", path_open)

    transport = no_signin.Recording()
    transport.usage["far-cursor-bot", None] = b'{"weekly": null, "why": "no number"}\n'
    jobs = usage_refresh.poll_pass(queue, transport, no_signin.REPO, config, no_signin.NOW, True)
    monkeypatch.undo()

    assert [job.request.ticket_id for job in jobs if job.request.action == "usage-record"] == [
        "usage-record:cursor-ultra"]
    banned = (".cursor", "cursor-agent", "cli-config.json", "auth.json", ".credentials")
    assert not [name for name in opened if any(part in name for part in banned)], opened


def test_cursor_manual_fallback_keeps_working_when_not_tracked_is_empty(
    db: Path, cursor_machines: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = MappingProxyType({})
    assert not hasattr(usage_record, "NOT_TRACKED")
    for module in (usage_readings, usage_refresh, dashboard_usage):
        monkeypatch.setattr(module, "NOT_TRACKED", empty)

    stale_at = float(NOW - usage_readings.STALE_SECONDS - 3600)
    assert record(db, cursor_machines, account="cursor-ultra", window="weekly", used="0.25", observed_at=str(stale_at)) == 0
    assert [(row[0], row[2], row[3], row[4], row[10]) for row in rows(db)] == [
        ("cursor", "external", "seven_day", 0.25, "cursor-ultra")
    ]

    queue = SQLiteJobQueue(db, clock=lambda: float(NOW))
    jobs = usage_record.remind(queue, config_of(cursor_machines), "Owner/Factory", float(NOW))
    assert [job.request.ticket_id for job in jobs] == ["usage-record:cursor-ultra"]

    older_at, newer_at = float(NOW - 600), float(NOW - 60)
    own_reading = Reading("seven_day", 0.2, RESETS, older_at)
    manual_reading = Reading("seven_day", 0.45, RESETS, newer_at)
    result = usage_refresh.Result("cursor-ultra", "box", "cursor", "read", source=usage_readings.LIVE)
    merged = usage_refresh._pair_readings(
        {
            ("cursor-ultra", "box"): [own_reading],
            ("cursor-ultra", usage_readings.EXTERNAL_DEVICE): [manual_reading],
        },
        result,
    )
    assert merged == [manual_reading]

    stored_rows = [
        usage_readings.StoredRow(
            "cursor-ultra", "box", "cursor", "cursor-bot", "seven_day", 0.2, RESETS, older_at, 0, older_at,
            usage_readings.LIVE, older_at,
        ),
        usage_readings.StoredRow(
            "cursor-ultra", usage_readings.EXTERNAL_DEVICE, "cursor", "cursor-ultra", "seven_day", 0.45, RESETS,
            newer_at, 0, newer_at, None, None,
        ),
    ]
    [pair] = usage_refresh.report([result], stored_rows, float(NOW))
    assert (pair.seven_day, pair.reading_age, pair.source) == (0.45, 60, "usage record")

    stale_window = dashboard_usage._window(Reading("seven_day", 0.31, RESETS, stale_at), float(NOW), "cursor")
    assert stale_window == {"used": 0.31, "resets_at": RESETS, "observed_at": stale_at, "state": "stale"}
