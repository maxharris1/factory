"""Restart requests (#2613): `orch settings apply` runs a component's service script."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lib import device_requests, health, heal, settings_apply
from lib.device_requests import Host
from lib.settings_apply import Applier, LocalSpool, run_pass
from tests.procs import alive
from tests.test_settings_apply import FAKE_SERVICE, NOW, OWNER, Box, _orch_yml, holding

WAITERS = frozenset({"waiter:claude-bot", "waiter:codex-bot"})


class Restarts:
    def __init__(self, tmp_path: Path, *, codes: list[int] | None = None,
                 owned: frozenset[str] = WAITERS | {"poller"}, **host: object):
        self.box = Box(tmp_path, codes=codes)
        config = health.load_machines(self.box.machines)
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
        self.applier = dataclasses.replace(self.applier, host=self.host)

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
    config = tmp_path / "config"
    config.mkdir()
    (config / "waiter-autostart-claude-bot").touch()
    (r.box.state / "waiter-claude-bot.stopped").touch()
    host = device_requests.host_for(r.box.machines, None, config, r.box.state,
                                    tmp_path / "orch.db", NOW)
    r.applier = dataclasses.replace(r.applier, host=host)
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

    host = device_requests.host_for(box.machines, None, tmp_path / "config", box.state, db, NOW)

    assert host.reach("pc") == "pc is out of reach: never reached"
    assert host.reach("box") is None
    store.beat(health.DEVICE_PROBE, "pc", pid=7, interval=health.PROBE_SECONDS)
    host = device_requests.host_for(box.machines, None, tmp_path / "config", box.state, db, NOW)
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
                        "pending": ["waiter-codex-bot owned by another account"]}

    r = Restarts(tmp_path / "held", held=frozenset({"waiter:claude-bot"}))
    r.request("waiters")
    line = r.only()
    assert (line["result"], line["error"]) == ("applied", "waiter-claude-bot held stopped")
    assert line["restarted"] == ["waiter-codex-bot"]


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
    r.applier = dataclasses.replace(r.applier, host=None)
    r.request("poller")

    (entry,) = r.run()

    assert (entry.result, entry.error) == ("refused", "restart-unavailable")
    assert settings_apply.describe(entry) == (
        f"settings: {entry.id} refused restart poller@box (restart-unavailable)")


def test_the_cli_restarts_an_owned_waiter(tmp_path: Path, capsys) -> None:
    r = Restarts(tmp_path)
    box = r.box
    box.deploy.mkdir()
    (box.deploy / "waiter-service.sh").write_text(FAKE_SERVICE, encoding="utf-8")
    (box.deploy / "waiter-service.sh").chmod(0o755)
    config = tmp_path / "config"
    config.mkdir()
    (config / "waiter-autostart-codex-bot").touch()
    rid = r.request("waiter:codex-bot")
    service_log = tmp_path / "services.jsonl"

    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(_orch_yml(tmp_path, box.spool)),
         "--machines", str(box.machines), "--deploy", str(box.deploy), "--config", str(config)],
        environ={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "SERVICE_LOG": str(service_log),
                 "ORCH_DB": str(tmp_path / "orch.db")}, clock=lambda: NOW)

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"settings: {rid} applied restart waiter-codex-bot@box restarted waiter-codex-bot" in out.out
    assert [json.loads(line)["argv"][1:] for line in service_log.read_text().splitlines()] == [
        ["codex-bot", "restart"]]


def test_a_real_waiter_restart_request_leaves_a_running_job_alive(tmp_path: Path) -> None:
    from tests.test_waiter_service import _cleanup, _env, _make_home, _starts, _wait_for

    home = _make_home(tmp_path / "home")
    state = home / ".local/state/factory"
    r = Restarts(tmp_path)
    r.applier = Applier(
        machines=r.box.machines, state_dir=state, deploy=settings_apply.ROOT / "deploy",
        approver="maxharris1", environ=_env(home), restart=(), pending=(), claims=holding({}),
        run=heal.run_service, clock=lambda: NOW,
        host=dataclasses.replace(r.host, state=state / heal.STATE_NAME),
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
