"""#2330: each self-heal pass records its decision per owned component in orch.health.db."""

from __future__ import annotations

import os
import pwd
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from lib import heal, health
from tests.test_heal import (
    COMMITS,
    DOWN,
    NEVER_UP_TUNNEL,
    NOW,
    TUNNEL,
    KeyState,
    Runs,
    component,
    facts,
    log_lines,
    report,
    run_heal,
)

STALE_WAITER = component(version="0123456789ab")
ROW = "decision, code, until, restarted_at, exit_code"


def health_db(tmp_path: Path) -> Path:
    db = tmp_path / "orch.db"
    health.HealthStore(db, devices={"box"}, clock=lambda: NOW).beat(health.POLLER, "box", pid=1)
    return db


def rows(tmp_path: Path) -> dict[tuple[str, str, str], tuple]:
    with closing(sqlite3.connect(health.health_path(tmp_path / "orch.db"))) as connection:
        found = connection.execute(
            f"SELECT component, device, bot, {ROW} FROM {health.HEAL_TABLE}").fetchall()
    return {(c, d, b): tuple(rest) for c, d, b, *rest in found}


def publish_pass(tmp_path: Path, data: dict, *, host: heal.Facts | None = None, **kw):
    host = replace(host or facts(), db=health_db(tmp_path))
    return run_heal(tmp_path, data, host=host, **kw)


def seed(tmp_path: Path, **states: KeyState) -> None:
    heal.save_state(tmp_path / heal.STATE_NAME, states)


def test_a_draining_waiter_is_recorded_as_draining(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(STALE_WAITER))
    assert rows(tmp_path) == {
        ("waiter", "box", "codex-bot"): ("drain", "draining", None, None, None)}


def test_a_backoff_records_when_the_oldest_counted_attempt_leaves_the_window(
    tmp_path: Path,
) -> None:
    seed(tmp_path, **{DOWN["label"]: KeyState(
        attempts=[NOW - 300, NOW - 1500, NOW - 2000, NOW - 600, NOW - 1200])})
    publish_pass(tmp_path, report(DOWN))
    assert rows(tmp_path) == {
        ("waiter", "box", "codex-bot"): ("skip", "backoff", NOW - 1200 + 1800, None, None)}


def test_a_shared_backoff_records_the_backoff_it_waits_on(tmp_path: Path) -> None:
    listener = component("linear-listener", bot="", version=COMMITS[0])
    seed(tmp_path, **{TUNNEL: KeyState(attempts=[NOW - 600, NOW - 480, NOW - 360])})
    publish_pass(tmp_path, report(listener, NEVER_UP_TUNNEL))
    assert rows(tmp_path) == {
        ("linear-listener", "box", ""): ("skip", "backoff-shared", NOW + 1200, None, None),
        ("tunnel", "box", ""): ("skip", "backoff", NOW + 1200, None, None),
    }


@pytest.mark.parametrize("item, host, decision, code", [
    (DOWN, facts(held=frozenset({"waiter:codex-bot"})), "skip", "held-stopped"),
    (component("tunnel", bot="", state="down", reason=f"{health.PORT_HELD}: 443 on edge"),
     facts(), "skip", "port-held"),
    (component("linear-listener", bot="", version="0123456789ab"), facts(listener_busy=True),
     "defer", "listener-busy"),
    (component(), facts(), "none", "ok"),
], ids=["held-stopped", "port-held", "listener-busy", "healthy"])
def test_skips_deferrals_and_healthy_components_are_recorded(
    tmp_path: Path, item: dict, host, decision: str, code: str,
) -> None:
    publish_pass(tmp_path, report(item), host=host)
    ((_, row),) = rows(tmp_path).items()
    assert row == (decision, code, None, None, None)


def test_a_fresh_restart_is_recorded_as_settling(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(DOWN))
    publish_pass(tmp_path, report(DOWN), now=NOW + 30)
    assert rows(tmp_path) == {
        ("waiter", "box", "codex-bot"): ("settling", "settling", None, NOW, None)}


@pytest.mark.parametrize("exit_code, code", [(0, "restarted"), (1, "restart-failed")])
def test_a_restart_is_recorded_with_its_exit_code(
    tmp_path: Path, exit_code: int, code: str,
) -> None:
    publish_pass(tmp_path, report(DOWN), runs=Runs(code=exit_code))
    assert rows(tmp_path) == {
        ("waiter", "box", "codex-bot"): ("restart", code, None, None, exit_code)}


def test_components_this_account_does_not_act_on_get_no_row(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(component(bot="claude-bot"), component(device="pc"),
                                  component("dashboard", bot="")))
    assert rows(tmp_path) == {}


def test_a_pass_replaces_only_this_accounts_rows(tmp_path: Path) -> None:
    foreign = [("waiter", "box", "claude-bot", "waiter:claude-bot", "none", "ok", NOW - 60),
               ("poller", "pc", "", "poller", "none", "ok", NOW - 60)]
    with closing(sqlite3.connect(health.health_path(health_db(tmp_path)))) as connection, connection:
        connection.execute(health.HEAL_SCHEMA)
        connection.executemany(
            f"INSERT INTO {health.HEAL_TABLE} (component, device, bot, service, decision, code,"
            " pass_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [*foreign, ("signin-broker", "box", "", "signin-broker", "restart", "restarted",
                        NOW - 60)])
    publish_pass(tmp_path, report(component()))
    assert rows(tmp_path) == {
        ("waiter", "box", "claude-bot"): ("none", "ok", None, None, None),
        ("poller", "pc", ""): ("none", "ok", None, None, None),
        ("waiter", "box", "codex-bot"): ("none", "ok", None, None, None),
    }


def test_a_missing_health_db_is_never_created(tmp_path: Path) -> None:
    actions, _, _ = run_heal(tmp_path, report(DOWN), host=facts(db=tmp_path / "orch.db"))
    assert [(a.kind, a.label) for a in actions] == [(heal.RESTART, DOWN["label"])]
    assert not health.health_path(tmp_path / "orch.db").exists()
    assert (tmp_path / heal.STATE_NAME).is_file()
    assert not any("not recorded" in line for line in log_lines(tmp_path))


@pytest.mark.parametrize("break_it, error", [
    (lambda path: path.write_bytes(b"not a database, just bytes" * 100), "DatabaseError"),
    (lambda path: sqlite3.connect(path).execute(
        f"CREATE TABLE {health.HEAL_TABLE} (x)").connection.close(), "OperationalError"),
], ids=["garbage-file", "incompatible-table"])
def test_a_failed_write_is_logged_and_the_pass_completes(
    tmp_path: Path, break_it, error: str,
) -> None:
    break_it(health.health_path(tmp_path / "orch.db"))
    actions, runs, _ = run_heal(tmp_path, report(DOWN), host=facts(db=tmp_path / "orch.db"))
    assert [(a.kind, a.label) for a in actions] == [(heal.RESTART, DOWN["label"])]
    assert len(runs.calls) == 1
    assert (tmp_path / heal.STATE_NAME).is_file()
    assert [line.split(" self-heal: ")[1] for line in log_lines(tmp_path)
            if "not recorded" in line] == [f"decisions not recorded ({error})"]


class LockingRuns(Runs):
    def __init__(self, directory: Path):
        super().__init__()
        self.directory = directory

    def __call__(self, argv, env, log_path):
        self.directory.chmod(0)
        return super().__call__(argv, env, log_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unreadable_health_db_directory_is_logged_and_the_pass_completes(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    runs = LockingRuns(shared)
    try:
        actions, _, _ = run_heal(tmp_path, report(DOWN), host=facts(db=health_db(shared)),
                                 runs=runs)
    finally:
        shared.chmod(0o700)
    assert [(a.kind, a.label) for a in actions] == [(heal.RESTART, DOWN["label"])]
    assert len(runs.calls) == 1
    assert (tmp_path / heal.STATE_NAME).is_file()
    assert [line.split(" self-heal: ")[1] for line in log_lines(tmp_path)
            if "not recorded" in line] == ["decisions not recorded (PermissionError)"]


def test_a_dry_run_records_nothing(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(DOWN), dry_run=True)
    with closing(sqlite3.connect(health.health_path(tmp_path / "orch.db"))) as connection:
        tables = {name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert health.HEAL_TABLE not in tables


def test_recording_leaves_the_saved_state_unchanged(tmp_path: Path) -> None:
    def state_after(directory: Path, with_db: bool) -> str:
        directory.mkdir()
        seed(directory, **{TUNNEL: KeyState(attempts=[NOW - 600, NOW - 480, NOW - 360])})
        host = facts(db=health_db(directory) if with_db else directory / "orch.db")
        data = report(DOWN, component("linear-listener", bot="", version=COMMITS[0]),
                      NEVER_UP_TUNNEL, component("poller", bot="", version=COMMITS[1]))
        for step in range(3):
            run_heal(directory, data, host=host, now=NOW + step * 30)
        return (directory / heal.STATE_NAME).read_text(encoding="utf-8")

    assert state_after(tmp_path / "with", True) == state_after(tmp_path / "without", False)
    assert len(rows(tmp_path / "with")) == 4


def test_an_unknown_report_keeps_the_last_recorded_rows(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(DOWN))
    publish_pass(tmp_path, {**report(DOWN), "known": False}, now=NOW + 120)
    assert rows(tmp_path) == {
        ("waiter", "box", "codex-bot"): ("restart", "restarted", None, None, 0)}


OLD_SCHEMA = health.HEAL_SCHEMA.replace("    account TEXT,\n", "")


def accounts(tmp_path: Path) -> dict[str, str | None]:
    with closing(sqlite3.connect(health.health_path(tmp_path / "orch.db"))) as connection:
        return dict(connection.execute(f"SELECT service, account FROM {health.HEAL_TABLE}"))


def test_publish_records_the_account(tmp_path: Path) -> None:
    publish_pass(tmp_path, report(DOWN), host=facts(account="claude"))
    assert accounts(tmp_path) == {"waiter:codex-bot": "claude"}

    old = tmp_path / "old"
    old.mkdir()
    with closing(sqlite3.connect(health.health_path(health_db(old)))) as connection:
        connection.execute(OLD_SCHEMA)
    run_heal(old, report(DOWN), host=facts(db=old / "orch.db", account="claude"))
    assert accounts(old) == {"waiter:codex-bot": "claude"}
    assert not any("not recorded" in line for line in log_lines(old))


def test_facts_name_the_login_running_the_pass(tmp_path: Path) -> None:
    host = heal.facts_for("box", tmp_path, tmp_path, None, NOW)
    assert host.account == pwd.getpwuid(os.geteuid()).pw_name


def test_owners_maps_service_to_account(tmp_path: Path) -> None:
    db = health_db(tmp_path)
    assert heal.owners(tmp_path / "missing" / "orch.db", "box") == {}
    assert not (tmp_path / "missing").exists()
    with closing(sqlite3.connect(health.health_path(db))) as connection, connection:
        connection.execute(health.HEAL_SCHEMA)
        connection.executemany(
            f"INSERT INTO {health.HEAL_TABLE} (component, device, bot, service, decision, code,"
            " pass_at, account) VALUES (?, ?, ?, ?, 'none', 'ok', ?, ?)",
            [("waiter", "box", "codex-bot", "waiter:codex-bot", NOW - 60, "codex"),
             ("waiter", "box", "cursor-bot", "waiter:codex-bot", NOW - 30, "cursor"),
             ("waiter", "pc", "claude-bot", "waiter:claude-bot", NOW, "elsewhere"),
             ("poller", "box", "", "poller", NOW, "bad name; rm -rf"),
             ("linear-listener", "box", "", "linear-webhook", NOW - 60, "claude"),
             ("tunnel", "box", "", "linear-webhook", NOW, None)])
    assert heal.owners(db, "box") == {"waiter:codex-bot": "cursor"}
    assert heal.owners(db, "pc") == {"waiter:claude-bot": "elsewhere"}

    (tmp_path / "old").mkdir()
    old = health_db(tmp_path / "old")
    with closing(sqlite3.connect(health.health_path(old))) as connection, connection:
        connection.execute(OLD_SCHEMA)
    assert heal.owners(old, "box") == {}


def test_an_account_that_stops_owning_a_service_clears_its_row(tmp_path: Path) -> None:
    db = health_db(tmp_path)
    other = heal.Decision("waiter", "box", "claude-bot", "waiter:claude-bot", "none", "ok")
    heal.publish([other], facts(db=db, owned=frozenset({"waiter:claude-bot"}), account="claude"),
                 NOW - 60, print)
    run_heal(tmp_path, report(DOWN), host=facts(db=db, account="gemini"))
    assert accounts(tmp_path) == {"waiter:codex-bot": "gemini", "waiter:claude-bot": "claude"}

    run_heal(tmp_path, report(), now=NOW + 3600,
             host=facts(db=db, owned=frozenset({"poller"}), account="gemini"))
    assert accounts(tmp_path) == {"waiter:claude-bot": "claude"}
    assert heal.owners(db, "box") == {"waiter:claude-bot": "claude"}
