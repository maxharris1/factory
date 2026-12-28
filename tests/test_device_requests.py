from __future__ import annotations

import dataclasses
import functools
import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from lib import (
    account_doctor,
    dashboard,
    device_deploy,
    device_requests,
    device_sync,
    health,
    heal,
    self_deploy,
    settings_apply,
)
from lib.device_requests import Host
from lib.queue import SQLiteJobQueue
from lib.settings_apply import Applier, LocalSpool, run_pass
from tests.procs import alive
from tests.test_heal import MACHINES_WITH_ACCOUNTS
from tests.test_settings_apply import FAKE_SERVICE, NOW, OWNER, Box, _orch_yml, holding

pytestmark = pytest.mark.usefixtures("local_overlay")

WAITERS = frozenset({"waiter:claude-bot", "waiter:codex-bot"})


class Restarts:
    def __init__(self, tmp_path: Path, *, codes: list[int] | None = None,
                 owned: frozenset[str] = WAITERS | {"poller"}, **host: object):
        self.box = Box(tmp_path, codes=codes)
        config = health.load_machines(self.box.base)
        self.host = Host(
            device="box", devices=frozenset({"box", "pc"}),
            slots=health.expected_components(config, None).slots,
            owned=owned, held=frozenset(), busy={}, reach=lambda device: None,
            state=self.box.state / heal.STATE_NAME,
        )
        self.applier = self.box.applier
        self.use(**host)
        self.count = 0

    def use(self, **host: object) -> None:
        self.host = dataclasses.replace(self.host, **host)
        self.applier = dataclasses.replace(self.applier, look=lambda now: self.host)

    def request(self, component: str, device: str = "box", *, actor: str = "maxharris1",
                at: float = NOW, **extra: object) -> str:
        self.count += 1
        rid = f"restart-{self.count:04d}-abcdefghij"
        body = {"id": rid, "actor": actor, "requested_at": heal.stamp(at), "target": "restart",
                "device": device, "component": component, **extra}
        path = self.box.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def run(self) -> list[settings_apply.AuditEntry]:
        return run_pass(self.applier, LocalSpool(self.box.spool), OWNER)

    def only(self) -> dict:
        self.run()
        (line,) = self.box.audit()
        return line

    def states(self) -> dict[str, heal.KeyState]:
        return heal.load_state(self.host.state, print)

    def observe(self, *flags: str) -> None:
        config = self.box.tmp / "config"
        config.mkdir()
        for flag in flags:
            (config / flag).touch()
        self.applier = dataclasses.replace(self.applier, look=functools.partial(
            device_requests.host_for, self.box.base, None, config, self.box.state,
            self.box.tmp / "orch.db"))

    def during_first_restart(self, effect: Callable[[], object]) -> None:
        def run(argv, env, log_path) -> int:
            if not self.box.runner.calls:
                effect()
            return self.box.runner(argv, env, log_path)
        self.applier = dataclasses.replace(self.applier, run=run)

    def cli(self, *flags: str, scripts: dict[str, str],
            orch_db: bool = True) -> tuple[int, list[list[str]]]:
        self.box.deploy.mkdir()
        for name, effect in scripts.items():
            (self.box.deploy / name).write_text(FAKE_SERVICE + effect, encoding="utf-8")
            (self.box.deploy / name).chmod(0o755)
        config = self.box.tmp / "config"
        config.mkdir()
        for flag in flags:
            (config / flag).touch()
        service_log = self.box.tmp / "services.jsonl"
        code = settings_apply.main(
            ["apply", "--state", str(self.box.state),
             "--orch", str(_orch_yml(self.box.tmp, self.box.spool)),
             "--machines", str(self.box.base), "--deploy", str(self.box.deploy),
             "--config", str(config)],
            environ={"HOME": str(self.box.tmp), "PATH": "/usr/bin:/bin",
                     "SERVICE_LOG": str(service_log),
                     **({"ORCH_DB": str(self.box.tmp / "orch.db")} if orch_db else {})},
            clock=lambda: NOW)
        ran = ([json.loads(line)["argv"][1:] for line in service_log.read_text().splitlines()]
               if service_log.exists() else [])
        return code, ran


def test_an_owned_waiter_restarts_once_and_is_audited(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    rid = r.request("waiter:claude-bot")

    line = r.only()

    assert r.box.runner.argvs == [[str(r.box.deploy / "waiter-service.sh"), "claude-bot", "restart"]]
    assert line == {**line, "id": rid, "result": "applied", "target": "restart", "device": "box",
                    "field": "waiter-claude-bot", "previous": None, "new": None, "error": None,
                    "restarted": ["waiter-claude-bot"], "pending": []}
    assert not heal.drain_path(r.box.state, "claude-bot").exists(), "a restart never drains"
    assert r.run() == [] and len(r.box.runner.calls) == 1, "a second pass runs nothing"


def test_the_poller_restarts_with_its_stop_wait(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.request("poller")

    assert r.only()["result"] == "applied"
    ((argv, env),) = r.box.runner.calls
    assert argv == [str(r.box.deploy / "poller-service.sh"), "restart"]
    assert env["ORCH_POLL_STOP_WAIT"] == "300"


def test_a_waiter_held_stopped_is_refused(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.observe("waiter-autostart-claude-bot")
    (r.box.state / "waiter-claude-bot.stopped").touch()
    r.request("waiter:claude-bot")

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", "waiter-claude-bot held stopped")
    assert r.box.runner.calls == []


def test_a_fourth_restart_inside_the_window_is_backoff(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.request("waiter:claude-bot")
    r.run()

    key = r.states()["waiter claude-bot @ box"]
    assert (key.attempts, key.restarted_at) == ([NOW], NOW)
    report = {"known": True, "components": [{
        "component": "waiter", "bot": "claude-bot", "device": "box", "state": "down",
        "reason": "stopped", "label": "waiter claude-bot @ box"}]}
    actions = heal.decide(report, r.states(), heal.Facts("box", owned=WAITERS), NOW + 1)
    assert [a for a in actions if a.kind == heal.RESTART] == [], "heal lets it settle"

    for _ in range(3):
        r.request("waiter:claude-bot")
    r.run()

    assert [line["result"] for line in r.box.audit()] == ["applied"] * 3 + ["refused"]
    assert r.box.audit()[-1]["error"] == "waiter-claude-bot backoff: 3 restarts in 30m"
    assert len(r.box.runner.calls) == 3


def test_a_device_out_of_reach_is_refused(tmp_path: Path) -> None:
    r = Restarts(tmp_path, reach=lambda device: f"{device} is out of reach: exited 255")
    r.request("waiter:claude-bot", "pc")

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", "pc is out of reach: exited 255")
    assert r.box.runner.calls == []


def test_reach_comes_from_the_device_probe_in_the_health_file(tmp_path: Path) -> None:
    box = Box(tmp_path)
    db = tmp_path / "orch.db"
    store = health.HealthStore(db, devices={"box", "pc"}, clock=lambda: NOW - 60,
                               uptime=lambda: None)
    store.checked(health.DEVICE_PROBE, "pc", pid=7, interval=health.PROBE_SECONDS)

    host = device_requests.host_for(box.base, None, tmp_path / "config", box.state, db, NOW)

    assert host.reach("pc") == "pc is out of reach: never reached"
    assert host.reach("box") is None
    store.beat(health.DEVICE_PROBE, "pc", pid=7, interval=health.PROBE_SECONDS)
    host = device_requests.host_for(box.base, None, tmp_path / "config", box.state, db, NOW)
    assert host.reach("pc") is None


@pytest.mark.parametrize(
    ("component", "device", "actor", "at", "error"),
    [
        ("waiter:claude-bot", "box", "claude-bot", NOW, "not-approver"),
        ("waiter:claude-bot", "mac", "maxharris1", NOW, "unknown-device"),
        ("waiter:claude-bot", "box", "maxharris1", NOW - 16 * 60, "too-old"),
        ("poller", "pc", "maxharris1", NOW, "no-service"),
        ("waiter:codex-bot", "pc", "maxharris1", NOW, "no-service"),
        ("waiter:cursor-bot", "box", "maxharris1", NOW, "no-service"),
    ],
)
def test_a_request_that_may_not_run_is_refused(tmp_path: Path, component: str, device: str,
                                               actor: str, at: float, error: str) -> None:
    r = Restarts(tmp_path)
    r.request(component, device, actor=actor, at=at)

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", error)
    assert r.box.runner.calls == []


def test_a_busy_sign_in_broker_is_refused_in_heals_words(tmp_path: Path) -> None:
    r = Restarts(tmp_path, owned=frozenset({"signin-broker"}),
                 busy={"signin-broker": heal.SIGNIN_HELD})
    r.use(slots=(*r.host.slots, health.Slot(health.SIGNIN_BROKER, ("box",))))
    r.request("signin-broker")

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", f"signin-broker {heal.SIGNIN_HELD}")
    assert r.box.runner.calls == []


@pytest.mark.parametrize("busy", ["heartbeat", "job", "lane"])
def test_a_busy_qa_worker_is_refused_in_heals_words(tmp_path: Path, busy: str) -> None:
    r = Restarts(tmp_path, owned=frozenset({"qa-worker"}))
    r.use(slots=(*r.host.slots, health.Slot(health.QA_WORKER, ("box",))))
    db = tmp_path / "orch.db"
    health.HealthStore(db, devices={"box"}, clock=lambda: NOW).beat(
        health.QA_WORKER, "box", pid=1, active=busy == "heartbeat")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE jobs (recipient TEXT, state TEXT)")
        connection.execute("CREATE TABLE qa_lanes (state TEXT)")
        if busy == "job":
            connection.execute("INSERT INTO jobs VALUES ('qa', 'running')")
        if busy == "lane":
            connection.execute("INSERT INTO qa_lanes VALUES ('launching')")
    config = tmp_path / "config"
    config.mkdir()
    (config / "qa-worker-autostart").touch()
    host = device_requests.host_for(r.box.base, None, config, r.box.state, db, NOW)
    assert host.busy == {"qa-worker": heal.QA_BUSY}
    r.use(busy=host.busy)
    r.request("qa-worker")

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", f"qa-worker {heal.QA_BUSY}")
    assert r.box.runner.calls == []


def test_an_idle_qa_worker_is_not_busy(tmp_path: Path) -> None:
    box = Box(tmp_path)
    db = tmp_path / "orch.db"
    health.HealthStore(db, devices={"box"}, clock=lambda: NOW).beat(
        health.QA_WORKER, "box", pid=1, active=False)
    host = device_requests.host_for(box.base, None, tmp_path / "config", box.state, db, NOW)
    assert host.busy == {}


def test_a_restart_that_exits_non_zero_is_failed_and_counted(tmp_path: Path) -> None:
    r = Restarts(tmp_path, codes=[1])
    r.request("waiter:claude-bot")

    line = r.only()

    assert (line["result"], line["error"]) == ("failed", "restart waiter-claude-bot exited 1")
    assert r.states()["waiter claude-bot @ pc"].failures == [NOW]


def test_every_waiter_on_the_device_restarts_once(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.request("waiters")

    line = r.only()

    assert [argv[1] for argv in r.box.runner.argvs] == ["claude-bot", "codex-bot"]
    assert (line["result"], line["field"]) == ("applied", "waiters")
    assert line["restarted"] == ["waiter-claude-bot", "waiter-codex-bot"]


def test_an_unowned_waiter_is_pending_and_a_held_one_is_noted(tmp_path: Path) -> None:
    r = Restarts(tmp_path, owned=frozenset({"waiter:claude-bot"}))
    r.request("waiters")
    assert r.only() == {**r.box.audit()[0], "result": "pending", "error": None,
                        "restarted": ["waiter-claude-bot"],
                        "pending": ["waiter-codex-bot owned by another account"
                                    " (no self-heal pass names it)"]}

    r = Restarts(tmp_path / "held", held=frozenset({"waiter:claude-bot"}))
    r.request("waiters")
    line = r.only()
    assert (line["result"], line["error"]) == ("applied", "waiter-claude-bot held stopped")
    assert line["restarted"] == ["waiter-codex-bot"]


def test_another_accounts_waiter_is_pending_and_named(tmp_path: Path) -> None:
    r = Restarts(tmp_path, owned=frozenset({"waiter:claude-bot"}),
                 owners={"waiter:codex-bot": "codex"})
    r.request("waiter:codex-bot")

    line = r.only()

    assert r.box.runner.calls == []
    assert (line["result"], line["pending"], line["error"]) == (
        "pending", ["waiter-codex-bot owned by codex"], None)


def test_a_waiter_no_pass_names_is_pending_for_another_account(tmp_path: Path) -> None:
    r = Restarts(tmp_path, owned=frozenset({"waiter:claude-bot"}),
                 owners={"waiter:claude-bot": "claude"})
    r.request("waiter:codex-bot")

    line = r.only()

    assert r.box.runner.calls == []
    assert (line["result"], line["pending"]) == (
        "pending", ["waiter-codex-bot owned by another account (no self-heal pass names it)"])


def test_the_owner_named_comes_from_the_last_self_heal_pass(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    db = r.box.tmp / "orch.db"
    health.HealthStore(db, devices={"box"}, clock=lambda: NOW).beat(health.POLLER, "box", pid=1)
    heal.publish([heal.Decision("waiter", "box", "codex-bot", "waiter:codex-bot", "none", "ok")],
                 heal.Facts("box", frozenset({"waiter:codex-bot"}), db=db, account="codex"),
                 NOW - 60, print)
    r.observe("waiter-autostart-claude-bot")
    r.request("waiter:codex-bot")

    line = r.only()

    assert r.box.runner.calls == []
    assert (line["result"], line["pending"]) == ("pending", ["waiter-codex-bot owned by codex"])


@pytest.mark.parametrize(("component", "extra", "error"), [
    ("dashboard", {}, "bad-component"),
    ("poller", {"expect": 1}, "bad-keys"),
    ("poller", {"requested_at": "2026-13-45T10:00:00Z"}, "bad-requested_at"),
])
def test_a_malformed_restart_is_refused_by_name(tmp_path: Path, component: str, extra: dict,
                                                error: str) -> None:
    r = Restarts(tmp_path)
    r.request(component, **extra)

    assert (r.only()["error"], r.box.runner.calls) == (error, [])


def test_without_a_host_a_restart_is_unavailable(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.applier = dataclasses.replace(r.applier, look=None)
    r.request("poller")

    (entry,) = r.run()

    assert (entry.result, entry.error) == ("refused", "restart-unavailable")
    assert settings_apply.describe(entry) == (
        f"settings: {entry.id} refused restart poller@box (restart-unavailable)")


def test_the_cli_restarts_an_owned_waiter(tmp_path: Path, capsys) -> None:
    r = Restarts(tmp_path)
    rid = r.request("waiter:codex-bot")

    code, ran = r.cli("waiter-autostart-codex-bot", scripts={"waiter-service.sh": ""})

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"settings: {rid} applied restart waiter-codex-bot@box restarted waiter-codex-bot" in out.out
    assert ran == [["codex-bot", "restart"]]


def test_a_waiter_stopped_during_an_earlier_restart_is_refused(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.request("poller")
    r.request("waiter:codex-bot")
    marker = r.box.state / "waiter-codex-bot.stopped"

    _, ran = r.cli("poller-autostart", "waiter-autostart-codex-bot", scripts={
        "poller-service.sh": f"open({str(marker)!r}, 'w').close()\n",
        "waiter-service.sh": ""})

    assert [(line["result"], line["error"]) for line in r.box.audit()] == [
        ("applied", None), ("refused", "waiter-codex-bot held stopped")]
    assert ran == [["restart"]]


def test_a_device_lost_during_an_earlier_restart_is_refused(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    db = tmp_path / "orch.db"
    health.HealthStore(db, devices={"box", "pc"}, clock=lambda: NOW - 60, uptime=lambda: None).beat(
        health.DEVICE_PROBE, "pc", pid=7, interval=health.PROBE_SECONDS)
    r.request("poller")
    r.request("waiter:claude-bot", "pc")
    lose_pc = (f"sys.path.insert(0, {str(settings_apply.ROOT)!r})\n"
               "from pathlib import Path\n"
               "from lib import health\n"
               f"health.HealthStore(Path({str(db)!r}), devices={{'box', 'pc'}}, clock=lambda: {NOW},\n"
               "                   uptime=lambda: None).checked(\n"
               "    health.DEVICE_PROBE, 'pc', pid=7, interval=health.PROBE_SECONDS)\n")

    _, ran = r.cli("poller-autostart", "waiter-autostart-claude-bot", scripts={
        "poller-service.sh": lose_pc, "waiter-service.sh": ""})

    assert [(line["result"], line["error"]) for line in r.box.audit()] == [
        ("applied", None), ("refused", "pc is out of reach: unreachable, last reached 1m ago")]
    assert ran == [["restart"]]


def test_a_cloud_dev_worker_stopped_before_its_restart_takes_the_lock_is_refused(tmp_path: Path) -> None:
    r = Restarts(tmp_path, codes=[heal.HELD_EXIT], owned=frozenset({"cloud-dev-worker"}),
                 slots=(health.Slot(health.CLOUD_DEV_WORKER, ("box",)),))
    r.request("cloud-dev-worker")

    line = r.only()

    assert r.box.runner.argvs == [
        [str(r.box.deploy / "cloud-dev-worker-service.sh"), "restart", "--unless-held"]]
    assert (line["result"], line["error"], line["restarted"]) == (
        "refused", "cloud-dev-worker held stopped", [])
    assert r.states() == {}


def test_a_waiter_stopped_during_its_siblings_restart_is_held(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    r.observe("waiter-autostart-claude-bot", "waiter-autostart-codex-bot")
    r.during_first_restart((r.box.state / "waiter-codex-bot.stopped").touch)
    r.request("waiters")

    line = r.only()

    assert (line["result"], line["error"]) == ("applied", "waiter-codex-bot held stopped")
    assert line["restarted"] == ["waiter-claude-bot"]
    assert [argv[1] for argv in r.box.runner.argvs] == ["claude-bot"]


def test_heal_lets_a_slow_requested_restart_settle(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    clock = [NOW]
    r.during_first_restart(lambda: clock.__setitem__(0, NOW + heal.SETTLE_SECONDS + 1))
    r.applier = dataclasses.replace(r.applier, clock=lambda: clock[0])
    r.request("poller")

    assert r.only()["result"] == "applied"

    report = {"known": True, "components": [{
        "component": "poller", "bot": "", "device": "box", "state": "down",
        "reason": "stopped", "label": "poller @ box"}]}
    actions = heal.decide(report, r.states(), heal.Facts("box", owned=frozenset({"poller"})), clock[0])
    assert [a for a in actions if a.kind == heal.RESTART] == []


def broker(tmp_path: Path, db: Path) -> Restarts:
    machines = tmp_path / "accounts.yml"
    machines.write_text(MACHINES_WITH_ACCOUNTS, encoding="utf-8")
    r = Restarts(tmp_path, owned=frozenset({"signin-broker"}), db=db, machines=machines)
    r.use(slots=(*r.host.slots, health.Slot(health.SIGNIN_BROKER, ("box",))))
    r.request("signin-broker")
    return r


def test_every_signin_pair_is_reserved_while_a_requested_broker_restart_runs(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    sqlite3.connect(db).close()
    r = broker(tmp_path, db)
    reserved = []

    def reserved_now() -> None:
        with closing(sqlite3.connect(db, isolation_level=None)) as connection:
            reserved.append(account_doctor.signing_out(connection, NOW))
    r.during_first_restart(reserved_now)

    assert r.only()["result"] == "applied"
    assert reserved == [{("claude-b", "box"), ("claude-b", "pc"), ("codex-b", "pc")}]
    with closing(sqlite3.connect(db)) as connection:
        assert account_doctor.signing_out(connection, NOW) == frozenset()


def test_a_requested_broker_restart_is_refused_when_the_fence_cannot_be_taken(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    db.write_bytes(b"not a database")
    r = broker(tmp_path, db)

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", f"signin-broker {heal.SIGNIN_HELD}")
    assert r.box.runner.calls == []


def test_a_real_waiter_restart_request_leaves_a_running_job_alive(tmp_path: Path) -> None:
    from tests.test_waiter_service import _cleanup, _env, _make_home, _starts, _wait_for

    home = _make_home(tmp_path / "home")
    state = home / ".local/state/factory"
    r = Restarts(tmp_path)
    r.applier = Applier(
        machines=r.box.base, state_dir=state, deploy=settings_apply.ROOT / "deploy",
        approver="maxharris1", environ=_env(home), restart=(), pending=(), claims=holding({}),
        run=heal.run_service, clock=lambda: NOW,
        look=lambda now: dataclasses.replace(r.host, state=state / heal.STATE_NAME),
    )
    job = None
    try:
        started = subprocess.run(["bash", str(settings_apply.ROOT / "deploy" / "waiter-service.sh"),
                                  "claude-bot", "start"], env=_env(home), text=True,
                                 capture_output=True, timeout=60, check=False)
        assert started.returncode == 0, started.stderr
        first = _wait_for(lambda: _starts(home))[0]
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                               start_new_session=True)
        r.request("waiter:claude-bot")

        (entry,) = r.run()

        assert (entry.result, entry.restarted) == ("applied", ("waiter-claude-bot",)), entry
        second = _wait_for(lambda: len(_starts(home)) >= 2 and _starts(home)[1])
        assert second != first and not alive(first), "the waiter was restarted"
        time.sleep(0.3)
        assert job.poll() is None and alive(job.pid), "the running job survived the restart"
    finally:
        if job is not None:
            job.kill()
            job.wait()
        _cleanup(home)


def test_the_running_account_is_never_named_as_another_account(tmp_path: Path) -> None:
    r = Restarts(tmp_path)
    db = r.box.tmp / "orch.db"
    health.HealthStore(db, devices={"box"}, clock=lambda: NOW).beat(health.POLLER, "box", pid=1)
    heal.publish([heal.Decision("waiter", "box", "codex-bot", "waiter:codex-bot", "none", "ok")],
                 heal.Facts("box", frozenset({"waiter:codex-bot"}), db=db, account=heal._login()),
                 NOW - 60, print)
    r.observe("waiter-autostart-claude-bot")
    r.request("waiter:codex-bot")

    line = r.only()

    assert r.box.runner.calls == []
    assert (line["result"], line["pending"]) == (
        "pending", ["waiter-codex-bot owned by another account (no self-heal pass names it)"])


@pytest.mark.parametrize("owners", [{}, {"waiter:codex-bot": "a" * 32}])
def test_the_dashboard_shows_a_pending_restart_whole(tmp_path: Path, owners: dict) -> None:
    r = Restarts(tmp_path, owned=frozenset({"waiter:claude-bot"}), owners=owners)
    r.request("waiter:codex-bot")
    line = r.only()

    (row,) = dashboard._settings_results(r.box.state / settings_apply.AUDIT_NAME, None)

    assert row["pending"] == line["pending"]


OLD = "a" * 40
NEW = "b" * 40


class FakeDeploys:
    def __init__(self, host: self_deploy.Outcome | None = None, remote: object = None):
        self.host = host
        self.remote_results = remote
        self.calls: list[tuple[str, str]] = []

    def orch_host(self, device: str) -> self_deploy.Outcome:
        self.calls.append(("orch_host", device))
        return self.host

    def remote(self, device: str) -> list[device_deploy.Result] | None:
        self.calls.append(("remote", device))
        if isinstance(self.remote_results, Exception):
            raise self.remote_results
        return self.remote_results


class Updates(Restarts):
    def __init__(self, tmp_path: Path, *, host: self_deploy.Outcome | None = None,
                 remote: object = None, **kwargs: object):
        super().__init__(tmp_path, **kwargs)
        self.deploys = FakeDeploys(host, remote)
        self.applier = dataclasses.replace(self.applier, deploys=device_requests.Deploys(
            orch_host=self.deploys.orch_host, remote=self.deploys.remote))

    def update(self, device: str = "box", *, actor: str = "maxharris1", at: float = NOW,
               **extra: object) -> str:
        self.count += 1
        rid = f"code-{self.count:04d}-abcdefghij"
        body = {"id": rid, "actor": actor, "requested_at": heal.stamp(at), "target": "update-code",
                "device": device, **extra}
        path = self.box.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid


@pytest.mark.parametrize(("kind", "result", "error", "previous", "new"), [
    (self_deploy.DEPLOYED, "applied", None, OLD[:12], NEW[:12]),
    (self_deploy.UP_TO_DATE, "applied", None, OLD[:12], NEW[:12]),
    (self_deploy.SKIPPED, "pending", "skipped: why", None, None),
    (self_deploy.REFUSED, "refused", "refused: why", None, None),
    (self_deploy.CONFLICT, "refused", "conflict: why", None, None),
    (self_deploy.FETCH_FAILED, "failed", "fetch-failed: why", None, None),
    (self_deploy.ROLLED_BACK, "failed", "rolled-back: why", None, None),
    (self_deploy.INSTALL_FAILED, "failed", "install-failed: why", OLD[:12], NEW[:12]),
    (self_deploy.WOULD_DEPLOY, "failed", "would-deploy: why", None, None),
])
def test_updating_the_orch_host_runs_its_deploy_and_reports_the_outcome(
    tmp_path: Path, kind: str, result: str, error: str | None, previous: str | None, new: str | None
) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(kind, "why", OLD, NEW))
    rid = r.update()

    line = r.only()

    assert line == {**line, "id": rid, "target": "update-code", "device": "box", "field": "code",
                    "result": result, "error": error, "previous": previous, "new": new,
                    "restarted": [], "pending": []}
    assert r.deploys.calls == [("orch_host", "box")]


def deployed(state: str, bot: str = "claude-bot", detail: str = "",
             sha: str | None = NEW, reachable: bool = True) -> device_deploy.Result:
    harness = bot.removesuffix("-bot")
    return device_deploy.Result(
        device_deploy.Target("pc", harness, bot, "/srv/factory", None), state, detail, sha,
        reachable)


@pytest.mark.parametrize(("remote", "result", "error", "new"), [
    ([deployed("synced"), deployed("synced", "codex-bot")], "applied", None, NEW[:12]),
    ([deployed("synced"), deployed("unreachable", "codex-bot", "ssh failed", OLD, False)],
     "refused", "pc is out of reach: ssh failed", None),
    ([deployed("refused", detail="tracked files have local changes", sha=OLD),
      deployed("synced", "codex-bot")],
     "refused", "claude-bot: tracked files have local changes", None),
    ([deployed("lagging", sha=OLD), deployed("deploying", "codex-bot", "busy", OLD)],
     "pending", "claude-bot lagging; codex-bot deploying: busy", None),
    (None, "pending", "a device deploy pass is running", None),
    ([], "refused", "not in the pool", None),
    (device_deploy.NoCheckout("cannot read the box checkout's HEAD or origin"),
     "failed", "cannot read the box checkout's HEAD or origin", None),
])
def test_updating_a_remote_device_runs_the_device_deploy_for_it_alone(
    tmp_path: Path, remote: object, result: str, error: str | None, new: str | None
) -> None:
    r = Updates(tmp_path, remote=remote)
    r.update("pc")

    line = r.only()

    assert (line["result"], line["error"], line["previous"], line["new"]) == (
        result, error, None, new)
    assert (line["device"], line["field"]) == ("pc", "code")
    assert r.deploys.calls == [("remote", "pc")]


@pytest.mark.parametrize("state", sorted(device_sync.BLOCKS_HARNESS))
def test_a_remote_device_out_of_reach_is_refused_as_out_of_reach_whatever_its_last_state(
    tmp_path: Path, state: str
) -> None:
    r = Updates(tmp_path, remote=[deployed(state, detail="previous state", sha=OLD,
                                           reachable=False)])
    r.update("pc")

    line = r.only()

    assert (line["result"], line["error"], line["new"]) == (
        "refused", "pc is out of reach: ssh failed", None)


@pytest.mark.parametrize(("device", "actor", "at", "reach", "error"), [
    ("box", "claude-bot", NOW, None, "not-approver"),
    ("mac", "maxharris1", NOW, None, "unknown-device"),
    ("box", "maxharris1", NOW - 16 * 60, None, "too-old"),
    ("pc", "maxharris1", NOW, "pc is out of reach: exited 255", "pc is out of reach: exited 255"),
])
def test_an_update_that_may_not_run_is_refused_before_any_deploy(
    tmp_path: Path, device: str, actor: str, at: float, reach: str | None, error: str
) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(self_deploy.DEPLOYED, "", OLD, NEW),
                remote=[deployed("synced")], reach=lambda name: reach)
    r.update(device, actor=actor, at=at)

    line = r.only()

    assert (line["result"], line["error"]) == ("refused", error)
    assert r.deploys.calls == []


def test_without_deploys_an_update_is_unavailable(tmp_path: Path) -> None:
    r = Updates(tmp_path)
    r.applier = dataclasses.replace(r.applier, deploys=None)
    r.update()

    assert (r.only()["result"], r.box.audit()[0]["error"]) == ("refused", "update-unavailable")


@pytest.mark.parametrize(("extra", "error"), [
    ({"component": "poller"}, "bad-keys"),
    ({"requested_at": "2026-13-45T10:00:00Z"}, "bad-requested_at"),
    ({"device": 7}, "bad-device"),
])
def test_a_malformed_update_is_refused_by_name(tmp_path: Path, extra: dict, error: str) -> None:
    r = Updates(tmp_path)
    r.update(**extra)

    assert (r.only()["error"], r.deploys.calls) == (error, [])


def test_updates_apply_after_every_other_request_in_the_pass(tmp_path: Path) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(self_deploy.UP_TO_DATE, "", NEW, NEW))
    update = r.update()
    restart = r.request("poller")
    assert update < restart

    r.run()

    assert [(line["id"], line["result"]) for line in r.box.audit()] == [
        (restart, "applied"), (update, "applied")]


def test_an_update_that_moved_the_orch_host_ends_the_pass(tmp_path: Path) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(self_deploy.DEPLOYED, "", OLD, NEW),
                remote=[deployed("synced")])
    here = r.update()
    there = r.update("pc")

    (entry,) = r.run()

    assert entry.id == here and device_requests.moved_here(entry)
    assert r.deploys.calls == [("orch_host", "box")]
    (later,) = r.run()
    assert (later.id, later.result) == (there, "applied")


def test_an_update_that_left_the_orch_host_alone_does_not_end_the_pass(tmp_path: Path) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(self_deploy.UP_TO_DATE, "", NEW, NEW),
                remote=[deployed("synced")])
    r.update()
    r.update("pc")

    assert len(r.run()) == 2


def test_an_applied_host_update_describes_the_commits(tmp_path: Path) -> None:
    r = Updates(tmp_path, host=self_deploy.Outcome(self_deploy.DEPLOYED, "", OLD, NEW))
    rid = r.update()

    (entry,) = r.run()

    assert settings_apply.describe(entry) == (
        f"settings: {rid} applied update-code@box {OLD[:12]} -> {NEW[:12]}")


def test_a_failed_remote_update_describes_its_error(tmp_path: Path) -> None:
    r = Updates(tmp_path, remote=[deployed("refused", detail="dirty", sha=OLD)])
    rid = r.update("pc")

    (entry,) = r.run()

    assert settings_apply.describe(entry) == (
        f"settings: {rid} refused update-code@pc (claude-bot: dirty)")


def test_the_cli_updates_the_orch_host_through_its_deploy(tmp_path: Path, capsys,
                                                          monkeypatch) -> None:
    r = Updates(tmp_path)
    rid = r.update()
    calls = []

    def deploy(checkout, state_dir, **kwargs):
        calls.append((checkout, state_dir, kwargs))
        return self_deploy.Outcome(self_deploy.DEPLOYED, "", OLD, NEW)

    def no_remote(**kwargs):
        raise AssertionError("the orch host never runs the device deploy")

    monkeypatch.setattr(self_deploy, "deploy", deploy)
    monkeypatch.setattr(device_deploy, "deploy_devices", no_remote)

    code, ran = r.cli(scripts={})

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"settings: {rid} applied update-code@box {OLD[:12]} -> {NEW[:12]}" in out.out
    ((checkout, state_dir, kwargs),) = calls
    assert (checkout, state_dir, kwargs["device"]) == (self_deploy.ROOT, r.box.state, "box")
    assert kwargs["environ"]["HOME"] == str(r.box.tmp)
    assert ran == []


def test_the_cli_hands_the_orch_host_deploy_the_database_it_resolved(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    r = Updates(tmp_path)
    r.update()
    db = r.box.state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW)
    seen = []

    def deploy(checkout, state_dir, **kwargs):
        seen.append(kwargs["environ"].get("ORCH_DB"))
        return self_deploy.Outcome(self_deploy.UP_TO_DATE, "", NEW, NEW)

    monkeypatch.setattr(self_deploy, "deploy", deploy)

    code, _ = r.cli(scripts={}, orch_db=False)

    assert code == 0, capsys.readouterr().err
    assert seen == [str(db)]


def test_the_cli_updates_a_remote_device_through_the_device_deploy(tmp_path: Path, capsys,
                                                                   monkeypatch) -> None:
    r = Updates(tmp_path)
    rid = r.update("pc")
    calls = []

    def deploy_devices(**kwargs):
        calls.append(kwargs)
        return [deployed("synced")]

    monkeypatch.setattr(device_deploy, "deploy_devices", deploy_devices)

    code, _ = r.cli(scripts={})

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"settings: {rid} applied update-code@pc at {NEW[:12]}" in out.out
    ((kwargs),) = calls
    assert (kwargs["only"], kwargs["checkout"], kwargs["state_dir"]) == (
        "pc", self_deploy.ROOT, r.box.state)
    assert [d.name for d in kwargs["machines"].devices] == ["box", "pc"]
