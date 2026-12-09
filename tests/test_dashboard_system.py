from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from lib import health as component_health, usage_refresh
from lib.dashboard import collect_snapshot, rules_and_limits
from lib.dashboard_flow import load_chart
from lib.dashboard_page import render_pages
from lib.dashboard_pages.machine import broken_items
from lib.factory_md import load_factory_md
from tests.test_dashboard import NOW, make_db, seeded
from tests.dashboard_test_support import (
    _no_script,
    _run_page,
    _section,
    _text,
    needs_node,
)
from tests.test_project_rules import FIXTURES, fixture_world

NEWEST = "aaaaaaaaaaaa"
OLDER = "bbbbbbbbbbbb"


def _component(component: str, device: str, *, bot: str = "", state: str = "up",
               version: str = NEWEST, age: int | None = 4, started: float | None = NOW - 600,
               anchor: str | None = None, stale_code: bool = False) -> dict:
    label = f"waiter {bot} @ {device}" if bot else component
    return {
        "component": component, "device": device, "bot": bot, "pid": 10, "state": state,
        "reason": "never seen" if age is None else None,
        "last_seen_et": None if age is None else component_health.et(NOW - age),
        "last_seen_age_seconds": age, "interval_seconds": 15.0, "configured": True,
        "started_at_et": None if started is None else component_health.et(started),
        "started_at": started, "version": version, "stale_code": stale_code, "label": label,
        "anchor": anchor or "health-" + re.sub(r"[^A-Za-z0-9_-]", "-", f"{component}-{bot}-{device}"),
    }


def _snapshot(tmp_path: Path) -> dict:
    snapshot = collect_snapshot(*seeded(tmp_path), now=NOW)
    rows = [
        _component("poller", "box"),
        _component("waiter", "box", bot="claude-bot"),
        _component("waiter", "pc", bot="claude-bot"),
        _component("waiter", "box", bot="codex-bot", version=OLDER, started=NOW - 300, stale_code=True),
        _component("linear-listener", "box", state="down", version="unknown", age=None,
                   started=None),
        _component("device-probe", "pc", version=OLDER),
    ]
    no_waiter = [{"harness": "codex", "bot": "codex-bot", "jobs": ["j1"], "count": 1,
                  "anchor": "health-no-waiter-codex"}]
    snapshot["health"] = {
        "known": True, "error": None, "code_version": NEWEST, "components": rows,
        "no_waiter": no_waiter, "down": 1, "stale_code": 0, "stale": 0,
        "thresholds": {"beat_seconds": 15.0, "probe_seconds": 60.0, "stale_beats": 3,
                       "down_beats": 8},
        "publish_seconds": None,
    }
    down = rows[4]
    snapshot["attention"] = {"count": 3, "items": [
        {"kind": "down", "repo": "", "ticket_id": "", "component": down["label"],
         "link": f"health.html#{down['anchor']}", "detail": "down (never seen)"},
        {"kind": "health", "repo": "", "ticket_id": "", "component": "health storage",
         "link": "health.html#components", "detail": "unknown: x"},
        {"kind": "no-waiter", "repo": "", "ticket_id": "", "component": "waiter codex-bot",
         "link": "health.html#health-no-waiter-codex", "detail": "no waiter for codex (1 queued job)"},
    ]}
    snapshot["poller"]["log"]["tail"] = [
        "2026-11-13 13:08:59 EST poller exit rc=1",
        "2026-11-13 13:09:19 EST poller start",
        "orch poll: another orch poll owns /tmp/orch.db.lock",
        "2026-11-13 13:09:20 EST poller exit rc=0",
        "cycle line",
    ]
    return snapshot


def test_rules_read_their_values_from_the_chart() -> None:
    chart = load_chart()
    assert chart is not None
    rules = {row["key"]: row["text"] for row in rules_and_limits(chart)}
    assert list(rules) == ["stuck", "plan-check", "rounds", "ship", "approver"]
    labels = {(e["from"], e["to"]): e["label"] for e in chart["edges"]}
    assert rules["stuck"] == labels[("building", "stuck")]
    assert labels[("plan-check", "planning")] in rules["plan-check"]
    assert labels[("review", "capped")] in rules["rounds"]
    assert rules["ship"] == "merge, handoff, or after an approver, when QA covers the head"
    assert rules["approver"].startswith(labels[("waiting-external", "stuck")])


def test_rules_without_a_chart_say_so() -> None:
    rules = {row["key"]: row["text"] for row in rules_and_limits(None)}
    assert rules == dict.fromkeys(("stuck", "plan-check", "rounds", "ship", "approver"),
                                  "chart unavailable")


def _fixture_projects(tmp_path: Path) -> tuple[dict, list[tuple[str, str]]]:
    world = fixture_world(tmp_path)
    world.poll()
    snapshot = collect_snapshot(world.path, world.log, now=112.0, orch=world.orch)
    expected = []
    for repo, (_ref, path) in FIXTURES.items():
        config, _ = load_factory_md(path)
        assert config is not None
        ship, _, approver = config.ship.partition(":")
        line = (f"ship mode {ship}" + (f" (approver {approver})" if approver else "")
                + f" · round cap {config.rounds_low} low, {config.rounds_high} high")
        expected.append((repo, line))
    return snapshot, expected


def _project_lines(rules: str) -> list[tuple[str, str]]:
    found = re.findall(r'<span class="ticket">([^<]+)</span><span class="what">[^<]+</span>'
                       r'<span class="sys-proj">([^<]+)</span>', rules)
    return [(repo, _text(line)) for repo, line in found]


def test_ship_mode_and_round_cap_match_factory_md(tmp_path: Path) -> None:
    snapshot, expected = _fixture_projects(tmp_path)
    rules = _section(_no_script(render_pages(snapshot)["accounts.html"]), "rules")
    assert _project_lines(rules) == expected
    assert "not shown" not in rules
    assert "after (approver tracy-site)" in _text(rules)


@needs_node
def test_script_ship_mode_and_round_cap_match_factory_md(tmp_path: Path) -> None:
    snapshot, expected = _fixture_projects(tmp_path)
    (tmp_path / "page").mkdir()
    rules = _run_page(tmp_path / "page", snapshot, "accounts", ["rules"])["html"]["rules"]
    assert _project_lines(rules) == expected


def test_an_unknown_project_shows_its_reason(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["projects"] = [{"repo": "o/r", "status": "unknown", "tracker": "unknown",
                             "ship": "unknown", "approver": None, "rounds": None,
                             "reason": "factory.md missing", "read_age_seconds": 3}]
    rules = _text(_section(_no_script(render_pages(snapshot)["accounts.html"]), "rules"))
    assert "ship mode and round cap: unknown (factory.md missing)" in rules


GIB = 2**30


def _disk_snapshot(tmp_path: Path, vhdx_bytes: int) -> dict:
    from tests import test_health

    db, _ = test_health.make_db(tmp_path)
    test_health.store(db).record_disk([
        test_health.disk("box", "vhdx", size=vhdx_bytes, at=NOW - 60),
        test_health.disk("box", "windows", free=346 * GIB, used=81, at=NOW - 60),
        test_health.disk("box", "device", free=200 * GIB, used=52, at=NOW - 60)])
    return test_health.snapshot(tmp_path, db, NOW)


def test_a_disk_alert_is_an_attention_item(tmp_path: Path) -> None:
    snapshot = _disk_snapshot(tmp_path, 410 * GIB)
    assert [item for item in snapshot["attention"]["items"] if item["kind"] == "disk"] == [
        {"kind": "disk", "repo": "", "ticket_id": "", "component": "disk box Ubuntu-24.04 VHDX",
         "link": "health.html#disk-box-vhdx", "detail": "410 GB (at or over 400 GB)"}]


def test_a_disk_reading_below_its_line_is_no_attention_item(tmp_path: Path) -> None:
    snapshot = _disk_snapshot(tmp_path, 400 * GIB - 1)
    assert [item for item in snapshot["attention"]["items"] if item["kind"] == "disk"] == []


USAGE_MACHINES = """\
accounts:
  - {id: claude-stale, harness: claude, signed_in_on: [far]}
  - {id: claude-missing, harness: claude, signed_in_on: [far]}
  - {id: claude-paused, harness: claude, signed_in_on: [far], paused: true}
devices:
  - name: box
    local: true
    slot_max: 3
    harnesses:
      claude: claude-bot
      codex: codex-bot
  - name: far
    tailscale_name: far.example.ts.net
    slot_max: 4
    harnesses:
      claude: claude-bot
      codex: codex-bot
      cursor: cursor-bot
      gemini: gemini-bot
    workdir_root: /home/{bot}/factory-work
    ssh_alias: far-{bot}
    factory_root: /home/{bot}/factory
    home: /home/{bot}
  - name: mac
    enabled: false
    tailscale_name: mac.example.ts.net
    slot_max: 2
    harnesses:
      claude: claude-bot
    workdir_root: /Users/{bot}/factory-work
    ssh_alias: mac-{bot}
    factory_root: /Users/{bot}/factory
    home: /Users/{bot}
"""


def _usage_staleness_snapshot(tmp_path: Path) -> tuple[dict, tuple[str, ...]]:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    make_db(db)
    machines_path = tmp_path / "machines.yml"
    machines_path.write_text(USAGE_MACHINES, encoding="utf-8")
    canaries = (
        "ghp_CanaryDashToken778899",
        "CanaryDashBearer1122",
        "canary-dash.invalid",
    )
    dirty = (
        "ssh exit 255 ghp_CanaryDashToken778899 Bearer CanaryDashBearer1122 "
        "https://canary-dash.invalid/token"
    )
    connection = sqlite3.connect(db)
    try:
        connection.execute(f"""
            CREATE TABLE IF NOT EXISTS {usage_refresh.STATUS_TABLE} (
                account TEXT NOT NULL,
                device TEXT NOT NULL,
                harness TEXT NOT NULL,
                refreshed_at REAL,
                outcome TEXT NOT NULL,
                headroom_pct REAL,
                resets_at INTEGER,
                failure_reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (account, device)
            )
        """)
        connection.executemany(
            f"INSERT OR REPLACE INTO {usage_refresh.STATUS_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("claude-default", "far", "claude", NOW - 3600, "read", 80.0, int(NOW) + 3600, ""),
                ("claude-stale", "far", "claude", NOW - 3601, "probe failed", 40.0, int(NOW) + 3600, dirty),
                ("claude-paused", "far", "claude", NOW - 9000, "probe failed", None, None, "paused"),
                ("codex-default", "far", "codex", NOW - 120, "read", 90.0, int(NOW) + 3600, ""),
                ("cursor-default", "far", "cursor", NOW - 120, "read", 90.0, int(NOW) + 3600, ""),
                ("gemini-default", "far", "gemini", NOW - 120, "read", 90.0, int(NOW) + 3600, ""),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    writer = component_health.HealthStore(db, devices={"box", "far", "mac"}, clock=lambda: NOW)
    writer.beat("poller", "box", pid=101, version=NEWEST)
    writer.beat("waiter", "box", bot="claude-bot", pid=102, version=NEWEST)
    writer.beat("waiter", "box", bot="codex-bot", pid=103, version=NEWEST)
    writer.beat("waiter", "far", bot="cursor-bot", pid=104, version=NEWEST)
    writer.beat("waiter", "far", bot="gemini-bot", pid=105, version=NEWEST)
    writer.beat("device-probe", "far", pid=106, interval=component_health.PROBE_SECONDS, version=NEWEST)

    snapshot = collect_snapshot(
        db,
        log,
        now=NOW,
        machines_path=machines_path,
        alive=None,
        publish_seconds=15.0,
    )
    return snapshot, canaries


def test_stale_account_usage_surfaces_in_broken_items_without_canaries(tmp_path: Path) -> None:
    snapshot, canaries = _usage_staleness_snapshot(tmp_path)
    items = broken_items(snapshot["health"])
    assert [
        (item["kind"], item["tone"], item["what"], item["device"], item["anchor"])
        for item in items
    ] == [
        ("stale", "warn", "account-usage · claude-missing", "far", "broken-health-account-usage-claude-missing-far"),
        ("stale", "warn", "account-usage · claude-stale", "far", "broken-health-account-usage-claude-stale-far"),
    ]
    assert items[0]["reason"] == "usage never refreshed"
    assert items[1]["reason"].startswith("usage stale (1h old): ssh exit 255")

    snapshot_json = json.dumps(snapshot)
    for canary in canaries:
        assert canary not in snapshot_json, canary
