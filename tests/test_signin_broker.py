from __future__ import annotations

import fcntl
import functools
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import pytest
import yaml

from lib import account_doctor, account_signin, cli, heal, health, settings_apply, signin_broker, signin_relay
from lib.device_pool import DevicePool, RunningPair
from lib.machines_yml import Account, Device, MachinesConfig, load_machines_yml
from lib.queue import SQLiteJobQueue
from lib.remote import SshTransport
from tests.test_account_doctor import World
from tests.test_account_pair_requests import Box
from tests.test_heal import component, report
from tests.test_pair_placement import enqueue
from tests.test_settings_apply import NOW, OWNER, ROOT
from tests.test_signin_attempt import Attempts

REPO = "owner/factory"


class Intake:
    def __init__(self, box: Box, tmp_path: Path):
        self.box = box
        self.relay = tmp_path / "relay"
        self.relay.mkdir()
        self.relay.chmod(0o770)
        self.launched: list[signin_broker.Attempt] = []
        self.homes_at_launch: list[bool] = []
        self.workers: list[threading.Thread] = []
        self.broker = self.make()

    def make(self, **overrides: object) -> signin_broker.Broker:
        settings = dict(
            relay=signin_relay.LocalRelay(self.box.spool, self.relay), machines=self.box.machines,
            db=self.box.world.db, state_dir=self.box.state, approver="maxharris1", owner=OWNER,
            repo=REPO,
            launch=self.launch, claims=settings_apply.claim_lock(self.box.world.db),
            transport=SshTransport(), clock=lambda: NOW, spawn=self.spawn,
        )
        settings.update(overrides)
        return signin_broker.Broker(**settings)

    def spawn(self, work) -> None:
        worker = threading.Thread(target=work, daemon=True)
        self.workers.append(worker)
        worker.start()

    def tick(self) -> list[settings_apply.AuditEntry]:
        entries = self.broker.tick()
        for worker in self.workers:
            worker.join(30)
        return entries

    def launch(self, attempt: signin_broker.Attempt, finish=None) -> None:
        self.homes_at_launch.append(True if attempt.home is None else Path(attempt.home).is_dir())
        self.launched.append(attempt)

    def home(self, account: str) -> Path:
        return self.box.world.device_home / ".factory-accounts" / account

    def made(self, *accounts: str) -> None:
        for account in accounts:
            self.home(account).mkdir(parents=True, exist_ok=True)

    def lines(self) -> list[dict]:
        path = self.box.state / settings_apply.AUDIT_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def view(self, rid: str) -> dict:
        path = self.relay / f"{rid}.relay"
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
        return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Intake:
    return Intake(Box(World(tmp_path, monkeypatch), tmp_path), tmp_path)


def _refusal(line: dict) -> dict:
    return {k: line[k] for k in ("id", "actor", "target", "account", "device", "field", "new", "result",
                                 "error")}


def test_a_signin_for_a_declared_pair_is_launched_as_the_harness_with_its_home(intake: Intake) -> None:
    intake.made("claude-c")
    rid = intake.box.request("signin")

    assert intake.tick() == []
    intake.tick()

    (attempt,) = intake.launched
    assert (attempt.request.id, attempt.request.account, attempt.request.device) == (rid, "claude-c", "pc")
    assert (attempt.harness, attempt.home) == ("claude", str(intake.home("claude-c")))
    assert attempt.device.login_for("claude") == "claude-bot"
    assert intake.lines() == []
    assert intake.box.prepare_calls() == []
    assert intake.view(rid) == {"state": "launching"}


def test_the_broker_picks_up_a_signin_within_five_seconds(intake: Intake) -> None:
    intake.made("claude-c")
    stop = threading.Event()
    serving = threading.Thread(target=intake.broker.serve, args=(stop,), daemon=True)
    serving.start()
    try:
        time.sleep(0.2)
        rid = intake.box.request("signin")
        deadline = time.monotonic() + 5
        while not intake.launched and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        stop.set()
        serving.join(10)
    assert [attempt.request.id for attempt in intake.launched] == [rid]
    assert not serving.is_alive()
    assert 0 < signin_broker.POLL_SECONDS <= 5


@pytest.mark.parametrize(("change", "error"), [
    ({"actor": "someone-else"}, "not-approver"),
    ({"actor": "claude-bot[bot]"}, "not-approver"),
    ({"account": "nobody"}, "unknown-account"),
    ({"device": "mars"}, "unknown-device"),
    ({"account": "claude-b", "device": "lap"}, "claude-b is not signed in on lap"),
])
def test_a_request_machines_yml_does_not_allow_is_refused_with_one_line(
    intake: Intake, change: dict, error: str,
) -> None:
    intake.made("claude-b", "claude-c")
    rid = intake.box.request("signin", **change)

    (entry,) = intake.tick()
    intake.tick()

    assert intake.launched == []
    assert intake.box.prepare_calls() == []
    (line,) = intake.lines()
    assert _refusal(line) == {
        "id": rid, "actor": change.get("actor", "maxharris1"), "target": "account",
        "account": change.get("account", "claude-c"), "device": change.get("device", "pc"),
        "field": "signin", "new": None, "result": "refused", "error": error}
    assert entry.result == "refused"
    assert intake.view(rid) == {"result": "refused", "error": error}


@pytest.mark.parametrize(("extra", "error"), [
    ({"value": 1}, "bad-keys"),
    ({"requested_at": "yesterday"}, "bad-requested_at"),
])
def test_a_malformed_signin_is_refused_by_the_broker_with_one_line(
    intake: Intake, extra: dict, error: str,
) -> None:
    rid = intake.box.request("signin", **extra)

    intake.tick()
    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", error)
    assert intake.launched == []


def test_a_signin_file_others_can_write_is_refused_by_the_broker(intake: Intake) -> None:
    intake.made("claude-c")
    rid = intake.box.request("signin")
    (intake.box.spool / f"{rid}.json").chmod(0o666)

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "untrusted-mode")
    assert intake.launched == []


def test_a_pair_holding_a_running_job_is_refused(intake: Intake) -> None:
    intake.made("claude-c")

    @contextmanager
    def busy():
        yield settings_apply.Held(running=lambda config: {"pc": 1}, commit_version=lambda machines: None,
                                  pairs=lambda config: [RunningPair("job-1", "claude-c", "pc", NOW)],
                                  hold=lambda account, device, owner, now: True)

    intake.broker = intake.make(claims=busy)
    rid = intake.box.request("signin")

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "running-job")
    assert intake.launched == []


def test_a_running_job_on_another_pair_does_not_refuse(intake: Intake) -> None:
    intake.made("claude-c")

    @contextmanager
    def busy():
        yield settings_apply.Held(running=lambda config: {"pc": 1}, commit_version=lambda machines: None,
                                  pairs=lambda config: [RunningPair("job-1", "claude-b", "pc", NOW)],
                                  hold=lambda account, device, owner, now: True)

    intake.broker = intake.make(claims=busy)
    intake.box.request("signin")

    intake.tick()

    assert len(intake.launched) == 1
    assert intake.lines() == []


def test_a_pair_signing_out_is_refused(intake: Intake) -> None:
    intake.made("claude-c")
    with sqlite3.connect(intake.box.world.db) as connection:
        account_doctor.reserve_pair(connection, "claude-c", "pc", "signout-1", NOW)
    rid = intake.box.request("signin")

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "signing-out")


def test_a_broker_that_knows_no_fence_admits_nothing_while_heal_restarts_it(intake: Intake) -> None:
    intake.made("claude-c")
    rid = intake.box.request("signin")

    def restart(argv, env, log):
        intake.tick()
        return 0

    actions = heal.heal(
        report(component("signin-broker", bot="", device="pc", version="old")),
        facts=heal.Facts("pc", owned=frozenset({"signin-broker"}), db=intake.box.world.db,
                         machines=intake.box.machines),
        state_dir=intake.box.state, deploy=Path("/deploy"), webhook=heal.Webhook(),
        environ={}, now=NOW, run=restart, clock=lambda: 0.0,
    )

    assert [action.kind for action in actions] == [heal.RESTART]
    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "signing-out")
    assert intake.launched == []
    with closing(sqlite3.connect(intake.box.world.db, isolation_level=None)) as connection:
        assert account_doctor.signing_out(connection, NOW) == frozenset()


@pytest.mark.usefixtures("local_overlay")
def test_new_pair_added_by_settings_apply_cannot_sign_in_during_stale_broker_restart(
    intake: Intake,
) -> None:
    from lib import account_settings

    box = intake.box
    add = account_settings.AccountRequest(
        "add-seat-abcdefghij", "maxharris1", "2026-11-23T00:00:00Z", "add", "claude-new",
        "add", None, {"harness": "claude", "max_jobs": 1, "signed_in_on": ["pc"]},
    )
    old_broker_rowcount: list[int] = []

    def restart(argv, env, log):
        result = box.applier.apply(add)
        assert result.result == "applied", result
        intake.made("claude-new")
        with closing(sqlite3.connect(box.world.db, isolation_level=None)) as connection:
            assert ("claude-new", "pc") in account_doctor.signing_out(connection, NOW)
            # Simulate an un-upgraded main broker that checks only signout_locks.
            taken = connection.execute(
                f"INSERT INTO {account_doctor.SIGNOUTS} (account, device, since, owner) "
                "VALUES (?1, ?2, ?3, ?4) ON CONFLICT(account, device) DO UPDATE SET "
                "since = excluded.since, owner = excluded.owner "
                "WHERE owner = excluded.owner OR since <= ?5",
                ("claude-new", "pc", NOW, "old-broker", NOW - account_doctor.SIGNOUT_LEASE_SECONDS),
            )
            old_broker_rowcount.append(taken.rowcount)
        rid = box.request("signin", account="claude-new")
        intake.tick()
        assert intake.launched == []
        assert any(line["id"] == rid and line["error"] == "signing-out" for line in intake.lines())
        return 0

    actions = heal.heal(
        report(component("signin-broker", bot="", device="pc", version="old")),
        facts=heal.Facts("pc", owned=frozenset({"signin-broker"}), db=box.world.db,
                         machines=box.machines),
        state_dir=box.state, deploy=Path("/deploy"), webhook=heal.Webhook(),
        environ={}, now=NOW, run=restart, clock=lambda: 0.0,
    )

    assert [action.kind for action in actions] == [heal.RESTART]
    assert old_broker_rowcount == [0]
    assert intake.launched == []
    with closing(sqlite3.connect(box.world.db, isolation_level=None)) as connection:
        assert account_doctor.signing_out(connection, NOW) == frozenset()
    after_rid = box.request("signin", account="claude-new")
    intake.tick()
    assert [attempt.request.id for attempt in intake.launched] == [after_rid]


def test_the_refusal_records_the_pairs_doctor_status_before(intake: Intake) -> None:
    assert intake.box.world.doctor() == 0
    rid = intake.box.request("signin", actor="someone-else")

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["previous"], line["error"]) == (rid, "signed-out", "not-approver")


def test_one_signin_per_pair(intake: Intake) -> None:
    intake.made("claude-c")
    first = intake.box.request("signin")
    second = intake.box.request("signin")

    intake.tick()
    intake.tick()

    assert [attempt.request.id for attempt in intake.launched] == [first]
    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (second, "refused", "attempt-live")


def test_at_most_two_signins_at_once(intake: Intake) -> None:
    intake.box.world.declare("claude-b", "claude-c", "codex-b")
    intake.made("claude-b", "claude-c", "codex-b")
    first = intake.box.request("signin", account="claude-b")
    second = intake.box.request("signin", account="claude-c")
    third = intake.box.request("signin", account="codex-b")

    intake.tick()

    assert sorted(attempt.request.id for attempt in intake.launched) == sorted([first, second])
    assert signin_broker.MAX_CONCURRENT == 2
    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (third, "refused", "too-many")


def test_a_finished_attempt_frees_its_pair_and_writes_one_line(intake: Intake) -> None:
    intake.made("claude-c")
    first = intake.box.request("signin")
    intake.tick()
    (attempt,) = intake.launched

    entry = intake.broker.finish(attempt, "failed", "cli-exit", None)
    second = intake.box.request("signin")
    intake.tick()

    assert [a.request.id for a in intake.launched] == [first, second]
    (line,) = intake.lines()
    assert (line["id"], line["field"], line["result"], line["error"]) == (first, "signin", "failed", "cli-exit")
    assert entry.id == first
    assert intake.view(first) == {"result": "failed", "error": "cli-exit"}
    with pytest.raises(ValueError):
        intake.broker.finish(attempt, "failed", "cli-exit", None)
    assert len(intake.lines()) == 1


def test_prepare_runs_first_when_the_home_is_missing(intake: Intake) -> None:
    assert not intake.home("claude-c").exists()
    intake.box.request("signin")

    intake.tick()

    (call,) = intake.box.prepare_calls()
    assert call["user"] == "claude-bot"
    assert intake.homes_at_launch == [True]
    assert intake.lines() == []


def test_a_prepare_that_fails_ends_the_attempt_with_one_failed_line(intake: Intake) -> None:
    intake.box.world.profile("export LOGNAME=someone-else USER=someone-else\n")
    rid = intake.box.request("signin")

    intake.tick()
    intake.tick()

    assert intake.launched == []
    (line,) = intake.lines()
    assert (line["id"], line["result"]) == (rid, "failed")
    assert line["error"].startswith("prepare exited 2"), line["error"]
    assert intake.view(rid)["result"] == "failed"


def test_an_unreachable_device_is_refused_before_any_prepare(intake: Intake) -> None:
    intake.box.world.ssh.offline("pc-claude-bot").touch()
    rid = intake.box.request("signin")

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "unreachable")
    assert intake.box.prepare_calls() == []


class _SlowFirstExchange:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.real = SshTransport()

    def exchange(self, argv, **kwargs):
        if not self.entered.is_set():
            self.entered.set()
            self.release.wait(15)
        return self.real.exchange(argv, **kwargs)


def test_a_slow_home_probe_does_not_hold_up_the_next_signin(intake: Intake) -> None:
    intake.box.world.declare("claude-b", "claude-c", "codex-b")
    intake.made("claude-b", "claude-c")
    slow = _SlowFirstExchange()
    intake.broker = intake.make(transport=slow)
    first = intake.box.request("signin", account="claude-b")
    stop = threading.Event()
    serving = threading.Thread(target=intake.broker.serve, args=(stop,), daemon=True)
    serving.start()
    try:
        assert slow.entered.wait(5)
        second = intake.box.request("signin", account="claude-c")
        deadline = time.monotonic() + 5
        while not intake.launched and time.monotonic() < deadline:
            time.sleep(0.05)
        launched_while_blocked = [attempt.request.id for attempt in intake.launched]
    finally:
        slow.release.set()
        stop.set()
        serving.join(10)
        for worker in intake.workers:
            worker.join(30)
    assert launched_while_blocked == [second]
    assert [attempt.request.id for attempt in intake.launched] == [second, first]


def _job_queue(intake: Intake):
    from lib import device_pool
    from lib.machines_yml import load_machines_yml
    from lib.queue import SQLiteJobQueue

    intake.box.world.db.unlink()
    queue = SQLiteJobQueue(intake.box.world.db, clock=lambda: NOW)
    with queue.connect() as connection:
        account_doctor.ensure_table(connection)
        connection.execute("INSERT INTO account_signins (account, device, status, checked_at) VALUES (?, ?, ?, ?)",
                           ("claude-c", "pc", "ok", NOW))
    config, _ = load_machines_yml(intake.box.machines)
    pool = device_pool.DevicePool(queue, config, pins=lambda: {"owner/repo": frozenset({"pc"})})
    return queue, pool


def _claimed_pair(pool) -> tuple[str, str] | None:
    claim = pool.claim("claude", token_hash="synthetic-hash")
    return None if claim is None else (claim[1].account, claim[1].device)


def test_a_job_cannot_claim_the_pair_while_its_signin_runs(intake: Intake) -> None:
    from lib.remote import Exchanged
    from tests.test_pair_placement import enqueue

    queue, pool = _job_queue(intake)
    enqueue(queue, "job-during-probe")
    claimed: list[tuple[str, str] | None] = []

    class ClaimDuringProbe:
        def exchange(self, argv, **kwargs):
            claimed.append(_claimed_pair(pool))
            return Exchanged(0, b"", "")

    intake.broker = intake.make(transport=ClaimDuringProbe())
    intake.box.request("signin")
    intake.tick()
    (attempt,) = intake.launched
    assert claimed and ("claude-c", "pc") not in claimed
    assert _claimed_pair(pool) != ("claude-c", "pc")

    intake.broker.finish(attempt, "signed-in", None, "ok")
    enqueue(queue, "job-after-signin")

    assert _claimed_pair(pool) == ("claude-c", "pc")


def test_the_pair_stays_held_for_a_signin_longer_than_the_signout_lease(intake: Intake) -> None:
    intake.made("claude-c")
    now = [NOW]
    intake.broker = intake.make(clock=lambda: now[0])
    intake.box.request("signin")
    intake.tick()
    (attempt,) = intake.launched

    for _ in range(3):
        now[0] += account_doctor.SIGNOUT_LEASE_SECONDS / 2
        intake.tick()
        with sqlite3.connect(intake.box.world.db) as connection:
            assert ("claude-c", "pc") in account_doctor.signing_out(connection, now[0])

    intake.broker.finish(attempt, "signed-in", None, "ok")
    with sqlite3.connect(intake.box.world.db) as connection:
        assert account_doctor.signing_out(connection, now[0]) == frozenset()


@pytest.mark.parametrize("state", ["preparing", "launching"])
def test_a_relay_error_before_launch_frees_the_pair_and_the_request_is_retried(
    intake: Intake, state: str,
) -> None:
    if state == "launching":
        intake.made("claude-c")
    rid = intake.box.request("signin")
    publish = intake.broker.relay.publish

    def fail_once(request_id: str, view: dict) -> None:
        if view.get("state") == state:
            intake.broker.relay.publish = publish
            raise settings_apply.SpoolError("temporary SSH publish failure")
        publish(request_id, view)

    intake.broker.relay.publish = fail_once
    intake.tick()
    assert intake.launched == []
    with sqlite3.connect(intake.box.world.db) as connection:
        assert account_doctor.signing_out(connection, NOW) == frozenset()

    intake.tick()

    assert [attempt.request.id for attempt in intake.launched] == [rid]
    assert intake.lines() == []
    assert intake.view(rid) == {"state": "launching"}


def test_a_launch_that_raises_ends_the_attempt_with_one_failed_line(intake: Intake) -> None:
    intake.made("claude-c")

    def broken(attempt: signin_broker.Attempt, finish) -> None:
        raise RuntimeError("no terminal")

    intake.broker = intake.make(launch=broken)
    first = intake.box.request("signin")
    intake.tick()
    intake.box.request("signin")
    intake.broker.launch = intake.launch
    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (first, "failed", "launch: RuntimeError")
    assert len(intake.launched) == 1


def test_without_a_relay_directory_the_broker_has_nothing_to_serve(tmp_path: Path) -> None:
    from lib.dashboard_config import SettingsConfig

    settings = SettingsConfig(spool=str(tmp_path / "spool"), spool_owner=OWNER, approver="maxharris1")
    assert signin_relay.relay_for(settings, None) is None


def test_the_applier_leaves_signin_requests_to_the_broker(intake: Intake) -> None:
    box = intake.box
    box.request("signin")
    box.request("signin", value=1)
    untrusted = box.request("signin")
    (box.spool / f"{untrusted}.json").chmod(0o666)
    prepare = box.request("prepare")

    entries = box.run()

    assert [entry.id for entry in entries] == [prepare]
    assert [line["id"] for line in intake.lines()] == [prepare]
    assert len(list(box.spool.glob("*.json"))) == 4


def test_oversized_signin_request_is_refused_by_applier(intake: Intake) -> None:
    rid = intake.box.request("signin")
    path = intake.box.spool / f"{rid}.json"
    body = path.read_bytes().ljust(settings_apply.MAX_REQUEST_BYTES + 1, b" ")
    path.write_bytes(body)
    assert path.stat().st_size == settings_apply.MAX_REQUEST_BYTES + 1

    assert intake.tick() == []
    assert intake.launched == []
    assert intake.lines() == []

    (entry,) = intake.box.run()
    assert (entry.id, entry.result, entry.error) == (rid, "refused", "too-large")
    assert intake.box.run() == []
    assert intake.tick() == []
    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "too-large")
    assert intake.launched == []
    assert list(intake.relay.glob("*.relay")) == []


def test_append_audit_waits_for_the_other_writer(tmp_path: Path) -> None:
    path = tmp_path / settings_apply.AUDIT_NAME
    path.touch()
    entry = settings_apply.AuditEntry("x" * 16, "maxharris1", None, "now", "pc", "signin", None, None,
                                      "refused", "too-many")
    with open(path, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        writer = threading.Thread(target=settings_apply.append_audit, args=(path, entry))
        writer.start()
        writer.join(0.3)
        assert writer.is_alive(), "append_audit waits while the other writer holds the lock"
        assert path.read_text(encoding="utf-8") == ""
    writer.join(5)
    assert path.read_text(encoding="utf-8") == entry.line() + "\n"


def test_two_processes_appending_at_once_leave_only_whole_lines(tmp_path: Path) -> None:
    import multiprocessing

    path = tmp_path / settings_apply.AUDIT_NAME
    context = multiprocessing.get_context("fork")
    writers = [context.Process(target=_append_many, args=(path, name)) for name in "ab"]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(60)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 400
    assert sorted({json.loads(line)["id"][:1] for line in lines}) == ["a", "b"]


def _append_many(path: Path, name: str) -> None:
    for index in range(200):
        settings_apply.append_audit(path, settings_apply.AuditEntry(
            f"{name}{index:015d}", "maxharris1", None, "now", "pc", "signin", "x" * 3000, None, "refused"))


def _local_relay(tmp_path: Path) -> tuple[Path, Path]:
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o755)
    relay = tmp_path / "relay"
    relay.mkdir()
    relay.chmod(0o770)
    return spool, relay


def _spool_request(spool: Path, rid: str) -> None:
    path = spool / f"{rid}.json"
    path.write_text(json.dumps({"id": rid}), encoding="utf-8")
    path.chmod(0o644)


RID = "abcdefghijklmnop1234"


def _exercise(relay: signin_relay.Relay, spool: Path, directory: Path) -> None:
    _spool_request(spool, RID)
    listing = relay.poll()
    assert listing.directory and [item.name for item in listing.files] == [f"{RID}.json"]
    assert listing.files[0].owner == OWNER

    relay.publish(RID, {"state": "launching"})
    relay.publish(RID, {"result": "refused", "error": "too-many"})
    view = directory / f"{RID}.relay"
    assert json.loads(view.read_text(encoding="utf-8")) == {"result": "refused", "error": "too-many"}
    assert stat.S_IMODE(view.stat().st_mode) == 0o640

    (directory / f"{RID}.code").write_text("CODE-1234", encoding="utf-8")
    assert relay.take(RID, "code") == b"CODE-1234"
    assert relay.take(RID, "code") is None
    assert relay.take(RID, "cancel") is None
    assert sorted(path.name for path in directory.iterdir()) == [f"{RID}.relay"]

    with pytest.raises(ValueError):
        relay.publish("../escape-attempt-x", {})
    with pytest.raises(ValueError):
        relay.take(RID, "json")


def test_the_local_relay_reads_and_writes_the_relay_directory(tmp_path: Path) -> None:
    spool, directory = _local_relay(tmp_path)
    _exercise(signin_relay.LocalRelay(spool, directory), spool, directory)


def test_the_ssh_relay_goes_over_one_persistent_push_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_remote_start import Ssh

    ssh = Ssh(tmp_path)
    (ssh.hosts / "dash-push").write_text(OWNER, encoding="utf-8")
    for name, value in ssh.env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ORCH_SSH_MUX", raising=False)
    spool, directory = _local_relay(tmp_path)

    _exercise(signin_relay.SshRelay("dash-push", OWNER, str(spool), str(directory)), spool, directory)

    data = ssh.calls()
    assert len(data) >= 5
    assert {(call["alias"], call["user"], call["via"]) for call in data} == {("dash-push", OWNER, "master")}
    for call in data:
        assert not {"-i", "-F"} & set(call["options"]), call["options"]
    controls = [json.loads(line) for line in Path(f"{ssh.log}.control").read_text().splitlines()]
    assert [entry["op"] for entry in controls].count("master") == 1


def test_relay_for_reads_the_push_login_from_ssh_config_without_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib.dashboard_config import PushConfig, SettingsConfig

    calls: list[list[str]] = []

    def resolve(argv, **kwargs):
        import subprocess

        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "user dash\nhostname pc\nport 22\n", "")

    settings = SettingsConfig(spool="/srv/spool", spool_owner="dash", approver="maxharris1",
                              relay="/srv/relay")
    push = PushConfig(transport="ssh", host="pc-dash", remote_dir="factory-dashboard",
                      ssh_config="/home/box/.ssh/config")

    relay = signin_relay.relay_for(settings, push, runner=resolve)

    assert isinstance(relay, signin_relay.SshRelay)
    assert (relay.host, relay.user, relay.spool, relay.relay) == ("pc-dash", "dash", "/srv/spool", "/srv/relay")
    assert calls == [["ssh", "-F", "/home/box/.ssh/config", "-o", "BatchMode=yes", "-G", "--", "pc-dash"]]
    local = signin_relay.relay_for(settings, PushConfig())
    assert isinstance(local, signin_relay.LocalRelay)


TRUSTED = """\
poll_seconds: 30
projects:
  - repo: owner/repo
trusted_logins:
  maxharris1: [grok-bot]
dashboard:
  settings:
    spool: /home/dash/settings-spool
    spool_owner: dash
    approver: maxharris1
"""


def _check(tmp_path: Path, text: str) -> int:
    orch = tmp_path / "orch.yml"
    orch.write_text(text, encoding="utf-8")
    return cli._check_config(["--orch", str(orch)])


def test_check_config_takes_an_optional_relay_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from lib.orch_yml import load_orch_yml

    assert _check(tmp_path, TRUSTED) == 0, capsys.readouterr().err
    assert _check(tmp_path, TRUSTED + "    relay: /home/dash/signin-relay\n") == 0, capsys.readouterr().err
    config, _ = load_orch_yml(tmp_path / "orch.yml", allow_placeholders=True)
    assert config.dashboard.settings.relay == "/home/dash/signin-relay"


@pytest.mark.parametrize("relay", ["signin-relay", "/home/dash/../etc", "/home/dash/relay;rm", "''", "7"])
def test_check_config_refuses_a_relay_that_is_not_a_plain_absolute_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], relay: str,
) -> None:
    assert _check(tmp_path, TRUSTED + f"    relay: {relay}\n") != 0
    assert "dashboard.settings.relay must be an absolute path" in capsys.readouterr().err


def test_a_signout_cannot_take_the_pair_from_a_live_signin(intake: Intake, monkeypatch: pytest.MonkeyPatch) -> None:
    from lib.device_pool import DevicePool
    from lib.machines_yml import load_machines_yml
    from lib.queue import SQLiteJobQueue
    from tests.test_pair_placement import enqueue, limit

    box = intake.box
    box.world.db.unlink()
    queue = SQLiteJobQueue(box.world.db, clock=lambda: NOW)
    config, _ = load_machines_yml(box.machines)
    pool = DevicePool(queue, config, pins=lambda: {"owner/repo": frozenset({"pc"})})
    limit(queue, "claude-default")
    limit(queue, "claude-c")
    assert box.world.doctor() == 0
    entered, release = threading.Event(), threading.Event()

    def probe(self, *args):
        entered.set()
        assert release.wait(15)
        return False

    monkeypatch.setattr(signin_broker.Broker, "_home_missing", probe)
    signin = box.request("signin", account="claude-b")
    intake.broker.tick()
    try:
        assert entered.wait(2)
        signout = box.request("signout", account="claude-b")
        (entry,) = box.run()
        intake.broker.tick()
        with sqlite3.connect(box.world.db) as connection:
            holds = account_doctor.signing_out(connection, NOW)
        enqueue(queue, "after-signout-during-signin")
        claimed = pool.claim("claude")
    finally:
        release.set()
        for worker in intake.workers:
            worker.join(5)

    assert (entry.id, entry.result, entry.error) == (signout, "refused", "signing-in")
    assert ("claude-b", "pc") in holds
    assert claimed is None or (claimed[1].account, claimed[1].device) != ("claude-b", "pc")
    assert [attempt.request.id for attempt in intake.launched] == [signin]


def test_a_signin_cannot_take_the_pair_from_a_live_signout(intake: Intake) -> None:
    intake.made("claude-c")
    with sqlite3.connect(intake.box.world.db, isolation_level=None) as connection:
        assert account_doctor.reserve_pair(connection, "claude-c", "pc", "signout-1", NOW)
    rid = intake.box.request("signin")

    intake.tick()

    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", "signing-out")
    with sqlite3.connect(intake.box.world.db, isolation_level=None) as connection:
        assert ("claude-c", "pc") in account_doctor.signing_out(connection, NOW)
        assert not account_doctor.reserve_pair(connection, "claude-c", "pc", "signin-2", NOW)
        account_doctor.release_pair(connection, "claude-c", "pc", "signin-2")
        assert ("claude-c", "pc") in account_doctor.signing_out(connection, NOW)
        account_doctor.release_pair(connection, "claude-c", "pc", "signout-1")
        assert account_doctor.signing_out(connection, NOW) == frozenset()


def _orch_yml(tmp_path: Path, spool: Path, relay: Path | None) -> Path:
    data = yaml.safe_load((ROOT / "orch.yml").read_text(encoding="utf-8"))
    settings = {"spool": str(spool), "spool_owner": OWNER, "approver": "maxharris1"}
    if relay is not None:
        settings["relay"] = str(relay)
    data["dashboard"] = {"settings": settings}
    path = tmp_path / "orch-signin.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _brokers(db: Path) -> list[health.Heartbeat]:
    return [beat for beat in health.read_heartbeats(db) or () if beat.component == "signin-broker"]


@pytest.mark.parametrize("settings", [False, True])
def test_main_without_relay_exits_off(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                      settings: bool) -> None:
    orch = _orch_yml(tmp_path, tmp_path / "spool", None) if settings else ROOT / "orch.yml"
    db = tmp_path / "orch.db"

    code = signin_broker.main(["--state", str(tmp_path / "state"), "--orch", str(orch), "--db", str(db)])

    out = capsys.readouterr()
    assert (code, out.out, out.err) == (0, "dashboard sign-in is off\n", "")
    assert health.read_heartbeats(db) is None


def test_main_once_ticks_and_beats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    attempts = Attempts(tmp_path, monkeypatch)
    attempts.mode("ok", codex_b=b"Logged in using ChatGPT\n")
    (attempts.side / "approved").touch()
    rid = attempts.box.request("signin", account="codex-b")

    code = signin_broker.main([
        "--once", "--state", str(tmp_path), "--orch", str(_orch_yml(tmp_path, attempts.box.spool, attempts.relay)),
        "--machines", str(attempts.world.machines), "--db", str(attempts.world.db),
    ])

    assert code == 0, capsys.readouterr().err
    (line,) = attempts.lines(rid)
    assert (line["field"], line["account"], line["result"], line["error"]) == ("signin", "codex-b", "ok", None)
    assert attempts.view(rid) == {"result": "ok", "error": None}
    config, _ = load_machines_yml(attempts.world.machines)
    (beat,) = _brokers(attempts.world.db)
    assert (beat.device, beat.bot, beat.version) == (config.orch_host, "", health.LOADED_VERSION)
    assert beat.last_seen is not None


def test_orch_accounts_signin_broker_serves_and_beats_until_sigterm(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    relay = tmp_path / "relay"
    relay.mkdir()
    db = tmp_path / "orch.db"
    broker = subprocess.Popen(
        [str(ROOT / "bin" / "orch"), "accounts", "signin-broker", "--state", str(tmp_path / "state"),
         "--orch", str(_orch_yml(tmp_path, spool, relay)), "--db", str(db)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while not _brokers(db) and broker.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert broker.poll() is None, broker.communicate()
        (beat,) = _brokers(db)
        assert (beat.pid, beat.stopped_at) == (broker.pid, None)
        broker.send_signal(signal.SIGTERM)
        out, err = broker.communicate(timeout=30)
    finally:
        if broker.poll() is None:
            broker.kill()
            broker.wait()
    assert broker.returncode == 0, err
    (beat,) = _brokers(db)
    assert beat.stopped_at is not None


def test_the_broker_stops_once_the_settings_files_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    attempts = Attempts(tmp_path, monkeypatch)
    files = {"orch": _orch_yml(tmp_path, attempts.box.spool, attempts.relay), "machines": attempts.world.machines}
    ticks: list[int] = []

    def tick(self: signin_broker.Broker) -> list[object]:
        ticks.append(1)
        if len(ticks) == 2:
            files["machines"] = tmp_path / "moved" / "machines.yml"
        return []

    monkeypatch.setattr(signin_broker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(signin_broker.Broker, "tick", tick)
    monkeypatch.setattr(signin_broker.config_home, "orch_yml", lambda given=None, *, root: files["orch"])
    monkeypatch.setattr(signin_broker.config_home, "machines_yml", lambda given=None, *, root: files["machines"])
    db = attempts.world.db

    assert signin_broker.main(["--state", str(tmp_path), "--db", str(db)]) == 0

    assert len(ticks) == 2
    assert "the settings files moved" in capsys.readouterr().err
    (beat,) = _brokers(db)
    assert beat.stopped_at is not None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _holds(db: Path, now: float) -> frozenset[tuple[str, str]]:
    with closing(sqlite3.connect(db)) as connection:
        return account_doctor.signing_out(connection, now)


def _reap_logins(attempts: Attempts, group: int | None) -> None:
    if group is not None:
        with suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)
    for call in attempts.world.ssh.calls():
        if "orch-accounts-login" in call["script"]:
            with suppress(ProcessLookupError):
                os.kill(call["pid"], signal.SIGKILL)


def test_sigterm_ends_a_live_signin_with_its_line_and_releases_the_pair(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = Attempts(tmp_path, monkeypatch)
    attempts.mode("ok", codex_b=b"Logged in using ChatGPT\n")
    rid = attempts.box.request("signin", account="codex-b")
    argv = [sys.executable, str(ROOT / "bin" / "orch"), "accounts", "signin-broker", "--state", str(tmp_path),
            "--orch", str(_orch_yml(tmp_path, attempts.box.spool, attempts.relay)),
            "--machines", str(attempts.world.machines), "--db", str(attempts.world.db)]
    group = None
    with (tmp_path / "broker.log").open("w") as log:
        broker = subprocess.Popen(argv, stdout=log, stderr=log)
        try:
            attempts.wait(rid, lambda view: view.get("state") == "awaiting-approval")
            login = attempts.login_pid("codex")
            group = os.getpgid(login)
            broker.send_signal(signal.SIGTERM)
            broker.wait(timeout=30)
        finally:
            if broker.poll() is None:
                broker.kill()
                broker.wait()
            _reap_logins(attempts, group)
    assert broker.returncode == 0, (tmp_path / "broker.log").read_text()
    (line,) = attempts.lines(rid)
    assert (line["field"], line["account"], line["result"]) == ("signin", "codex-b", "cancelled")
    assert attempts.view(rid) == {"result": "cancelled", "error": None}
    assert _holds(attempts.world.db, time.time()) == frozenset()
    assert not _alive(login)
    assert attempts.kill_calls()


def test_once_keeps_the_pair_held_past_the_lease_while_the_login_waits(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = Attempts(tmp_path, monkeypatch)
    attempts.mode("ok", codex_b=b"Logged in using ChatGPT\n")
    rid = attempts.box.request("signin", account="codex-b")
    now = [time.time()]
    monkeypatch.setattr(signin_broker, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(signin_broker, "Broker", functools.partial(signin_broker.Broker, clock=lambda: now[0]))
    queue = SQLiteJobQueue(attempts.world.db, clock=lambda: now[0])
    config, _ = load_machines_yml(attempts.world.machines)
    pool = DevicePool(queue, config, pins=lambda: {"owner/repo": frozenset({"pc"})})
    with queue.connect() as connection:
        connection.execute("UPDATE account_signins SET status='ok' WHERE account='codex-b'")
        connection.execute("UPDATE account_signins SET status='signed-out' WHERE account='codex-default'")
        connection.execute("DELETE FROM signin_holds WHERE account='codex-b'")
        account_doctor.hold(connection, "codex-default", "pc", "preflight", "signed-out", now[0])
    enqueue(queue, "job-during-once", "codex")
    codes: list[int] = []
    once = threading.Thread(target=lambda: codes.append(signin_broker.main([
        "--once", "--state", str(tmp_path), "--orch", str(_orch_yml(tmp_path, attempts.box.spool, attempts.relay)),
        "--machines", str(attempts.world.machines), "--db", str(attempts.world.db)])))
    once.start()
    try:
        attempts.wait(rid, lambda view: view.get("state") == "awaiting-approval")
        assert pool.claim("codex", token_hash="synthetic-hash") is None
        now[0] += account_doctor.SIGNOUT_LEASE_SECONDS + 1
        deadline = time.monotonic() + 10
        while ("codex-b", "pc") not in _holds(attempts.world.db, now[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ("codex-b", "pc") in _holds(attempts.world.db, now[0]), "the waiting --once renewed its hold"
        assert pool.claim("codex", token_hash="synthetic-hash") is None
    finally:
        (attempts.side / "approved").touch()
        once.join(60)
    assert not once.is_alive()
    assert codes == [0]
    (line,) = attempts.lines(rid)
    assert line["result"] == "ok"
    assert ("codex-b", "pc") not in _holds(attempts.world.db, now[0])


_SKIP_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod")


class _LocalShTransport:
    def __init__(self, env: dict[str, str] | None = None):
        self.env = env

    def exchange(self, argv, *, timeout: float, input: bytes = b""):
        from lib.remote import Exchanged

        completed = subprocess.run(
            ["sh", "-c", argv[-1]],
            input=input,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=self.env,
        )
        return Exchanged(
            completed.returncode,
            completed.stdout,
            completed.stderr.decode("utf-8", "replace"),
        )


@_SKIP_ROOT
def test_ssh_relay_poll_ignores_unreadable_non_request_file(tmp_path: Path) -> None:
    spool, directory = _local_relay(tmp_path)
    _spool_request(spool, RID)
    notes = spool / "notes.json"
    notes.write_text("{}", encoding="utf-8")
    notes.chmod(0o000)
    try:
        relay = signin_relay.SshRelay(
            "dash-push", OWNER, str(spool), str(directory), transport=_LocalShTransport()
        )
        listing = relay.poll()
        assert listing.directory and [item.name for item in listing.files] == [f"{RID}.json"]
    finally:
        notes.chmod(0o640)


@pytest.mark.parametrize("mode", ["empty", "partial"])
def test_ssh_relay_poll_raises_spool_error_on_post_open_head_failure_then_recovers(
    tmp_path: Path, mode: str
) -> None:
    spool, directory = _local_relay(tmp_path)
    _spool_request(spool, RID)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    head = fake_bin / "head"
    if mode == "empty":
        head.write_text(
            "#!/bin/sh\necho 'head: error reading standard input: Input/output error' >&2\nexit 1\n",
            encoding="utf-8",
        )
    else:
        head.write_text(
            "#!/bin/sh\nprintf '{\"id\":'\necho 'head: error reading standard input: Input/output error' >&2\nexit 1\n",
            encoding="utf-8",
        )
    head.chmod(0o755)
    failing_env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    failing = signin_relay.SshRelay(
        "dash-push", OWNER, str(spool), str(directory), transport=_LocalShTransport(env=failing_env)
    )
    with pytest.raises(settings_apply.SpoolError) as caught:
        failing.poll()
    assert "exit 4" in str(caught.value)

    healthy = signin_relay.SshRelay(
        "dash-push", OWNER, str(spool), str(directory), transport=_LocalShTransport()
    )
    listing = healthy.poll()
    assert [item.name for item in listing.files] == [f"{RID}.json"]
    assert json.loads(listing.files[0].body.decode("utf-8")) == {"id": RID}


def test_supported_harnesses_matches_account_signin_allowlist() -> None:
    assert signin_broker.SUPPORTED_HARNESSES == frozenset({"claude", "codex", "cursor", "gemini"})
    assert signin_broker.SUPPORTED_HARNESSES == frozenset(account_signin._ALLOW)


@pytest.mark.parametrize(("account", "device"), [
    ("claude-b", "pc"),
    ("codex_1.a-b", "mac-mini-2"),
    ("a", "0"),
])
def test_action_href_and_parse_pair_id_accept_valid_pairs(account: str, device: str) -> None:
    assert signin_broker.action_href(account, device) == f"accounts.html#signin={account}@{device}"
    assert signin_broker.parse_pair_id(f"{account}@{device}") == (account, device)


@pytest.mark.parametrize(("account", "device"), [
    ("claude-b", "external"),
    (".", "pc"),
    ("..", "pc"),
    ("", "pc"),
    ("claude-b", ""),
    ("claude/b", "pc"),
    ("claude@b", "pc"),
    ("claude-b\n", "pc"),
    ("claude-b", "pc\n"),
    ("claude-b", "PC"),
    ("claude-b", "-pc"),
    ("claude-b", "pc_1"),
    ("a" * 65, "pc"),
    ("claude-b", "a" * 64),
    (None, "pc"),
    ("claude-b", None),
    (123, "pc"),
    ("claude-b", 456),
])
def test_action_href_rejects_invalid_or_external_inputs(account: object, device: object) -> None:
    assert signin_broker.action_href(account, device) is None


@pytest.mark.parametrize("ticket_id", [
    "claude-b@external",
    ".@pc",
    "..@pc",
    "claude-b",
    "@pc",
    "claude-b@",
    "a@b@c",
    "claude/b@pc",
    "claude-b@PC",
    "claude-b@pc\n",
    "",
    None,
    42,
    ("claude-b", "pc"),
])
def test_parse_pair_id_rejects_invalid_inputs(ticket_id: object) -> None:
    assert signin_broker.parse_pair_id(ticket_id) is None


def _eligibility_config() -> MachinesConfig:
    return MachinesConfig(
        devices=(
            Device(
                name="pc",
                slot_max=2,
                tailscale_name="pc",
                workdir_root="/home/{bot}/work",
                factory_root="/home/{bot}/factory",
                ssh_alias="pc-{bot}",
                home="/home/{bot}",
                harnesses={
                    "claude": "claude-bot",
                    "codex": "codex-bot",
                    "cursor": "cursor-bot",
                    "gemini": "gemini-bot",
                },
                accounts={"cursor": "cursor-pc", "gemini": "gemini-pc"},
            ),
            Device(
                name="box",
                slot_max=1,
                local=True,
                home="/home/{bot}",
                harnesses={"claude": "claude-bot"},
            ),
            Device(
                name="staging",
                slot_max=1,
                ssh_alias="staging-{bot}",
                home="/home/{bot}",
                placeholders=("tailscale_name",),
                harnesses={"claude": "claude-bot"},
            ),
            Device(
                name="nohome",
                slot_max=1,
                tailscale_name="nohome",
                ssh_alias="nohome-{bot}",
                home=None,
                harnesses={"claude": "claude-bot"},
            ),
            Device(
                name="phhome",
                slot_max=1,
                tailscale_name="phhome",
                ssh_alias="phhome-{bot}",
                home=None,
                placeholders=("home",),
                harnesses={"claude": "claude-bot"},
            ),
        ),
        orch_host="box",
        accounts=(
            Account(
                id="claude-b",
                harness="claude",
                signed_in_on=frozenset({"pc", "box", "staging", "nohome", "phhome"}),
            ),
            Account(id="codex-b", harness="codex", signed_in_on=frozenset({"pc"})),
            Account(id="cursor-pc", harness="cursor"),
            Account(id="cursor-extra", harness="cursor", signed_in_on=frozenset({"pc"})),
            Account(id="gemini-pc", harness="gemini"),
            Account(id="gemini-extra", harness="gemini", signed_in_on=frozenset({"pc"})),
            Account(id="grok-main", harness="external"),
        ),
    )


@pytest.mark.parametrize(("account", "device", "eligible", "kind"), [
    ("claude-b", "pc", True, "broker"),
    ("codex-b", "pc", True, "broker"),
    ("claude-default", "pc", True, "broker"),
    ("codex-default", "pc", True, "broker"),
    ("cursor-pc", "pc", True, "broker"),
    ("cursor-extra", "pc", True, "broker"),
    ("gemini-pc", "pc", True, "broker"),
    ("gemini-extra", "pc", True, "broker"),
    ("claude-b", "box", False, "cli"),
    ("claude-b", "staging", False, "cli"),
    ("claude-b", "nohome", False, "cli"),
    ("claude-b", "phhome", False, "cli"),
])
def test_action_for_pair_classifies_harnesses_defaults_and_device_constraints(
    account: str, device: str, eligible: bool, kind: str,
) -> None:
    action = signin_broker.action_for_pair(_eligibility_config(), account, device)
    assert action == signin_broker.SigninAction(
        href=f"accounts.html#signin={account}@{device}",
        broker_eligible=eligible,
        kind=kind,
    )


@pytest.mark.parametrize(("account", "device"), [
    ("grok-main", "pc"),
    ("grok-main", "external"),
    ("unknown-acc", "pc"),
    ("claude-b", "unknown-dev"),
    ("codex-b", "box"),
    ("claude-b", "external"),
    ("../bad", "pc"),
])
def test_action_for_pair_returns_none_for_external_unknown_or_unassigned_pairs(
    account: str, device: str,
) -> None:
    assert signin_broker.action_for_pair(_eligibility_config(), account, device) is None


@pytest.mark.parametrize(("harness_status", "gh_status", "hold_reason", "eligible", "kind"), [
    ("ok", account_doctor.GH_NOT_LOGGED_IN, account_doctor.GH_NOT_LOGGED_IN, False, "cli"),
    ("unreachable", account_doctor.GH_NOT_LOGGED_IN, account_doctor.GH_NOT_LOGGED_IN, False, "cli"),
    (None, account_doctor.GH_NOT_LOGGED_IN, None, False, "cli"),
    ("ok", account_doctor.GH_CLI_NOT_FOUND, None, False, "cli"),
    ("ok", account_doctor.GH_UNPROBED, account_doctor.GH_NOT_LOGGED_IN, False, "cli"),
    (None, account_doctor.GH_UNPROBED, account_doctor.GH_CLI_NOT_FOUND, False, "cli"),
    ("signed-out", account_doctor.GH_NOT_LOGGED_IN, account_doctor.GH_NOT_LOGGED_IN, True, "broker"),
    ("mismatch", account_doctor.GH_CLI_NOT_FOUND, account_doctor.GH_CLI_NOT_FOUND, True, "broker"),
    ("signed-out", account_doctor.GH_OK, account_doctor.NOT_LOGGED_IN, True, "broker"),
    ("ok", account_doctor.GH_OK, None, True, "broker"),
])
def test_action_for_pair_routes_gh_only_failures_to_cli_and_combined_failures_to_broker(
    harness_status: str | None, gh_status: str, hold_reason: str | None, eligible: bool, kind: str,
) -> None:
    pair_health = account_doctor.PairHealth(
        account="claude-b",
        device="pc",
        harness="claude",
        status=harness_status,
        harness_status=harness_status,
        gh_status=gh_status,
        held=hold_reason is not None,
        hold_reason=hold_reason,
        checked_at=NOW,
    )
    action = signin_broker.action_for_pair(_eligibility_config(), "claude-b", "pc", health=pair_health)
    assert action == signin_broker.SigninAction(
        href="accounts.html#signin=claude-b@pc",
        broker_eligible=eligible,
        kind=kind,
    )


@pytest.mark.parametrize(("account", "device", "harness", "expected_error"), [
    ("claude-b", "box", "claude", account_doctor.NO_SSH_ALIAS.format("claude", "box")),
    ("claude-b", "staging", "claude", account_doctor.PLACEHOLDER_DEVICE),
    ("claude-b", "nohome", "claude", "no-home"),
])
def test_broker_admit_matches_pair_eligibility_refusals(
    intake: Intake,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
    device: str,
    harness: str,
    expected_error: str,
) -> None:
    config = _eligibility_config()
    resolved_device = config.device(device)
    assert resolved_device is not None
    monkeypatch.setattr(signin_broker, "resolve_pair", lambda *args, **kwargs: (config, resolved_device, harness))
    rid = intake.box.request("signin", account=account, device=device)

    intake.tick()

    assert intake.launched == []
    (line,) = intake.lines()
    assert (line["id"], line["result"], line["error"]) == (rid, "refused", expected_error)


LEGACY_DECLARED_DEFAULT_MACHINES = """\
accounts:
  - id: named
    harness: claude
  - id: claude-default
    harness: claude
    signed_in_on: [pc]
  - id: codex-default
    harness: claude
    signed_in_on: [pc]
  - id: cursor-default
    harness: claude
    signed_in_on: [pc]
  - id: gemini-default
    harness: claude
    signed_in_on: [pc]
  - id: claude-extra
    harness: claude
    signed_in_on: [pc]
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses:
      claude: claude-bot
  - name: pc
    tailscale_name: pc
    slot_max: 2
    workdir_root: /home/{bot}/work
    factory_root: /home/{bot}/factory
    ssh_alias: pc-{bot}
    home: /home/{bot}
    harnesses:
      claude:
        bot: claude-bot
        account: named
"""


@pytest.mark.parametrize("default_id", [
    "claude-default",
    "codex-default",
    "cursor-default",
    "gemini-default",
])
def test_action_for_pair_and_broker_allow_primary_and_default_ids(
    tmp_path: Path, intake: Intake, default_id: str,
) -> None:
    machines = tmp_path / "legacy-machines.yml"
    machines.write_text(LEGACY_DECLARED_DEFAULT_MACHINES, encoding="utf-8")
    config, findings = load_machines_yml(machines)
    assert config is not None
    assert [f for f in findings if f.severity == "error"] == []
    assert config.accounts_on("pc", "claude") == (
        "named", "claude-default", "codex-default", "cursor-default", "gemini-default", "claude-extra",
    )

    assert signin_broker.action_for_pair(config, "named", "pc") == signin_broker.SigninAction(
        href="accounts.html#signin=named@pc",
        broker_eligible=True,
        kind="broker",
    )
    assert signin_broker.action_for_pair(config, default_id, "pc") == signin_broker.SigninAction(
        href=f"accounts.html#signin={default_id}@pc",
        broker_eligible=True,
        kind="broker",
    )
    assert signin_broker.action_for_pair(config, "claude-extra", "pc") == signin_broker.SigninAction(
        href="accounts.html#signin=claude-extra@pc",
        broker_eligible=True,
        kind="broker",
    )

    intake.box.machines.write_text(LEGACY_DECLARED_DEFAULT_MACHINES, encoding="utf-8")
    rid = intake.box.request("signin", account="named", device="pc")
    intake.tick()
    assert len(intake.launched) == 1
    assert intake.launched[0].request.id == rid
    assert intake.launched[0].home is None


def test_a_pushed_secret_probes_and_files_under_the_factory_repo(
    intake: Intake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[object] = []
    monkeypatch.setattr(signin_broker.account_vault, "store_secret", lambda *_a: tmp_path)
    monkeypatch.setattr(signin_broker.account_vault, "fanout_account", lambda *_a, **_kw: {"pc": True})
    monkeypatch.setattr(signin_broker.account_doctor, "run", lambda *args, **_kw: probed.append(args[4]))
    rid = intake.box.request("push-secret")
    secret = intake.relay / f"{rid}.secret"
    secret.write_bytes(b"synthetic")
    secret.chmod(0o600)
    sqlite3.connect(intake.box.world.db).close()

    (entry,) = intake.tick()

    assert (entry.result, entry.error) == ("ok", None)
    assert probed == [REPO]
