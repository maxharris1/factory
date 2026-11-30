"""#2331: each health component in the snapshot carries its self-heal decision."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib import health
from tests.test_health import make_db, snapshot, store, NOW

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(health, "factory_version", lambda root=health.ROOT: "ba9876543210")
    path, _ = make_db(tmp_path)
    store(path, NOW - 5).beat("waiter", "box", bot="codex-bot", pid=202, started_at=NOW - 900,
                              version="0123456789ab")
    return path


def record(db: Path, *rows: tuple) -> None:
    with closing(sqlite3.connect(health.health_path(db))) as connection, connection:
        connection.execute(health.HEAL_SCHEMA)
        connection.executemany(
            f"INSERT OR REPLACE INTO {health.HEAL_TABLE} (component, device, bot, service, "
            "decision, code, until, restarted_at, exit_code, pass_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def waiter_row(decision: str = "drain", code: str = "draining", *, until: float | None = None,
               pass_at: float = NOW - 120, service: str = "waiter:codex-bot") -> tuple:
    return ("waiter", "box", "codex-bot", service, decision, code, until, None, None, pass_at)


def heal_of(data: dict, component: str, device: str = "box", bot: str = "") -> dict:
    [item] = [c for c in data["health"]["components"]
              if (c["component"], c["device"], c["bot"]) == (component, device, bot)]
    return item


def test_a_draining_stale_code_waiter_says_why_it_was_not_restarted(tmp_path: Path, db: Path) -> None:
    record(db, waiter_row())
    waiter = heal_of(snapshot(tmp_path, db), "waiter", bot="codex-bot")
    assert waiter["stale_code"] is True
    assert waiter["heal"] == {"decision": "drain", "code": "draining",
                              "reason": "stale code, waiting for the waiter to stop claiming",
                              "until": None, "decided_age_seconds": 120}


def test_a_backoff_shows_when_it_ends(tmp_path: Path, db: Path) -> None:
    record(db, waiter_row("skip", "backoff", until=NOW + 600))
    heal = heal_of(snapshot(tmp_path, db), "waiter", bot="codex-bot")["heal"]
    assert (heal["decision"], heal["code"], heal["until"]) == ("skip", "backoff", NOW + 600)


def test_no_decision_table_is_unknown_and_the_snapshot_still_builds(tmp_path: Path, db: Path) -> None:
    data = snapshot(tmp_path, db)
    assert data["schema"] == "factory-dashboard/v1"
    assert heal_of(data, "waiter", bot="codex-bot")["heal"] == {
        "decision": "unknown", "reason": "self-heal state unreadable: OperationalError"}


def test_no_row_names_the_missing_pass(tmp_path: Path, db: Path) -> None:
    record(db)
    assert heal_of(snapshot(tmp_path, db), "waiter", bot="codex-bot")["heal"] == {
        "decision": "unknown", "reason": "no self-heal pass on box owns waiter:codex-bot"}


def test_a_stale_row_is_unknown(tmp_path: Path, db: Path) -> None:
    record(db, waiter_row(pass_at=NOW - 30 * 60))
    assert heal_of(snapshot(tmp_path, db), "waiter", bot="codex-bot")["heal"] == {
        "decision": "unknown", "reason": "self-heal last reported 30m ago"}


@pytest.mark.parametrize("row", [
    waiter_row("explode", "draining"),
    waiter_row("drain", "nope"),
    waiter_row(service="poller"),
    waiter_row(pass_at="soon"),  # type: ignore[arg-type]
    waiter_row("skip", "backoff", until="later"),  # type: ignore[arg-type]
])
def test_a_bad_row_is_unreadable_and_others_still_publish(tmp_path: Path, db: Path,
                                                          row: tuple) -> None:
    record(db, row, ("poller", "box", "", "poller", "none", "ok", None, None, None, NOW - 60))
    data = snapshot(tmp_path, db)
    assert heal_of(data, "waiter", bot="codex-bot")["heal"] == {
        "decision": "unknown", "reason": "self-heal state unreadable: bad row"}
    assert heal_of(data, "poller")["heal"]["code"] == "ok"


def test_a_component_self_heal_never_restarts_is_none(tmp_path: Path, db: Path) -> None:
    record(db, waiter_row())
    assert heal_of(snapshot(tmp_path, db), "device-probe", device="pc")["heal"] == {
        "decision": "none", "reason": "self-heal does not restart this component"}


def test_a_token_in_a_row_is_never_echoed(tmp_path: Path, db: Path) -> None:
    record(db, waiter_row("drain", TOKEN))
    data = snapshot(tmp_path, db)
    assert heal_of(data, "waiter", bot="codex-bot")["heal"]["reason"] == (
        "self-heal state unreadable: bad row")
    assert TOKEN not in repr(data)
