"""The Machine screen's device cards: one per machines.yml device, and the
settings audit results the snapshot carries."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from lib import dashboard, health, live_settings, self_deploy
from lib.dashboard import collect_snapshot, render_page, write_snapshot_pages
from lib.fault_wake import hand_fault
from lib.orchestrator_pull import ack_wake, claim_next, finish_wake
from lib.queue import SQLiteJobQueue
from lib.settings_apply import FIELDS, Applier, SettingsRequest, append_audit, claim_lock
from tests.pool_helpers import TARGET_MACHINES_YML
from tests.test_dashboard import GH_CLASSIC, GH_OAUTH, GH_PAT, NOW, make_db
from tests.dashboard_test_support import AUDIT, PENDING, PLANTED, _no_script, _section
from tests.dashboard_test_support import settings_snapshot as _snapshot
from tests.test_fault_wake import deliver

pytestmark = pytest.mark.usefixtures("local_overlay")


def test_device_rows_carry_local_and_drain(tmp_path: Path) -> None:
    rows = {row["name"]: row for row in _snapshot(tmp_path)["slots"]["devices"]}
    assert {name: (row["local"], row["drain"], row["held"]) for name, row in rows.items()} == {
        "box": (True, True, 3), "pc": (False, False, 0), "mac": (False, False, 0)}


LOCAL_PC = (TARGET_MACHINES_YML.replace("orch_host: pc\n", "")
            .replace("  - name: pc\n    tailscale_name: pc-wsl-bots.tail68624b.ts.net\n", "  - name: pc\n    local: true\n")
            .replace("    ssh_alias: pc-wsl-{bot}\n", ""))


def _probed(tmp_path: Path, *results: tuple[str, float], device: str = "box",
            machines_yml: str = TARGET_MACHINES_YML) -> dict[str, dict]:
    clock = [NOW]
    store = health.HealthStore(tmp_path / "orch.db", devices={"box", "pc", "mac"},
                               clock=lambda: clock[0], uptime=lambda: None)
    for result, at in results:
        clock[0] = at
        record = store.beat if result == "answered" else store.checked
        record(health.DEVICE_PROBE, device, pid=7, interval=health.PROBE_SECONDS)
    return {row["name"]: row for row in _snapshot(tmp_path, machines_yml=machines_yml)["slots"]["devices"]}


def test_a_device_that_failed_its_last_probe_carries_the_failure_text(tmp_path: Path) -> None:
    rows = _probed(tmp_path, ("answered", NOW - 240), ("failed", NOW - 60))
    assert rows["box"]["probe"] == {"tried_at": NOW - 60, "tried_age_seconds": 60, "answered": False,
                                   "answered_at": NOW - 240, "error": "unreachable, last reached 4m ago"}


def test_a_device_that_answered_carries_the_time_it_answered(tmp_path: Path) -> None:
    rows = _probed(tmp_path, ("failed", NOW - 90), ("answered", NOW - 30))
    assert rows["box"]["probe"] == {"tried_at": NOW - 30, "tried_age_seconds": 30, "answered": True,
                                   "answered_at": NOW - 30, "error": None}


def test_a_probed_orch_host_carries_its_probe(tmp_path: Path) -> None:
    rows = _probed(tmp_path, ("answered", NOW - 240), ("failed", NOW - 60), device="pc")
    assert rows["pc"]["local"] is True
    assert rows["pc"]["probe"] == {"tried_at": NOW - 60, "tried_age_seconds": 60, "answered": False,
                                   "answered_at": NOW - 240, "error": "unreachable, last reached 4m ago"}


@pytest.mark.parametrize(("device", "machines_yml"), [("pc", LOCAL_PC), ("mac", TARGET_MACHINES_YML)])
def test_a_device_the_poller_does_not_probe_carries_no_probe(tmp_path: Path, device: str, machines_yml: str) -> None:
    rows = _probed(tmp_path, ("answered", NOW - 30), device=device, machines_yml=machines_yml)
    assert rows[device]["probe"] is None


def test_snapshot_publishes_machine_faults(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(health, "factory_version", lambda: "a123456789ab")
    _snapshot(tmp_path, machines_yml=TARGET_MACHINES_YML)
    db = tmp_path / "orch.db"
    clock = [NOW - 600]
    store = health.HealthStore(db, devices={"box", "pc", "mac"},
                               clock=lambda: clock[0], uptime=lambda: None)
    store.beat(health.WAITER, "pc", bot="claude-bot", pid=1)
    clock[0] = NOW - 60
    store.beat(health.DEVICE_PROBE, "box", pid=7, interval=health.PROBE_SECONDS)
    clock[0] = NOW - 30
    store.checked(health.DEVICE_PROBE, "box", pid=7, interval=health.PROBE_SECONDS)
    clock[0] = NOW - 5
    store.beat(health.DEVICE_PROBE, "pc", pid=7, interval=health.PROBE_SECONDS)
    store.beat(health.WAITER, "pc", bot="codex-bot", pid=2)
    store.beat(health.WAITER, "pc", bot="cursor-bot", pid=3)
    store.beat(health.POLLER, "pc", pid=4, version="b123456789ab")
    with sqlite3.connect(db) as connection:
        connection.execute("INSERT INTO ci_pool_reads VALUES (?, ?, ?, ?)",
                           ("acme/web", NOW - 90, 0, "HTTP 502"))
    log, machines = tmp_path / "poller.log", tmp_path / "machines.yml"
    snapshot = collect_snapshot(db, log, now=NOW, machines_path=machines)
    expected = [
        {"kind": "unreachable", "device": "box", "title": "box is offline"},
        {"kind": "down", "device": None, "title": "1 service down"},
        {"kind": "old-code", "device": None, "title": "1 service on older software"},
        {"kind": "ci-pool", "device": None, "title": "CI runner pool: 1 read failing"},
    ]
    assert snapshot["machine_faults"] == expected
    status, *_ = write_snapshot_pages(tmp_path / "out", snapshot)
    assert json.loads(status.read_text())["machine_faults"] == expected

    repo = "maxharris1/factory"
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: repo)
    queue = SQLiteJobQueue(db, clock=lambda: NOW - 15)
    for wake_repo, fault, device in (
        (repo.upper(), "unreachable", "box"),
        (repo, "old-code", None),
        (repo, "down", "all"),
        (repo, "unreachable", "pc"),
        ("another/repo", "ci-pool", None),
    ):
        assert hand_fault(queue, wake_repo, request_id=f"{wake_repo}:{fault}:{device}", fault=fault,
                          device=device, text=PLANTED, actor="operator").result == "applied"
    expected[0]["handed_at"] = expected[2]["handed_at"] = "2027-01-15T07:59:45Z"
    snapshot = collect_snapshot(db, log, now=NOW + 5, machines_path=machines)
    assert snapshot["machine_faults"] == expected
    status, *_ = write_snapshot_pages(tmp_path / "out", snapshot)
    assert json.loads(status.read_text())["machine_faults"] == expected

    store.beat(health.DEVICE_PROBE, "box", pid=7, interval=health.PROBE_SECONDS)
    store.beat(health.WAITER, "pc", bot="claude-bot", pid=1)
    store.beat(health.POLLER, "pc", pid=4, version="a123456789ab")
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE ci_pool_reads SET ok = 1, error = NULL")
    assert collect_snapshot(db, log, now=NOW, machines_path=machines)["machine_faults"] == []


def test_snapshot_handed_fault_matches_the_published_redacted_device(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(health, "factory_version", lambda: "a123456789ab")
    monkeypatch.setattr(self_deploy, "own_repo", lambda _root: "maxharris1/factory")
    machines_yml = TARGET_MACHINES_YML.replace("name: box", f"name: {GH_CLASSIC}")
    _snapshot(tmp_path, machines_yml=machines_yml)
    db = tmp_path / "orch.db"
    store = health.HealthStore(db, devices={GH_CLASSIC, "pc", "mac"},
                               clock=lambda: NOW - 30, uptime=lambda: None)
    store.checked(health.DEVICE_PROBE, GH_CLASSIC, pid=7, interval=health.PROBE_SECONDS)
    log, machines = tmp_path / "poller.log", tmp_path / "machines.yml"

    def faults():
        snapshot = collect_snapshot(db, log, now=NOW, machines_path=machines)
        status, *_ = write_snapshot_pages(tmp_path / "out", snapshot)
        rows = json.loads(status.read_text())["machine_faults"]
        assert rows == snapshot["machine_faults"]
        return [row for row in rows if row["kind"] == "unreachable"]

    [fault] = faults()
    assert fault["device"] != GH_CLASSIC and "[redacted" in fault["device"]
    queue = SQLiteJobQueue(db, clock=lambda: NOW - 15)
    opened = hand_fault(queue, "maxharris1/factory", request_id="redacted", fault=fault["kind"],
                        device=fault["device"], text=PLANTED, actor="operator")
    assert opened.result == "applied"
    handed = {**fault, "handed_at": "2027-01-15T07:59:45Z"}
    assert faults() == [handed]
    deliver(queue)
    assert faults() == [handed]
    claim = claim_next(db, claimer="driver")
    assert claim.job_id == opened.wake_job_id
    assert faults() == [handed]
    assert ack_wake(db, claim.job_id, lease_token=claim.lease_token)
    assert faults() == [handed]
    assert finish_wake(db, claim.job_id, lease_token=claim.lease_token)
    assert faults() == [fault]


def test_a_device_with_slot_max_in_machines_local_yml_is_editable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    (tmp_path / "machines.local.yml").write_text(
        "devices:\n  - name: pc\n    slot_max: 4\n    ssh_alias: pc-local\n", encoding="utf-8")
    rows = {row["name"]: row for row in _snapshot(tmp_path)["slots"]["devices"]}
    assert {name: row["local_overrides"] for name, row in rows.items()} == {
        "box": [], "pc": [], "mac": []}
    assert rows["pc"]["slot_max"] == 4


def test_local_overrides_are_empty_since_settings_apply_edits_local_overlay(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    (tmp_path / "machines.local.yml").write_text(
        "devices:\n  - {name: pc, enabled: true, drain: false, slot_max: 4}\n", encoding="utf-8")
    rows = {row["name"]: row for row in _snapshot(tmp_path)["slots"]["devices"]}
    assert rows["pc"]["local_overrides"] == []


def test_settings_results_keep_only_audit_keys_oldest_first(tmp_path: Path) -> None:
    results = _snapshot(tmp_path)["settings"]["results"]
    assert [r["id"] for r in results] == ["a" * 16, "b" * 16, "c" * 16]
    assert all(set(r) == set(AUDIT[0]) - {"token"} | {"version", "target", "account", "config"} for r in results)
    assert results[0]["restarted"] == ["poller", "waiter-codex"]
    assert results[1]["previous"] is False and results[1]["new"] is True


def test_no_audit_log_is_no_results(tmp_path: Path) -> None:
    assert _snapshot(tmp_path, audit=None)["settings"] == {"results": [], "start": 0, "end": 0}


@pytest.mark.parametrize("ending", ["\n", ""], ids=["whole", "mid-write"])
def test_settings_span_the_audit_bytes_their_results_came_from(tmp_path: Path, ending: str) -> None:
    lines = [json.dumps({**AUDIT[0], "id": f"{n:016x}"}) for n in range(dashboard.SETTINGS_RESULTS + 5)]
    text = "\n".join(lines) + ending
    audit = tmp_path / "settings-audit.jsonl"
    audit.write_text(text, encoding="utf-8")
    settings = dashboard._settings(audit, None, "")
    first = text.index(lines[5])
    assert (settings["start"], settings["end"]) == (first, len(text))
    assert [row["id"] for row in settings["results"]] == [f"{n:016x}" for n in range(5, len(lines))]


def _devices(snapshot: dict) -> str:
    return _section(_no_script(render_page(snapshot, "machine.html")), "mc-devices")


def _mc_card(markup: str, device: str) -> str:
    found = re.search(rf'<article class="mc-m-card[^"]*" data-device="{re.escape(device)}">.*?</article>', markup)
    assert found, device
    return found.group(0)


def _mc_note(card: str) -> str:
    found = re.search(r'<p class="mc-m-card-note">.*?</p>', card)
    assert found, card
    return found.group(0)


def _pc_note(snapshot: dict) -> str:
    return _mc_note(_mc_card(_devices(snapshot), "pc"))


def _mac_holds_a_slot(snapshot: dict) -> dict:
    """mac is disabled, so it is folded under Turned off unless it holds a slot."""
    next(row for row in snapshot["slots"]["devices"] if row["name"] == "mac")["held"] = 1
    return snapshot


def test_each_card_shows_its_device(tmp_path: Path) -> None:
    page = _devices(_mac_holds_a_slot(_snapshot(tmp_path)))
    assert "2 active devices of 3" in page
    expect = {
        "box": ("Main host", "3 / 3 jobs", "3", "true", "Finishing jobs", "warn"),
        "pc": ("Worker", "0 / 2 jobs", "2", "true", "Ready", "muted"),
        "mac": ("Worker", "1 / 2 jobs", "2", "false", "Off", "muted"),
    }
    for device, (role, held, slot_max, enabled, status, tone) in expect.items():
        card = _mc_card(page, device)
        assert f'<span class="chip muted">{role}</span>' in card, device
        assert f'<span class="mc-m-held">{held}</span>' in card, device
        assert f'data-field="slot_max" aria-label="Max jobs for {device}" value="{slot_max}"' in card, device
        assert f'data-field="enabled" aria-pressed="{enabled}"' in card, device
        assert f'<span class="chip {tone}">{status}</span>' in card, (device, status)
    assert "Main host" not in _mc_card(page, "pc")


def test_a_drained_device_reads_paused(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["slots"]["devices"][0]["held"] = 0
    box = _mc_card(_devices(snapshot), "box")
    assert '<span class="chip ok">Paused</span>' in box
    assert '<span class="mc-m-held">0 / 3 jobs</span>' in box
    assert '<span class="chip warn">Finishing jobs</span>' not in box


def test_each_result_sits_on_its_own_card(tmp_path: Path) -> None:
    page = _devices(_mac_holds_a_slot(_snapshot(tmp_path)))
    mac = _mc_note(_mc_card(page, "mac"))
    assert "Last change (refused): power false → true" in mac and "expect does not match" in mac
    pc = _mc_note(_mc_card(page, "pc"))
    assert "Last change (applied): max jobs 1 → 2" in pc and "refused" not in pc
    assert "Last change (failed): finish jobs false → true" in _mc_note(_mc_card(page, "box"))


def test_a_pending_result_names_the_waiter_left_to_restart(tmp_path: Path) -> None:
    note = _pc_note(_snapshot(tmp_path, [PENDING]))
    assert "Last change (pending):" in note
    assert "restarting waiter-codex-bot" in note


VERSIONED = {**AUDIT[0], "id": "e" * 16, "result": "applied", "version": 1}


@pytest.mark.parametrize("live", [None, "written"])
def test_a_versioned_change_is_pending_until_the_poller_adopts_it(tmp_path: Path, live: str | None) -> None:
    snapshot = _snapshot(tmp_path, [AUDIT[0], VERSIONED], live)
    old, versioned = snapshot["settings"]["results"]
    assert (old["result"], "waiting" in old) == ("applied", False), "a line with no version keeps its result"
    assert (versioned["result"], versioned["waiting"]) == ("pending", True)
    note = _pc_note(snapshot)
    assert "Last change (pending):" in note
    assert "waiting for the next check-in" in note


def test_a_versioned_change_is_applied_once_the_poller_adopts_it(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path, [VERSIONED], "adopted")
    (versioned,) = snapshot["settings"]["results"]
    assert (versioned["result"], versioned["waiting"]) == ("applied", False)
    note = _pc_note(snapshot)
    assert "Last change (applied):" in note
    assert "waiting for the next check-in" not in note and "pending" not in note


@pytest.mark.parametrize("entry", [VERSIONED, {**PENDING, "pending": ["poller"], "version": 1}],
                         ids=["applied", "pending-on-poller"])
def test_a_change_stays_pending_while_the_adopted_value_differs(tmp_path: Path, entry: dict) -> None:
    (row,) = _snapshot(tmp_path, [entry], "adopted", pc_slots=1)["settings"]["results"]
    assert row["result"] == "pending", "the poller adopted slot_max 1, not the requested 2"


def test_a_pending_change_stays_pending_once_the_poller_adopts_it(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path, [{**PENDING, "version": 1}], "adopted")
    (row,) = snapshot["settings"]["results"]
    assert (row["result"], row.get("waiting")) == ("pending", None)
    note = _pc_note(snapshot)
    assert "Last change (pending):" in note
    assert "restarting waiter-codex-bot" in note


@pytest.mark.parametrize("seen", [{"codex": 1}, {"codex": 2}])
def test_a_pending_change_is_applied_once_the_waiter_places_by_it(tmp_path: Path, seen: dict) -> None:
    snapshot = _snapshot(tmp_path, [{**PENDING, "version": 1}], "adopted", seen)
    (row,) = snapshot["settings"]["results"]
    assert row["result"] == "applied"
    note = _pc_note(snapshot)
    assert "Last change (applied):" in note
    assert "pending" not in note


@pytest.mark.parametrize("live,seen", [("adopted", {"codex": 0}), ("adopted", {"claude": 1}),
                                       ("written", {"codex": 1})],
                         ids=["older", "other-harness", "not-adopted"])
def test_a_pending_change_stays_pending_until_the_waiter_places_by_it(
    tmp_path: Path, live: str, seen: dict
) -> None:
    (row,) = _snapshot(tmp_path, [{**PENDING, "version": 1}], live, seen)["settings"]["results"]
    assert (row["result"], row.get("waiting")) == ("pending", None)


@pytest.mark.parametrize("live,result", [("written", "pending"), ("adopted", "applied")])
def test_a_change_pending_only_on_the_poller_is_applied_once_it_adopts(
    tmp_path: Path, live: str, result: str
) -> None:
    entry = {**PENDING, "pending": ["poller"], "version": 1}
    (row,) = _snapshot(tmp_path, [entry], live)["settings"]["results"]
    assert row["result"] == result


def test_a_pending_change_naming_an_unknown_service_stays_pending(tmp_path: Path) -> None:
    entry = {**PENDING, "pending": ["poller", "waiter-grok-bot"], "version": 1}
    (row,) = _snapshot(tmp_path, [entry], "adopted", {"grok": 1})["settings"]["results"]
    assert row["result"] == "pending"


def test_no_credential_reaches_the_page_or_status_json(tmp_path: Path) -> None:
    out = tmp_path / "out"
    write_snapshot_pages(out, _snapshot(tmp_path))
    for name in ("machine.html", "status.json"):
        text = (out / name).read_text(encoding="utf-8")
        for secret in (PLANTED, GH_OAUTH, GH_CLASSIC, GH_PAT, "gho_", "ghp_", "github_pat_"):
            assert secret not in text, (name, secret)
    assert "restart failed" in (out / "status.json").read_text(encoding="utf-8")


def test_an_old_audit_line_loads_with_no_target_or_account(tmp_path: Path) -> None:
    (row,) = _snapshot(tmp_path, [AUDIT[0]])["settings"]["results"]
    assert (row["target"], row["account"], row["result"]) == (None, None, "applied")


def test_target_and_account_reach_the_results(tmp_path: Path) -> None:
    entry = {**AUDIT[0], "target": "account", "account": "claude-max-2", "device": "pc", "field": "doctor"}
    (row,) = _snapshot(tmp_path, [entry])["settings"]["results"]
    assert (row["target"], row["account"]) == ("account", "claude-max-2")


def test_a_device_card_drops_account_lines(tmp_path: Path) -> None:
    entry = {**AUDIT[0], "id": "f" * 16, "target": "account", "account": "claude-max-2", "field": "doctor"}
    snapshot = _snapshot(tmp_path, [entry])
    pc = _mc_card(_devices(snapshot), "pc")
    assert "doctor" not in pc
    assert "No recent changes" in _mc_note(pc)


def _landed(id_: str, version: int | None, **extra: object) -> dict:
    return {**AUDIT[0], "id": id_ * 16, "result": "pending", "pending": ["waiter-codex-bot"],
            "version": version, **extra}


@pytest.mark.parametrize("later", [
    _landed("2", 2, previous=2, new=4),
    _landed("2", 2, result="applied", pending=[]),
], ids=["pending", "applied"])
def test_a_later_landed_change_to_the_same_field_supersedes(tmp_path: Path, later: dict) -> None:
    first, second = _snapshot(tmp_path, [_landed("1", 1), later], "adopted")["settings"]["results"]
    assert (first["result"], first["superseded_by"]) == ("superseded", "2" * 16)
    assert second["result"] != "superseded" and "superseded_by" not in second


@pytest.mark.parametrize("later", [
    _landed("2", 2, field="drain", previous=False, new=True),
    _landed("2", 2, device="box"),
    _landed("2", 2, target="account", account="claude-max-2"),
    _landed("2", None, result="refused"),
    _landed("2", None, result="failed"),
    _landed("2", 1),
    _landed("2", None),
], ids=["other-field", "other-device", "other-target", "refused", "failed", "not-later", "no-version"])
def test_only_a_later_landed_change_to_the_same_field_supersedes(tmp_path: Path, later: dict) -> None:
    first, _ = _snapshot(tmp_path, [_landed("1", 1), later], "adopted")["settings"]["results"]
    assert first["result"] == "pending" and "superseded_by" not in first


def test_the_earliest_later_change_names_the_supersession(tmp_path: Path) -> None:
    audit = [_landed("1", 1), _landed("2", 2), _landed("3", 3)]
    rows = _snapshot(tmp_path, audit, "adopted")["settings"]["results"]
    assert [(r["result"], r.get("superseded_by")) for r in rows][:2] == [
        ("superseded", "2" * 16), ("superseded", "3" * 16)]


ACCOUNT = {"target": "account", "account": "claude-max-2", "device": None}


@pytest.mark.parametrize("op", ["add", "remove"])
def test_an_add_or_remove_of_the_account_supersedes_its_changes(tmp_path: Path, op: str) -> None:
    audit = [_landed("1", 1, **ACCOUNT, field="max_jobs"), _landed("2", 2, **ACCOUNT, field=op)]
    first, _ = _snapshot(tmp_path, audit, "adopted")["settings"]["results"]
    assert (first["result"], first["superseded_by"]) == ("superseded", "2" * 16)


def test_an_add_of_another_account_does_not_supersede(tmp_path: Path) -> None:
    audit = [_landed("1", 1, **ACCOUNT, field="max_jobs"),
             _landed("2", 2, **{**ACCOUNT, "account": "claude-max-3"}, field="add")]
    first, _ = _snapshot(tmp_path, audit, "adopted")["settings"]["results"]
    assert first["result"] == "pending"


REPLAY_MACHINES = (
    "devices:\n"
    "  - {name: box, local: true, slot_max: 3, harnesses: {claude: claude-bot}}\n"
    "  - name: pc\n"
    "    tailscale_name: pc.example.ts.net\n"
    "    slot_max: 6\n"
    "    harnesses: {codex: codex-bot}\n"
    "    workdir_root: '/srv/work/{bot}'\n"
    "    ssh_alias: 'pc-{bot}'\n"
    "    factory_root: /srv/factory\n"
)


def _replay_slot_max(tmp_path: Path) -> list[dict]:
    """#990 f-2: apply and adopt slot_max 6→1, then 1→4, with the codex waiter
    owned by another account, and return the snapshot after each step."""
    db = tmp_path / "orch.db"
    make_db(db)
    machines = tmp_path / "machines.yml"
    machines.write_text(REPLAY_MACHINES, encoding="utf-8")
    applier = Applier(machines, tmp_path, tmp_path / "deploy", "maxharris1", {}, ("poller",),
                      ("waiter-codex-bot",), claim_lock(db), run=lambda *_: 0)

    def poller_adopts(waiter_restarted: bool = False) -> None:
        with sqlite3.connect(db, isolation_level=None) as connection:
            connection.execute("BEGIN IMMEDIATE")
            live, _ = live_settings.adopted(connection, machines)
            if waiter_restarted:
                live_settings.record_seen(connection, "codex", live.adopted)
            connection.execute("COMMIT")

    def snapshot() -> dict:
        return collect_snapshot(db, tmp_path / "poller.log", now=NOW, machines_path=machines)

    snapshots = []
    for id_, expect, value in (("1", 6, 1), ("2", 1, 4)):
        entry = applier.apply(SettingsRequest(id_ * 16, "maxharris1", "2026-11-17T10:00:00Z",
                                              "pc", "slot_max", expect, value))
        assert entry.result == "pending", entry
        append_audit(applier.audit_path, entry)
        poller_adopts()
        snapshots.append(snapshot())
    poller_adopts(waiter_restarted=True)
    snapshots.append(snapshot())
    return snapshots


def test_a_superseded_slot_max_never_keeps_restart_pending(tmp_path: Path) -> None:
    first_adopted, second_adopted, waiter_restarted = _replay_slot_max(tmp_path)
    (only,) = first_adopted["settings"]["results"]
    assert only["result"] == "pending", "6→1 waits on the codex waiter until it restarts"
    for snapshot in (second_adopted, waiter_restarted):
        first, second = snapshot["settings"]["results"]
        assert (first["result"], first["superseded_by"]) == ("superseded", "2" * 16)
        note = _pc_note(snapshot)
        assert f"Last change ({second['result']}): max jobs 1 → 4" in note
        assert note.count("restarting ") == (1 if second["result"] == "pending" else 0)
    assert second_adopted["settings"]["results"][1]["result"] == "pending"
    assert waiter_restarted["settings"]["results"][1]["result"] == "applied"
    assert "restarting " not in _pc_note(waiter_restarted)
