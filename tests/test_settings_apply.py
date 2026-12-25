"""`orch settings apply` (#777): Mission Control device settings, applied on the orch host."""

from __future__ import annotations

import dataclasses
import fcntl
import functools
import hashlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lib import (
    attention,
    cli,
    dashboard_push,
    heal,
    health,
    intake_pause,
    item_owner,
    linear_act,
    linear_upload,
    live_settings,
    max_actions,
    role_router,
    routing_settings,
    settings_apply,
)
from lib.commands import poll as poll_command
from lib.dashboard import collect_snapshot
from lib.dashboard_config import PushConfig, SettingsConfig
from lib.dashboard_pages import inbox, machine, mc_shell
from lib.dispatch.schema import StateSchema
from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool
from lib.dispatcher import Dispatcher
from lib.grok_delivery import PullDriverDelivery
from lib.orchestrator_pull import claim_next
from lib.poll_source import HTTPResult
from lib.machines_yml import load_machines_yml
from lib.orch_yml import load_orch_yml
from lib.queue import JobRequest, SQLiteJobQueue
from lib.settings_apply import Applier, LocalSpool, SshSpool, run_pass
from lib.worktrees import pid_alive, process_start
from tests.test_linear_upload import Recorder, ok, page
from tests import test_remote_start as remote
from tests import test_waiter
from tests.pool_helpers import poller_adopts
from tests.test_dashboard_http import (  # noqa: F401
    Client, SNAPSHOT, actions_site, fake_github, serve_actions, settings_client, site, spool,
)
from tests.procs import alive
from tests.test_dashboard import add_ticket, make_db
from tests.test_harness_report import Db
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions

pytestmark = pytest.mark.usefixtures("local_overlay")

ROOT = Path(__file__).resolve().parents[1]
OWNER = pwd.getpwuid(os.getuid()).pw_name
NOW = 1_800_000_000.0
TOKEN = "ghp_FAKEtokenFAKEtokenFAKEtokenFAKE1234"
WEBHOOK = "fake-webhook-secret-value-987"

MACHINES = """\
# machines.yml schema v1. Hand-edited; comments stay.
orch_host: box
devices:
  # The orch host.
  - name: box
    local: true
    slot_max: 6  # memory is tight
    harnesses:
      claude: claude-bot
      codex: codex-bot
  # The PC.
  - name: pc
    tailscale_name: pc.example.ts.net
    enabled: true
    slot_max: 3
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
"""

ALL = ("poller", "waiter:claude-bot", "waiter:codex-bot", "waiter:cursor-bot")


class Runner:
    def __init__(self, codes: list[int] | None = None):
        self.codes = list(codes or [])
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv, env, log_path) -> int:
        self.calls.append((list(argv), dict(env)))
        return self.codes.pop(0) if self.codes else 0

    @property
    def argvs(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls]


def holding(running: dict[str, int]):
    @contextmanager
    def lock():
        yield settings_apply.Held(running=lambda config: running,
                                  commit_version=lambda machines: None,
                                  pairs=lambda config: [],
                                  hold=lambda account, device, owner, now: True)

    return lock


_OMIT = object()
LINEAR_UUID = "3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"
OTHER_UUID = "0f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"
ANSWER_BODY = "<!-- orch:v1 kind=answers from=approver role=approver -->\n\nThe answer."


class Box:
    def __init__(self, tmp_path: Path, *, running: dict[str, int] | None = None,
                 codes: list[int] | None = None, environ: dict[str, str] | None = None,
                 db: Path | None = None, routing: Path | None = None):
        self.tmp = tmp_path
        self.base = tmp_path / "checkout" / "machines.yml"
        self.base.parent.mkdir(parents=True)
        self.base.write_text("{}\n", encoding="utf-8")
        self.machines = self.base.with_name("machines.local.yml")
        self.machines.write_text(MACHINES, encoding="utf-8")
        self.original = self.machines.read_bytes()
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.deploy = tmp_path / "deploy"
        self.spool = tmp_path / "spool"
        self.spool.mkdir()
        self.spool.chmod(0o755)
        self.runner = Runner(codes)
        extra = {} if routing is None else {"routing": routing}
        self.applier = Applier(
            machines=self.base, state_dir=self.state, deploy=self.deploy,
            approver="maxharris1", environ=environ or {}, restart=ALL[:3],
            pending=("waiter-cursor-bot",), claims=holding(running or {}),
            run=self.runner, clock=lambda: NOW, db=db, **extra,
        )
        self.count = 0

    def request(self, device="box", field="slot_max", expect=6, value=4,
                actor="maxharris1", **extra) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body = {"id": rid, "actor": actor, "requested_at": "2026-11-17T10:00:00Z",
                "device": device, "field": field, "expect": expect, "value": value, **extra}
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def routing(self, op: str = "save", *, expect: object = None, value: object = _OMIT,
                actor: str = "maxharris1", omit: tuple[str, ...] = (), **extra) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body: dict[str, object] = {
            "id": rid, "actor": actor, "requested_at": "2026-11-17T10:00:00Z",
            "target": "routing", "op": op, "expect": expect,
        }
        if value is not _OMIT:
            body["value"] = value
        body.update(extra)
        for key in omit:
            body.pop(key, None)
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def add_model(self, harness: object = "codex", model: object = "gpt-custom", **extra) -> str:
        return self.routing("add-model", omit=("expect",), harness=harness, model=model, **extra)

    def remove_model(self, harness: object = "codex", model: object = "gpt-custom", **extra) -> str:
        return self.routing("remove-model", omit=("expect",), harness=harness, model=model, **extra)

    def intake(self, expect: object, value: object, *, actor: str = "maxharris1",
               **extra) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body = {"id": rid, "actor": actor, "requested_at": "2026-11-17T10:00:00Z",
                "target": "intake", "expect": expect, "value": value, **extra}
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def owner(
        self,
        op: str = "pass",
        *,
        repo: str = "maxharris1/factory",
        ticket_id: str = "42",
        subject: str = "wait",
        expect: object = _OMIT,
        note: object = _OMIT,
        actor: str = "maxharris1",
        omit: tuple[str, ...] = (),
        **extra,
    ) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body: dict[str, object] = {
            "id": rid,
            "actor": actor,
            "requested_at": "2026-11-17T10:00:00Z",
            "target": "owner",
            "op": op,
            "repo": repo,
            "ticket_id": ticket_id,
            "subject": subject,
            "expect": (
                {"state": "waiting-max", "why": "question", "comment_id": "q-42"}
                if expect is _OMIT
                else expect
            ),
        }
        if note is not _OMIT:
            body["note"] = note
        body.update(extra)
        for key in omit:
            body.pop(key, None)
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def take(self, items: object, **kwargs) -> str:
        return self.owner("take", omit=("repo", "ticket_id", "subject", "expect"),
                          items=items, **kwargs)

    def fault(self, **kwargs) -> str:
        fields = {"fault": "unreachable", "device": "pc", "text": "pc cannot be reached", **kwargs}
        return self.owner("fault", omit=("repo", "ticket_id", "subject", "expect"), **fields)

    def linear_act(self, *, omit: tuple[str, ...] = (), **overrides) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body: dict[str, object] = {
            "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
            "target": "linear-act", "repo": "owner/repo", "ticket_id": "ENG-7", "action": "answer",
            "expect_state": "waiting-max", "expect_why": "question",
            "expect_comment_id": LINEAR_UUID, "body": ANSWER_BODY, **overrides,
        }
        for key in omit:
            body.pop(key)
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def run(self, owner: str = OWNER):
        return run_pass(self.applier, LocalSpool(self.spool), owner)

    def audit(self) -> list[dict]:
        path = self.state / settings_apply.AUDIT_NAME
        return [json.loads(line) for line in path.read_text().splitlines()]

    def backups(self) -> list[Path]:
        return sorted(self.machines.parent.glob("machines.local.yml.bak-settings-*"))

    def unchanged(self) -> None:
        assert self.machines.read_bytes() == self.original, "machines.yml is byte-identical"
        assert self.backups() == [], "no backup on a refusal"
        assert self.runner.calls == [], "nothing restarted"


def changed_lines(before: str, after: str) -> list[tuple[str | None, str | None]]:
    old, new = before.splitlines(), after.splitlines()
    if len(old) == len(new):
        return [(a, b) for a, b in zip(old, new) if a != b]
    index = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), len(old))
    assert old[index:] == new[index + 1:], "only one line was inserted"
    return [(None, new[index])]


def test_the_approvers_request_is_applied_backed_up_audited_and_restarted(tmp_path: Path) -> None:
    box = Box(tmp_path)
    rid = box.request()

    (entry,) = box.run()

    assert entry.result == "pending", entry
    (line,) = box.audit()
    assert set(line) == {"id", "actor", "requested_at", "applied_at", "device", "field",
                         "previous", "new", "result", "error", "backup", "restarted", "pending",
                         "version", "target", "account"}
    assert {k: line[k] for k in ("id", "actor", "requested_at", "applied_at", "device",
                                 "field", "previous", "new", "result", "error", "target",
                                 "account")} == {
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": "box", "field": "slot_max",
        "previous": 6, "new": 4, "result": "pending", "error": None, "target": None,
        "account": None}
    assert line["restarted"] == ["poller", "waiter-claude-bot", "waiter-codex-bot"]
    assert line["pending"] == ["waiter-cursor-bot"]
    (backup,) = box.backups()
    assert backup.name == line["backup"] == "machines.local.yml.bak-settings-20270115T080000Z"
    assert backup.parent == box.machines.parent
    assert backup.read_bytes() == box.original
    assert changed_lines(MACHINES, box.machines.read_text()) == [
        ("    slot_max: 6  # memory is tight", "    slot_max: 4  # memory is tight")]
    assert box.runner.argvs == [
        [str(box.deploy / "poller-service.sh"), "restart"],
        [str(box.deploy / "waiter-service.sh"), "claude-bot", "restart"],
        [str(box.deploy / "waiter-service.sh"), "codex-bot", "restart"],
    ]
    assert box.runner.calls[0][1]["ORCH_POLL_STOP_WAIT"] == heal.POLLER_STOP_WAIT


def test_a_new_key_is_one_inserted_line_and_every_comment_stays(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.request(field="drain", expect=False, value=True)

    (entry,) = box.run()

    assert entry.result == "pending", entry
    after = box.machines.read_text()
    assert changed_lines(MACHINES, after) == [(None, "    drain: true")]
    for line in MACHINES.splitlines():
        if line.lstrip().startswith("#"):
            assert line in after.splitlines()


@pytest.mark.parametrize("actor", ["claude-bot", "grok", "x[bot]", "someone-else", "maxharris1[bot]"])
def test_anyone_but_the_approver_is_refused(tmp_path: Path, actor: str) -> None:
    box = Box(tmp_path)
    box.request(actor=actor)

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.actor) == ("refused", "not-approver", actor)
    box.unchanged()


def test_the_approver_login_matches_case_insensitively(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.request(actor="MaxHarris1")
    assert box.run()[0].result == "pending"


@pytest.mark.parametrize("value", [0, -1, 65, True, "6", None, 4.0])
def test_a_bad_slot_max_is_refused_without_a_backup(tmp_path: Path, value: object) -> None:
    box = Box(tmp_path)
    box.request(value=value)

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.previous) == ("refused", "bad-value", 6)
    box.unchanged()


@pytest.mark.parametrize(
    ("request_args", "error"),
    [
        ({"expect": 5}, "changed"),
        ({"device": "mac"}, "unknown-device"),
        ({"field": "workdir_root", "expect": "/a", "value": "/b"}, "bad-field"),
        ({"field": "enabled", "expect": True, "value": "false"}, "bad-value"),
        ({"value": 6}, "no-change"),
    ],
)
def test_a_stale_or_unknown_request_is_refused(tmp_path: Path, request_args: dict, error: str) -> None:
    box = Box(tmp_path)
    box.request(**request_args)

    (entry,) = box.run()

    assert (entry.result, entry.error) == ("refused", error)
    box.unchanged()


def test_a_field_machines_local_yml_sets_edits_local_overlay(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.base.write_text(MACHINES, encoding="utf-8")
    local = box.machines
    local.write_text("devices:\n  - name: box\n    slot_max: 5\n", encoding="utf-8")
    box.request(expect=5, value=4)

    (entry,) = box.run()

    assert (entry.result, entry.error) == ("pending", None)
    assert local.read_text(encoding="utf-8") == "devices:\n  - name: box\n    slot_max: 4\n"
    assert box.base.read_text(encoding="utf-8") == MACHINES


def test_bootstrap_and_refresh_gh_call_run_with_three_positional_args(tmp_path: Path) -> None:
    from dataclasses import replace

    box = Box(tmp_path)
    deploy = tmp_path / "deploy"
    deploy.mkdir(exist_ok=True)
    installer = deploy / "app-token-service.sh"
    installer.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    seen: list[tuple[list[str], dict[str, str], Path]] = []

    def strict_run(argv: list[str], env: dict[str, str], log_path: Path) -> int:
        seen.append((argv, env, log_path))
        return 0

    box.applier = replace(box.applier, deploy=deploy, run=strict_run, db=None)
    req = settings_apply.parse_request(
        json.dumps({
            "id": "req-boot-0000001", "target": "bootstrap", "device": "box",
            "actor": "maxharris1", "requested_at": "2027-01-15T07:59:00Z",
        }).encode(),
        "req-boot-0000001",
    )
    entry = box.applier.apply(req)
    assert entry.result == "applied", entry
    assert len(seen) == 1
    assert seen[0][0] == [str(installer), "once"]
    assert seen[0][2] == box.state / "app-token-service.log"


def test_a_field_the_overlay_leaves_alone_still_applies(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.base.write_text(MACHINES, encoding="utf-8")
    box.machines.write_text(
        "# mine\ndevices:\n  - name: box\n    slot_max: 5\n", encoding="utf-8")
    box.request(field="drain", expect=False, value=True)
    assert box.run()[0].result == "pending"
    assert box.machines.read_text(encoding="utf-8") == (
        "# mine\ndevices:\n  - name: box\n    drain: true\n    slot_max: 5\n")
    assert box.base.read_text(encoding="utf-8") == MACHINES


@pytest.mark.parametrize("before", [None, "", "# nothing yet\n", "devices:\n  - name: pc\n    slot_max: 1\n"])
def test_a_device_only_the_base_file_names_gets_a_minimal_overlay_entry(tmp_path: Path, before: str | None) -> None:
    box = Box(tmp_path)
    box.base.write_text(MACHINES, encoding="utf-8")
    box.machines.unlink()
    if before is not None:
        box.machines.write_text(before, encoding="utf-8")
    box.request(expect=6, value=4)

    (entry,) = box.run()

    assert (entry.result, entry.error) == ("pending", None)
    assert box.base.read_text(encoding="utf-8") == MACHINES, "the base file is never written"
    text = box.machines.read_text(encoding="utf-8")
    assert text.startswith(before or "") and text.count("name: box") == 1
    assert {"name": "box", "slot_max": 4} in yaml.safe_load(text)["devices"]


def test_a_failed_restart_removes_an_overlay_it_made(tmp_path: Path) -> None:
    box = Box(tmp_path, codes=[1])
    box.base.write_text(MACHINES, encoding="utf-8")
    box.machines.unlink()
    box.request(expect=6, value=4)

    (entry,) = box.run()

    assert entry.result == "failed", entry
    assert not box.machines.exists()
    assert box.base.read_text(encoding="utf-8") == MACHINES


def test_a_failed_restart_never_overwrites_a_later_edit(tmp_path: Path) -> None:
    box = Box(tmp_path)
    later = MACHINES + "# a hand edit during the restart\n"

    def run(argv, env, log_path) -> int:
        box.machines.write_text(later, encoding="utf-8")
        return 1

    box.applier = settings_apply.replace(box.applier, run=run)
    box.request(expect=6, value=4)

    (entry,) = box.run()

    assert entry.result == "failed" and "edited since" in entry.error, entry
    assert box.machines.read_text(encoding="utf-8") == later


def test_a_write_waits_for_the_one_settings_lock_and_then_defers(tmp_path: Path, monkeypatch) -> None:
    from lib import config_home, config_move

    box = Box(tmp_path)
    monkeypatch.setattr(config_move, "LOCK_SECONDS", 0.3)
    rid = box.request(expect=6, value=4)
    with config_move.settings_lock(config_home.folder(settings_apply.ROOT)):
        assert box.run() == []
        box.unchanged()
    (entry,) = box.run()
    assert (entry.id, entry.result) == (rid, "pending")


def test_disabling_a_device_that_holds_a_running_job_is_refused(tmp_path: Path) -> None:
    box = Box(tmp_path, running={"box": 3})
    box.request(field="enabled", expect=True, value=False)

    (entry,) = box.run()

    assert entry.result == "refused"
    assert entry.error == "box holds 3 running job(s); drain it first"
    box.unchanged()


def test_disabling_an_idle_device_applies(tmp_path: Path) -> None:
    box = Box(tmp_path, running={"box": 3})
    box.request(device="pc", field="enabled", expect=True, value=False)

    (entry,) = box.run()

    assert entry.result == "pending", entry
    assert changed_lines(MACHINES, box.machines.read_text()) == [
        ("    enabled: true", "    enabled: false")]


@pytest.mark.parametrize(
    ("owner", "file_mode", "dir_mode", "error"),
    [
        ("dash", 0o644, 0o755, "untrusted-owner"),
        (OWNER, 0o664, 0o755, "untrusted-mode"),
        (OWNER, 0o646, 0o755, "untrusted-mode"),
        (OWNER, 0o644, 0o775, "spool-writable-by-others"),
        (OWNER, 0o644, 0o777, "spool-writable-by-others"),
    ],
)
def test_an_untrusted_request_file_is_refused(
    tmp_path: Path, owner: str, file_mode: int, dir_mode: int, error: str
) -> None:
    box = Box(tmp_path)
    rid = box.request()
    (box.spool / f"{rid}.json").chmod(file_mode)
    box.spool.chmod(dir_mode)

    (entry,) = box.run(owner)

    assert (entry.id, entry.result, entry.error) == (rid, "refused", error)
    assert (entry.actor, entry.device, entry.new) == (None, None, None), "nothing echoed"
    box.unchanged()


def test_a_symlinked_request_file_is_refused(tmp_path: Path) -> None:
    box = Box(tmp_path)
    rid = box.request()
    target = tmp_path / "elsewhere.json"
    (box.spool / f"{rid}.json").rename(target)
    (box.spool / f"{rid}.json").symlink_to(target)

    (entry,) = box.run()

    assert (entry.result, entry.error) == ("refused", "not-a-regular-file")
    box.unchanged()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"not json", "not-json"),
        (b'{"id": "x"}', "bad-keys"),
    ],
)
def test_a_malformed_request_is_refused_by_its_file_name(tmp_path: Path, body: bytes, error: str) -> None:
    box = Box(tmp_path)
    path = box.spool / "malformed-request-0001.json"
    path.write_bytes(body)
    path.chmod(0o644)

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error) == ("malformed-request-0001", "refused", error)
    box.unchanged()


def test_a_second_pass_applies_nothing_again(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.request()
    box.request(actor="someone-else")
    assert [e.result for e in box.run()] == ["pending", "refused"]
    after = box.machines.read_bytes()
    calls = len(box.runner.calls)

    assert box.run() == []

    assert box.machines.read_bytes() == after
    assert len(box.runner.calls) == calls
    assert len(box.audit()) == 2
    assert len(box.backups()) == 1


def test_a_restart_killed_while_the_service_was_stopped_is_still_restarted_by_the_rollback(tmp_path: Path) -> None:
    box = Box(tmp_path)
    calls: list[list[str]] = []

    def killed_once(argv, env, log):
        calls.append(argv)
        if len(calls) == 1:
            (box.state / "poller.stopped").touch()
            return 124
        return 0

    box.applier = dataclasses.replace(box.applier, run=killed_once)
    box.request()
    (entry,) = run_pass(box.applier, LocalSpool(box.spool), OWNER)
    assert entry.result == "failed" and box.machines.read_bytes() == box.original
    assert calls[1] == calls[0], "the poller comes back"


@pytest.mark.parametrize("held, failing, tried", [("waiter-codex-bot", 1, 0), ("poller", 2, 1)])
def test_a_rollback_leaves_a_service_the_operator_stopped_meanwhile(
    tmp_path: Path, held: str, failing: int, tried: int
) -> None:
    box = Box(tmp_path)
    calls: list[str] = []

    def fails_once(argv, env, log):
        calls.append(" ".join(argv))
        if len(calls) != failing:
            return 0
        (box.state / f"{held}.stopped").touch()
        return 1

    box.applier = dataclasses.replace(box.applier, run=fails_once)
    box.request()
    (entry,) = run_pass(box.applier, LocalSpool(box.spool), OWNER)
    assert entry.result == "failed"
    assert sum(held.removeprefix("waiter-") in call for call in calls) == tried


def test_a_failed_restart_restores_the_backup_restarts_again_and_records_failed(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, codes=[0, 1])
    box.request()

    (entry,) = box.run()

    assert entry.result == "failed"
    assert entry.error == (
        "restart waiter-claude-bot exited 1; restored machines.local.yml.bak-settings-20270115T080000Z")
    assert box.machines.read_bytes() == box.original, "the old file is back"
    (backup,) = box.backups()
    assert backup.read_bytes() == box.original
    poller = [str(box.deploy / "poller-service.sh"), "restart"]
    claude = [str(box.deploy / "waiter-service.sh"), "claude-bot", "restart"]
    codex = [str(box.deploy / "waiter-service.sh"), "codex-bot", "restart"]
    assert box.runner.argvs == [poller, claude, poller, claude, codex]
    assert box.audit()[0]["result"] == "failed"


def test_a_failed_restart_never_undoes_an_enable_under_a_job_claimed_since(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, running={"pc": 1}, codes=[0, 1])
    box.machines.write_text(MACHINES.replace("enabled: true", "enabled: false"), encoding="utf-8")
    box.request(device="pc", field="enabled", expect=False, value=True)

    (entry,) = box.run()

    assert entry.result == "failed"
    assert entry.error == "restart waiter-claude-bot exited 1; not restored: pc holds 1 running job(s)"
    assert "    enabled: true" in box.machines.read_text(), "pc stays enabled under its job"


def test_two_applies_in_one_second_keep_both_backups(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.request()
    box.request(field="drain", expect=False, value=True)

    assert [e.result for e in box.run()] == ["pending", "pending"]

    first, second = box.backups()
    assert first.read_bytes() == box.original
    assert "drain" not in second.read_text() and "slot_max: 4" in second.read_text()


def test_a_pass_applies_requests_in_the_order_they_were_asked_for(tmp_path: Path) -> None:
    box = Box(tmp_path)
    later = box.owner("fault", omit=("repo", "ticket_id", "subject", "expect"), fault="unreachable",
                      device="pc", text="pc cannot be reached", requested_at="2026-12-04T10:00:05Z")
    earlier = box.owner("fault", omit=("repo", "ticket_id", "subject", "expect"), fault="unreachable",
                        device="pc", text="pc cannot be reached", requested_at="2026-12-04T10:00:00Z")

    box.run()

    assert [row["id"] for row in box.audit()] == [earlier, later]


def test_the_ssh_spool_lists_and_reads_the_spool_in_one_call(tmp_path: Path) -> None:
    box = Box(tmp_path)
    rid = box.request()
    (box.spool / ".pending.tmp").write_text("{}")
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        assert argv[:6] == ["ssh", "-F", "/home/box/.ssh/config", "-o", "BatchMode=yes", "--"]
        assert argv[6] == "pc-wsl-cursor-bot"
        return subprocess.run(["sh", "-c", argv[7]], capture_output=True, text=True,
                              timeout=kwargs["timeout"], check=False)

    spool = SshSpool("pc-wsl-cursor-bot", str(box.spool), ssh_config="/home/box/.ssh/config",
                     runner=runner)
    (entry,) = run_pass(box.applier, spool, OWNER)

    assert len(calls) == 1
    assert (entry.id, entry.result) == (rid, "pending")


def test_the_ssh_spool_refuses_a_group_writable_spool(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.request()
    box.spool.chmod(0o775)

    def runner(argv, **kwargs):
        return subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)

    (entry,) = run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)

    assert entry.error == "spool-writable-by-others"
    box.unchanged()


def test_an_ssh_failure_applies_nothing_and_names_no_secret(tmp_path: Path) -> None:
    box = Box(tmp_path)

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 255, "", f"Permission denied {TOKEN}\n")

    with pytest.raises(settings_apply.SpoolError) as caught:
        run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
    assert TOKEN not in str(caught.value)
    assert "exit 255" in str(caught.value)


FAKE_SERVICE = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["SERVICE_LOG"], "a") as out:
    out.write(json.dumps({{"argv": sys.argv, "env": dict(os.environ)}}) + "\\n")
"""


def _orch_yml(tmp_path: Path, spool: Path) -> Path:
    data = yaml.safe_load((ROOT / "orch.yml").read_text(encoding="utf-8"))
    data["dashboard"] = {"settings": {"spool": str(spool), "spool_owner": OWNER,
                                      "approver": "maxharris1"}}
    path = tmp_path / "orch.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_the_cli_applies_through_the_service_scripts_and_leaks_no_secret(
    tmp_path: Path, capsys
) -> None:
    box = Box(tmp_path)
    rid = box.request()
    box.deploy.mkdir()
    for name in ("poller-service.sh", "waiter-service.sh"):
        (box.deploy / name).write_text(FAKE_SERVICE, encoding="utf-8")
        (box.deploy / name).chmod(0o755)
    config = tmp_path / "config"
    config.mkdir()
    for flag in ("poller-autostart", "waiter-autostart-codex-bot"):
        (config / flag).touch()
    service_log = tmp_path / "services.jsonl"
    environ = {
        "HOME": str(tmp_path), "PATH": os.environ["PATH"], "SERVICE_LOG": str(service_log),
        "GH_TOKEN": TOKEN, "FACTORY_WEBHOOK_SECRET": WEBHOOK,
        "FACTORY_WEBHOOK_AUTH": WEBHOOK, "FACTORY_WEBHOOK_URL": "https://example.invalid/x",
    }

    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(_orch_yml(tmp_path, box.spool)),
         "--machines", str(box.base), "--deploy", str(box.deploy), "--config", str(config)],
        environ=environ, clock=lambda: NOW)

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"settings: {rid} pending box.slot_max 6 -> 4" in out.out
    calls = [json.loads(line) for line in service_log.read_text().splitlines()]
    assert [c["argv"][1:] for c in calls] == [["restart"], ["codex-bot", "restart"]]
    for call in calls:
        assert "FACTORY_WEBHOOK_AUTH" not in call["env"] and "FACTORY_WEBHOOK_URL" not in call["env"]
    (line,) = box.audit()
    assert line["restarted"] == ["poller", "waiter-codex-bot"]
    assert line["pending"] == ["waiter-claude-bot", "waiter-cursor-bot", "waiter-gemini-bot"]
    audit = (box.state / settings_apply.AUDIT_NAME).read_text()
    for text in (audit, out.out, out.err):
        assert TOKEN not in text and WEBHOOK not in text


def test_without_a_settings_block_the_cli_does_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    code = settings_apply.main(["apply", "--state", str(state), "--orch", str(ROOT / "orch.yml")],
                               environ={"HOME": str(tmp_path)})
    assert code == 0
    assert not (state / settings_apply.AUDIT_NAME).exists()


def test_orch_settings_is_an_orch_command(tmp_path: Path) -> None:
    result = subprocess.run([str(ROOT / "bin" / "orch"), "settings", "apply", "--state",
                             str(tmp_path / "state"), "--orch", str(ROOT / "orch.yml")],
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("block", "error"),
    [
        ({"spool": "relative/dir", "spool_owner": "dash", "approver": "maxharris1"},
         "dashboard.settings.spool must be an absolute path"),
        ({"spool": "/srv/spool", "spool_owner": "dash", "approver": "claude-bot"},
         "dashboard.settings.approver must be a person, not a bot login"),
        ({"spool": "/srv/spool", "spool_owner": "dash"}, "dashboard.settings.approver is required"),
        ({"spool": "/srv/spool", "spool_owner": "dash", "approver": "m", "extra": 1},
         "unknown field 'dashboard.settings.extra'"),
    ],
)
def test_check_config_validates_the_settings_block(block: dict, error: str) -> None:
    from lib.dashboard_config import parse_dashboard

    findings: list = []
    assert parse_dashboard({"settings": block}, findings) is None
    assert any(f.message.startswith(error) for f in findings), findings


def test_a_real_waiter_restart_leaves_a_running_job_alive(tmp_path: Path) -> None:
    from tests.test_waiter_service import _cleanup, _env, _make_home, _starts, _wait_for

    home = _make_home(tmp_path / "home")
    box = Box(tmp_path)
    applier = Applier(
        machines=box.base, state_dir=home / ".local/state/factory",
        deploy=ROOT / "deploy", approver="maxharris1", environ=_env(home),
        restart=("waiter:claude-bot",), pending=(), claims=holding({}),
        run=heal.run_service, clock=lambda: NOW,
    )
    job = None
    try:
        started = subprocess.run(["bash", str(ROOT / "deploy" / "waiter-service.sh"),
                                  "claude-bot", "start"], env=_env(home), text=True,
                                 capture_output=True, timeout=60, check=False)
        assert started.returncode == 0, started.stderr
        first = _wait_for(lambda: _starts(home))[0]
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                               start_new_session=True)
        box.request(field="drain", expect=False, value=True)

        (entry,) = run_pass(applier, LocalSpool(box.spool), OWNER)

        assert entry.result == "applied", entry
        assert entry.restarted == ("waiter-claude-bot",)
        second = _wait_for(lambda: len(_starts(home)) >= 2 and _starts(home)[1])
        assert second != first and not alive(first), "the waiter was restarted"
        time.sleep(0.3)
        assert job.poll() is None and alive(job.pid), "the running job survived the restart"
    finally:
        if job is not None:
            job.kill()
            job.wait()
        _cleanup(home)


def _request(field: str, expect: object, value: object) -> settings_apply.SettingsRequest:
    return settings_apply.SettingsRequest("race-request-abcdefghij", "maxharris1",
                                          "2026-11-17T10:00:00Z", "box", field, expect, value)


class Placed:
    def __init__(self, tmp_path: Path):
        self.machines = remote.machines_file(tmp_path, pc=False)
        config = remote.config_of(self.machines)
        self.queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
        self.pool = DevicePool(self.queue, config, machines_path=self.machines)
        self.job = remote.enqueue(self.queue, "claude", "race", timeout=5400)
        self.kills: list[int] = []
        self.dispatcher = Dispatcher(
            self.queue.path, self.queue, trusted_logins=TRUSTED_LOGINS,
            review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(),
            devices=DeviceMonitor(self.pool, config, remote.FakeTransport(),
                                  machines_path=self.machines,
                                  kill=lambda pid, sig: self.kills.append(sig)),
        )
        self.dispatcher.devices.reload()
        self.sleepers: list[subprocess.Popen] = []
        self.state = tmp_path / "settings-state"
        self.state.mkdir()

    def applier(self, claims, pending: tuple[str, ...] = ()) -> Applier:
        return Applier(self.machines, self.state, self.state / "deploy", "maxharris1", {},
                       ("poller",), pending, claims, run=lambda *_: 0)

    def claim(self):
        claimed = self.pool.claim("claude")
        if claimed is None:
            return None
        for _ in range(2):
            self.sleepers.append(subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"]))
        runner, worker = self.sleepers[-2:]
        self.pool.attach_runner(self.job, owner="claude", pid=runner.pid,
                                start=process_start(runner.pid), alive=pid_alive)
        self.pool.attach_worker(self.job, owner="claude", pid=worker.pid,
                                start=process_start(worker.pid))
        return claimed[1].device

    def state_and_events(self) -> tuple[str, list[str]]:
        return (remote.state(self.queue, self.job),
                [e for e, _ in remote.job_events(self.queue, self.job)])

    def stop(self) -> None:
        for proc in self.sleepers:
            proc.kill()
            proc.wait()


def test_a_claim_racing_a_disable_never_lands_on_the_disabled_device(tmp_path: Path) -> None:
    placed = Placed(tmp_path)
    landed: list[str | None] = []
    claim = threading.Thread(target=lambda: landed.append(placed.claim()))
    lock = settings_apply.claim_lock(placed.queue.path)

    @contextmanager
    def racing():
        with lock() as held:
            def held_then_claim(config):
                counts = held.running(config)
                claim.start()
                claim.join(timeout=0.5)
                return counts

            yield dataclasses.replace(held, running=held_then_claim)

    try:
        entry = placed.applier(racing).apply(_request("enabled", True, False))
        claim.join(timeout=30)
        placed.dispatcher.reconcile_jobs()

        assert entry.result == "applied", entry
        assert landed == [None], "the claim waited for the write and found box disabled"
        assert placed.state_and_events() == ("queued", []), "the job waits, never lost"
        assert placed.kills == [], "no worker was signalled"
    finally:
        placed.stop()


def test_a_claim_that_lands_first_makes_the_disable_refuse(tmp_path: Path) -> None:
    placed = Placed(tmp_path)
    try:
        assert placed.claim() == "box"

        entry = placed.applier(settings_apply.claim_lock(placed.queue.path)).apply(
            _request("enabled", True, False))
        placed.dispatcher.reconcile_jobs()

        assert (entry.result, entry.error) == (
            "refused", "box holds 1 running job(s); drain it first")
        assert placed.state_and_events()[0] == "running"
        assert "device-lost" not in placed.state_and_events()[1]
        assert placed.kills == []
        assert [proc.poll() for proc in placed.sleepers] == [None, None], "the job runs on"
    finally:
        placed.stop()


@pytest.mark.parametrize(("field", "expect", "value"),
                         [("drain", False, True), ("enabled", True, False)])
def test_a_waiter_left_pending_places_nothing_on_the_changed_device(
    tmp_path: Path, field: str, expect: object, value: object
) -> None:
    machines = remote.machines_file(tmp_path, pc=False)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    spawn = test_waiter.FakeSpawn()
    waiter = test_waiter.make_waiter(tmp_path, queue, queue.path, spawn, machines=machines)
    job = test_waiter.enqueue(queue, "after-change")
    (tmp_path / "settings-state").mkdir()
    applier = Applier(machines, tmp_path / "settings-state", tmp_path / "deploy", "maxharris1",
                      {}, ("poller",), ("waiter-claude-bot",),
                      settings_apply.claim_lock(queue.path), run=lambda *_: 0)

    entry = applier.apply(_request(field, expect, value))

    assert (entry.result, entry.pending) == ("pending", ("waiter-claude-bot",)), entry
    try:
        waiter.step()
        assert test_waiter.state(queue.path, job) == "queued", "the unrestarted waiter claims nothing"
        assert spawn.calls == [], "no run started"
    finally:
        spawn.end_runners()


ENABLE_PC = """\
orch_host: box
devices:
  - name: box
    local: true
    slot_max: 1
    harnesses: {codex: codex-bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    enabled: false
    slot_max: 3
    harnesses: {claude: claude-bot}
    workdir_root: /srv/work/{bot}
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
"""


class SignalTransport:
    def __init__(self):
        self.signals: list[str] = []

    def run(self, argv, *, timeout):
        script = argv[-1]
        if "kill -TERM" in script or "kill -KILL" in script:
            self.signals.append("KILL" if "kill -KILL" in script else "TERM")
            return 0
        return 1


def loaded(machines: Path):
    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    return config


def applied(queue: SQLiteJobQueue, version: int | None) -> bool:
    assert version is not None, "the applier records the row's version"
    with queue.connect() as connection:
        live = live_settings.peek(connection)
    assert live is not None
    return live.is_applied(version)


def test_an_enable_reaches_a_waiter_only_after_the_poller_adopts_it(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(ENABLE_PC, encoding="utf-8")
    config = loaded(machines)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    waiter_pool = DevicePool(queue, config, machines_path=machines)
    transport = SignalTransport()
    monitor = DeviceMonitor(DevicePool(queue, config, machines_path=machines), config,
                            transport, machines_path=machines,
                            alive=lambda pid, start: pid is not None)
    dispatcher = Dispatcher(queue.path, queue, trusted_logins=TRUSTED_LOGINS,
                            devices=monitor, review_actions=FakeReviewActions(),
                            grok_delivery=FakeGrokDelivery())
    job = remote.enqueue(queue, "claude", "1", timeout=5400)
    monitor.reload()
    claims = []

    def poller_still_finishing_its_cycle(argv, environ, log):
        if Path(argv[0]).name == "poller-service.sh":
            claims.append(waiter_pool.claim("claude"))
            monitor.reconcile(100.0, 900.0, dispatcher._device_lost)
        return 0

    (tmp_path / "state").mkdir()
    applier = Applier(machines, tmp_path / "state", tmp_path / "deploy", "maxharris1", {},
                      ("poller", "waiter:claude-bot"), (),
                      settings_apply.claim_lock(queue.path), run=poller_still_finishing_its_cycle)
    entry = applier.apply(settings_apply.SettingsRequest(
        "race-request-abcdefghij", "maxharris1", "2026-11-17T10:00:00Z",
        "pc", "enabled", False, True))

    assert entry.result == "applied", entry
    assert claims == [None], "a waiter places nothing on pc while the old poller cycle runs"
    assert remote.state(queue, job) == "queued"
    assert "device-lost" not in [e for e, _ in remote.job_events(queue, job)]
    assert transport.signals == [], "no worker was signalled"
    assert not applied(queue, entry.version), "the enable shows pending until the poller adopts it"
    monitor.reload()
    assert applied(queue, entry.version), "the poller's next cycle adopted the enable"
    claimed = waiter_pool.claim("claude")
    assert claimed is not None and claimed[1].device == "pc", (
        "the same unrestarted waiter places on pc after the adopt"
    )


def test_an_unrestarted_waiter_places_up_to_a_lowered_slot_max_once_the_poller_adopts_an_enable(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text("""\
devices:
  - name: box
    local: true
    enabled: false
    slot_max: 6
    harnesses: {claude: claude-bot}
""", encoding="utf-8")
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    stale = DevicePool(queue, loaded(machines), machines_path=machines)
    for n in range(7):
        remote.enqueue(queue, "claude", str(n), timeout=5400)
    applier = Applier(machines, tmp_path, tmp_path / "deploy", "maxharris1", {}, (),
                      ("waiter-claude-bot",), settings_apply.claim_lock(queue.path))

    for field, expect, value in [("slot_max", 6, 1), ("enabled", False, True)]:
        entry = applier.apply(settings_apply.SettingsRequest(
            f"request-{field}-123456", "maxharris1", "2026-11-17T10:00:00Z",
            "box", field, expect, value))
        assert (entry.result, entry.pending) == ("pending", ("waiter-claude-bot",)), entry

    assert sum(stale.claim("claude") is not None for _ in range(7)) == 0, "before the adopt"
    poller_adopts(queue, machines)
    assert sum(stale.claim("claude") is not None for _ in range(7)) == 1, "after the adopt"
    assert stale.used() == {"box": loaded(machines).device("box").slot_max}


def test_an_enable_after_a_disable_reaches_an_unrestarted_waiter_only_through_the_poller(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(ENABLE_PC.replace("enabled: false", "enabled: true"), encoding="utf-8")
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    waiter = DevicePool(queue, loaded(machines), machines_path=machines)
    transport = SignalTransport()
    monitor = DeviceMonitor(DevicePool(queue, loaded(machines), machines_path=machines),
                            loaded(machines), transport, machines_path=machines,
                            alive=lambda pid, start: pid is not None)
    dispatcher = Dispatcher(queue.path, queue, trusted_logins=TRUSTED_LOGINS,
                            devices=monitor, review_actions=FakeReviewActions(),
                            grok_delivery=FakeGrokDelivery())
    (tmp_path / "state").mkdir()

    def applier(run):
        return Applier(machines, tmp_path / "state", tmp_path / "deploy", "maxharris1", {},
                       ("poller",), ("waiter-claude-bot",),
                       settings_apply.claim_lock(queue.path), run=run)

    def poller_restarted(argv, environ, log):
        monitor.reload()
        return 0

    disable = applier(poller_restarted).apply(settings_apply.SettingsRequest(
        "disable-request-123456", "maxharris1", "2026-11-17T10:00:00Z",
        "pc", "enabled", True, False))
    assert (disable.result, disable.pending) == ("pending", ("waiter-claude-bot",)), disable
    job = remote.enqueue(queue, "claude", "1", timeout=5400)
    assert waiter.claim("claude") is None, "the waiter saw pc disabled"
    claims = []

    def attach() -> None:
        waiter.attach_runner(job, owner="claude", pid=os.getpid(), start=None,
                             alive=lambda pid, start: pid is not None)
        waiter.attach_worker(job, owner="claude", remote=True,
                             tag="0123456789abcdef0123456789abcdef")
        monitor.reconcile(100.0, 900.0, dispatcher._device_lost)

    def poller_still_finishing_its_disabled_cycle(argv, environ, log):
        claimed = waiter.claim("claude")
        claims.append(None if claimed is None else claimed[1].device)
        if claimed is not None:
            attach()
        return 0

    enable = applier(poller_still_finishing_its_disabled_cycle).apply(
        settings_apply.SettingsRequest("enable-request-123456", "maxharris1",
                                       "2026-11-17T10:00:00Z", "pc", "enabled", False, True))

    assert (enable.result, enable.pending) == ("pending", ("waiter-claude-bot",)), enable
    assert claims == [None], "pc stays disabled while the old poller cycle runs"
    assert remote.state(queue, job) == "queued"
    assert remote.job_events(queue, job) == [], "never lost"
    assert transport.signals == [], "no worker was signalled"
    monitor.reload()
    claimed = waiter.claim("claude")
    assert claimed is not None and claimed[1].device == "pc", (
        "the same unrestarted waiter places on pc once the poller adopts the enable"
    )
    attach()
    assert remote.state(queue, job) == "running", "the poller holds pc enabled too"
    assert "device-lost" not in [e for e, _ in remote.job_events(queue, job)]
    assert transport.signals == [], "no worker was signalled"


def test_an_unrestarted_waiter_places_up_to_the_slot_max_on_disk_only_after_each_adopt(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text("""\
devices:
  - name: box
    local: true
    enabled: true
    slot_max: 6
    harnesses: {claude: claude-bot}
""", encoding="utf-8")
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    stale = DevicePool(queue, loaded(machines), machines_path=machines)
    applier = Applier(machines, tmp_path, tmp_path / "deploy", "maxharris1", {}, (),
                      ("poller", "waiter-claude-bot"), settings_apply.claim_lock(queue.path))

    def apply(field, expect, value):
        entry = applier.apply(settings_apply.SettingsRequest(
            f"request-{field}-{value}-123456", "maxharris1", "2026-11-17T10:00:00Z",
            "box", field, expect, value))
        assert (entry.result, entry.pending) == ("pending", ("poller", "waiter-claude-bot"))

    def placed() -> int:
        return sum(stale.claim("claude") is not None for _ in range(7))

    apply("slot_max", 6, 1)
    apply("enabled", True, False)
    poller_adopts(queue, machines)
    for n in range(7):
        remote.enqueue(queue, "claude", str(n), timeout=5400)
    assert stale.claim("claude") is None, "box is disabled"
    apply("enabled", False, True)
    assert placed() == 0, "the enable waits for the poller's adopt"
    poller_adopts(queue, machines)
    assert placed() == 1, "slot_max 1 on disk caps the enabled box"
    apply("slot_max", 1, 6)
    assert placed() == 0, "the higher slot_max waits for the poller's adopt"
    poller_adopts(queue, machines)
    assert placed() == 5
    assert stale.used() == {"box": 6} == {"box": loaded(machines).device("box").slot_max}


def test_an_invalid_machines_yml_widens_nothing_until_the_poller_adopts_a_valid_one(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(ENABLE_PC.replace("enabled: false", "enabled: true"), encoding="utf-8")
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    waiter = DevicePool(queue, loaded(machines), machines_path=machines)
    monitor = DeviceMonitor(DevicePool(queue, loaded(machines), machines_path=machines),
                            loaded(machines), SignalTransport(), machines_path=machines,
                            alive=lambda pid, start: pid is not None)
    remote.enqueue(queue, "claude", "1", timeout=5400)
    machines.write_text(ENABLE_PC, encoding="utf-8")
    assert waiter.claim("claude") is None, "the waiter saw pc disabled"

    invalid = ENABLE_PC.replace("enabled: false", "enabled: true").replace(
        "slot_max: 3", "slot_max: 0")
    machines.write_text(invalid, encoding="utf-8")
    os.utime(machines, ns=(10**18, 10**18))

    assert waiter.claim("claude") is None, "an invalid file keeps pc disabled"
    with pytest.raises(ValueError):
        monitor.reload()
    assert waiter.claim("claude") is None, "the poller cannot adopt an invalid file"
    machines.write_text(ENABLE_PC.replace("enabled: false", "enabled: true"), encoding="utf-8")
    assert waiter.claim("claude") is None, "a valid enable still waits for the poller"
    monitor.reload()
    claimed = waiter.claim("claude")
    assert claimed is not None and claimed[1].device == "pc"


ROUTING_SPLIT = {
    "claude": {"difficulty": "hard", "build": 50, "review": 50},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "gemini": {"difficulty": "easy", "build": 25, "review": 0},
}
CANONICAL_ROUTING_SPLIT = (
    '{"claude":{"build":50,"difficulty":"hard","review":50},'
    '"codex":{"build":25,"difficulty":"any","review":50},'
    '"gemini":{"build":25,"difficulty":"easy","review":0}}'
)
OTHER_ROUTING = {
    "claude": {"difficulty": "any", "build": 100, "review": 0},
    "codex": {"difficulty": "any", "build": 0, "review": 100},
}


def _orch_db(tmp_path: Path) -> Path:
    db = tmp_path / "orch.db"
    sqlite3.connect(db).close()
    return db


def _routing_audit(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'routing_audit'"
        ).fetchone()
        if not exists:
            return []
        return connection.execute("SELECT * FROM routing_audit ORDER BY id").fetchall()


def _routing_models(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'routing_models'"
        ).fetchone()
        return connection.execute("SELECT harness, model FROM routing_models").fetchall() if exists else []


def _mix(db: Path) -> dict:
    with closing(sqlite3.connect(db)) as connection:
        return routing_settings.mix(connection)


def _routing_live(db: Path) -> role_router.ShareTable:
    config = role_router.central_routing()
    assert config is not None
    with closing(sqlite3.connect(db)) as connection:
        return routing_settings.live_table(connection, config)


def _routing_box_v1(tmp_path: Path) -> tuple[Box, Path]:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry,) = box.run()
    assert entry.result == "applied", entry
    return box, db


def test_add_model_round_trip_through_cli(
    tmp_path: Path, settings_client: Client, spool: Path, actions_site: Path, capsys,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    db = Db(state / "orch.db").path
    orch = _orch_yml(tmp_path, spool)
    config = role_router.central_routing()
    assert config is not None
    routing_settings.change(db, config, request_id="seed", actor="maxharris1",
                            approver="maxharris1", action="save", expect=None, value=ROUTING_SPLIT, now=NOW)
    before_mix, before_rows = _mix(db), _routing_audit(db)
    assert before_mix["version"] == 1
    snapshot = {**SNAPSHOT, "routing_editor": {"version": 1}}
    (actions_site / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")

    body = {"target": "routing", "op": "add-model", "harness": "codex", "model": "gpt-custom"}
    status, answer = settings_client.post("/api/settings", body)
    assert status == 202 and set(answer) == {"id"}
    rid = answer["id"]
    (spooled,) = spool.iterdir()
    assert spooled.name == f"{rid}.json"
    assert spooled.stat().st_mode & 0o777 == 0o640
    queued = json.loads(spooled.read_bytes())
    assert set(queued) == set(body) | {"id", "actor", "requested_at"}
    assert queued == {**body, "id": rid, "actor": "maxharris1", "requested_at": queued["requested_at"]}
    assert settings_apply.REQUESTED_AT.fullmatch(queued["requested_at"])

    code = settings_apply.main(
        ["apply", "--state", str(state), "--orch", str(orch)],
        environ={"HOME": str(tmp_path)}, clock=lambda: NOW,
    )
    assert code == 0, capsys.readouterr().err
    assert _routing_models(db) == [("codex", "gpt-custom")]
    assert _mix(db) == before_mix
    assert _routing_audit(db) == before_rows
    (line,) = (state / settings_apply.AUDIT_NAME).read_text().splitlines()
    audit = json.loads(line)
    assert tuple(audit[key] for key in ("id", "target", "field", "previous", "new", "result", "error")) == (
        rid, "routing", "add-model", "v1", "v1", "applied", None)


@pytest.mark.parametrize("missing", [False, True])
def test_add_model_applies(tmp_path: Path, monkeypatch, missing: bool) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db, routing=tmp_path / "config/routing.yml" if missing else None)

    @contextmanager
    def forbid_claims():
        raise AssertionError("add-model must not take the claim lock")
        yield

    calls = []
    add_model = routing_settings.add_model

    def record(db, harness, model):
        calls.append((db, harness, model))
        add_model(db, harness, model)

    box.applier = dataclasses.replace(box.applier, claims=forbid_claims)
    monkeypatch.setattr(routing_settings, "add_model", record)
    before = _mix(db)
    rid = box.add_model()
    (entry,) = box.run()

    assert calls == [(db, "codex", "gpt-custom")]
    assert _routing_models(db) == [("codex", "gpt-custom")]
    assert _routing_audit(db) == []
    assert _mix(db) == before
    assert (entry.id, entry.actor, entry.target, entry.field, entry.result, entry.previous, entry.new, entry.error) == (
        rid, "maxharris1", "routing", "add-model", "applied", "defaults", "defaults", None)
    assert box.audit() == [json.loads(entry.line())]
    box.unchanged()


@pytest.mark.parametrize("actor", ["someone-else", "claude-bot"])
def test_add_model_refuses_non_approver(tmp_path: Path, actor: str) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    if actor == "claude-bot":
        box.applier = dataclasses.replace(box.applier, approver=actor)
    box.add_model(actor=actor)
    (entry,) = box.run()
    assert (entry.result, entry.error, entry.actor) == ("refused", "not-approver", "(other)")
    assert _routing_models(db) == _routing_audit(db) == []
    assert box.audit()[0]["actor"] == "(other)"


@pytest.mark.parametrize(("harness", "model", "reason"), [
    ("codex", "bad/MARKER-7f3a", "bad-model"),
    ("unknown-harness", "gpt-MARKER-7f3a", "unknown-harness"),
    ("gemini", "gpt-MARKER-7f3a", "model-family-mismatch"),
    ("cursor", "opaque-MARKER-7f3a", "model-family-mismatch"),
    ("codex", ["gpt-MARKER-7f3a"], "bad-model"),
    (["codex"], "gpt-MARKER-7f3a", "unknown-harness"),
])
def test_add_model_refusals(tmp_path: Path, harness: object, model: object, reason: str) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.add_model(harness=harness, model=model)
    (entry,) = box.run()
    assert (entry.result, entry.error, entry.actor, entry.field, entry.target) == (
        "refused", reason, "maxharris1", "add-model", "routing")
    assert _routing_models(db) == _routing_audit(db) == []
    assert box.audit()[0]["error"] == reason
    assert "MARKER-7f3a" not in box.applier.audit_path.read_text()


@pytest.mark.parametrize(("broken", "result", "reason"), [
    (False, "refused", "no-orch-db"), (True, "failed", "routing-db"),
])
def test_add_model_db_errors(tmp_path: Path, broken: bool, result: str, reason: str) -> None:
    db = tmp_path / "orch.db"
    if broken:
        db.write_text("not SQLite")
    box = Box(tmp_path, db=db)
    box.add_model()
    (entry,) = box.run()
    assert (entry.result, entry.error, entry.actor) == (result, reason, "maxharris1")
    assert db.is_file() == broken
    assert "gpt-custom" not in box.applier.audit_path.read_text()


def test_add_model_second_pass_is_a_no_op(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.add_model()
    (entry,) = box.run()
    assert entry.result == "applied"
    assert _routing_models(db) == [("codex", "gpt-custom")]
    audit = box.applier.audit_path.read_bytes()
    assert box.run() == []
    assert box.applier.audit_path.read_bytes() == audit
    assert _routing_models(db) == [("codex", "gpt-custom")]


def test_add_model_replay_after_crash_writes_one_audit_line(tmp_path: Path, monkeypatch) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    before = _mix(db)
    rid = box.add_model()

    def fail_once(path, entry):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(settings_apply, "append_audit", fail_once)
        with pytest.raises(OSError, match="disk full"):
            box.run()

    assert _routing_models(db) == [("codex", "gpt-custom")]
    assert not box.applier.audit_path.exists()
    assert _routing_audit(db) == []
    assert _mix(db) == before
    (entry,) = box.run()
    assert (entry.id, entry.result, entry.previous, entry.new) == (rid, "applied", "defaults", "defaults")
    assert _routing_models(db) == [("codex", "gpt-custom")]
    assert _routing_audit(db) == []
    assert _mix(db) == before
    assert [line["id"] for line in box.audit()] == [rid]
    audit = box.applier.audit_path.read_bytes()
    assert box.run() == []
    assert box.applier.audit_path.read_bytes() == audit


def test_reset_after_add_model_keeps_the_row(tmp_path: Path) -> None:
    box, db = _routing_box_v1(tmp_path)
    before = _routing_audit(db)
    box.add_model()
    (entry,) = box.run()
    assert (entry.result, entry.previous, entry.new) == ("applied", "v1", "v1")
    assert _routing_audit(db) == before
    assert _mix(db)["version"] == 1
    box.routing("reset", expect=1)
    (reset,) = box.run()
    assert reset.result == "applied"
    assert _mix(db)["version"] is None
    assert _routing_audit(db)[:-1] == before
    assert _routing_audit(db)[-1][3] == "reset"
    assert _routing_models(db) == [("codex", "gpt-custom")]


def test_remove_model_applies_and_refuses_in_use_or_non_approver(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.add_model("codex", "gpt-custom")
    (added,) = box.run()
    assert added.result == "applied"

    rid = box.remove_model("codex", "gpt-custom")
    (removed,) = box.run()
    assert (removed.id, removed.result, removed.error) == (rid, "applied", None)
    assert _routing_models(db) == []

    rid_in_use = box.remove_model("codex", "gpt-6.2-sol")
    (in_use,) = box.run()
    assert (in_use.id, in_use.result, in_use.error) == (rid_in_use, "refused", "model-in-use")

    rid_other = box.remove_model("codex", "gpt-6-luna", actor="someoneelse")
    (other,) = box.run()
    assert (other.id, other.result, other.error, other.actor) == (rid_other, "refused", "not-approver", "(other)")


def test_routing_save_and_reset_apply_without_machines_lock_or_restart(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.machines.unlink()

    @contextmanager
    def forbid_claims():
        raise AssertionError("routing requests must not take the claim lock")
        yield

    box.applier = dataclasses.replace(box.applier, claims=forbid_claims)
    config = role_router.central_routing()
    assert config is not None

    save_id = box.routing("save", expect=None, value=ROUTING_SPLIT)
    (save_entry,) = box.run()
    assert _routing_live(db) == routing_settings.parse_override(ROUTING_SPLIT, config).table(version=1)
    assert settings_apply.describe(save_entry) == f'settings: {save_id} applied routing.save "defaults" -> "v1"'

    reset_id = box.routing("reset", expect=1)
    (reset_entry,) = box.run()
    assert _routing_live(db) == role_router.defaults_table(config)
    assert settings_apply.describe(reset_entry) == f'settings: {reset_id} applied routing.reset "v1" -> "defaults"'

    assert box.audit() == [
        {
            "id": save_id, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
            "applied_at": heal.stamp(NOW), "device": None, "field": "save",
            "previous": "defaults", "new": "v1", "result": "applied", "error": None,
            "backup": None, "restarted": [], "pending": [], "version": None,
            "target": "routing", "account": None,
        },
        {
            "id": reset_id, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
            "applied_at": heal.stamp(NOW), "device": None, "field": "reset",
            "previous": "v1", "new": "defaults", "result": "applied", "error": None,
            "backup": None, "restarted": [], "pending": [], "version": None,
            "target": "routing", "account": None,
        },
    ]
    assert _routing_audit(db) == [
        (1, NOW, "maxharris1", "save", save_id, "applied", None, "defaults", CANONICAL_ROUTING_SPLIT),
        (2, NOW, "maxharris1", "reset", reset_id, "applied", None, CANONICAL_ROUTING_SPLIT, "defaults"),
    ]
    assert box.runner.calls == []
    assert box.backups() == []


def test_routing_refuses_missing_and_invalid_config_without_writing_db(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    missing = tmp_path / "missing-routing.yml"
    box = Box(tmp_path / "missing", db=db, routing=missing)
    rid_missing = box.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry_missing,) = box.run()
    assert (entry_missing.result, entry_missing.error, entry_missing.actor,
            entry_missing.previous, entry_missing.new, entry_missing.target) == (
        "refused", "no-routing-config", None, None, None, "routing"
    )
    assert not missing.exists()
    assert _routing_audit(db) == []
    assert box.audit()[0]["id"] == rid_missing

    invalid = tmp_path / "invalid-routing.yml"
    invalid.write_text("budget: bogus\n", encoding="utf-8")
    box_invalid = Box(tmp_path / "invalid", db=db, routing=invalid)
    rid_invalid = box_invalid.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry_invalid,) = box_invalid.run()
    assert (entry_invalid.result, entry_invalid.error, entry_invalid.actor,
            entry_invalid.previous, entry_invalid.new, entry_invalid.target) == (
        "refused", "no-routing-config", None, None, None, "routing"
    )
    assert _routing_audit(db) == []
    assert box_invalid.audit()[0]["id"] == rid_invalid


def test_routing_refuses_missing_db_without_creating_it_and_fails_on_corrupt_db(tmp_path: Path) -> None:
    missing_db = tmp_path / "missing.db"
    box_missing = Box(tmp_path / "missing", db=missing_db)
    box_missing.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry_missing,) = box_missing.run()
    assert (entry_missing.result, entry_missing.error, entry_missing.actor,
            entry_missing.previous, entry_missing.new, entry_missing.target) == (
        "refused", "no-orch-db", None, None, None, "routing"
    )
    assert not missing_db.exists()

    box_none = Box(tmp_path / "none")
    box_none.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry_none,) = box_none.run()
    assert (entry_none.result, entry_none.error, entry_none.actor, entry_none.target) == (
        "refused", "no-orch-db", None, "routing"
    )

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite database\x00\xff")
    box_corrupt = Box(tmp_path / "corrupt", db=corrupt_db)
    box_corrupt.routing("save", expect=None, value=ROUTING_SPLIT)
    (entry_corrupt,) = box_corrupt.run()
    assert (entry_corrupt.result, entry_corrupt.error, entry_corrupt.actor,
            entry_corrupt.previous, entry_corrupt.new, entry_corrupt.target) == (
        "failed", "routing-db", None, None, None, "routing"
    )


@pytest.mark.parametrize("op", ["save", "reset"])
@pytest.mark.parametrize("actor", ["someone-else", "claude-bot", "maxharris1[bot]"])
def test_routing_refuses_non_approver_and_bot_logins(tmp_path: Path, op: str, actor: str) -> None:
    box, db = _routing_box_v1(tmp_path)
    config = role_router.central_routing()
    assert config is not None
    expected_live = routing_settings.parse_override(ROUTING_SPLIT, config).table(version=1)

    if op == "save":
        rid = box.routing("save", expect=1, value=OTHER_ROUTING, actor=actor)
    else:
        rid = box.routing("reset", expect=1, actor=actor)
    (entry,) = box.run()

    assert _routing_live(db) == expected_live
    assert _routing_audit(db)[1] == (
        2, NOW, "(other)", op, rid, "refused", "not-approver", CANONICAL_ROUTING_SPLIT, "refused"
    )
    assert box.audit()[1] == {
        "id": rid, "actor": "(other)", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": op,
        "previous": "v1", "new": "v1", "result": "refused", "error": "not-approver",
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "routing", "account": None,
    }
    assert entry.result == "refused" and entry.error == "not-approver"


@pytest.mark.parametrize(
    ("bad_value", "reason"),
    [
        ({**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}}, "build-total"),
        ({**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 60, "review": 50}}, "build-total"),
        ({**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 50, "review": 50, "helper": 10}}, "unknown-role"),
        ({**ROUTING_SPLIT, "grok": {"difficulty": "any", "build": 0}}, "unknown-harness"),
        ({**ROUTING_SPLIT, "unknown-harness": {"difficulty": "any"}}, "unknown-harness"),
    ],
    ids=["90-split", "110-split", "unknown-role", "unknown-harness", "unknown-harness-no-role"],
)
def test_routing_refuses_invalid_override_and_keeps_live_table(
    tmp_path: Path, bad_value: dict, reason: str
) -> None:
    box, db = _routing_box_v1(tmp_path)
    config = role_router.central_routing()
    assert config is not None
    expected_live = routing_settings.parse_override(ROUTING_SPLIT, config).table(version=1)

    rid = box.routing("save", expect=1, value=bad_value)
    (entry,) = box.run()

    assert _routing_live(db) == expected_live
    assert _routing_audit(db)[1] == (
        2, NOW, "maxharris1", "save", rid, "refused", reason, CANONICAL_ROUTING_SPLIT, "refused"
    )
    assert box.audit()[1] == {
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": "save",
        "previous": "v1", "new": "v1", "result": "refused", "error": reason,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "routing", "account": None,
    }
    assert entry.result == "refused" and entry.error == reason


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"op": "save", "expect": None, "value": ROUTING_SPLIT, "extra": 1}, "bad-keys"),
        ({"op": "reset", "expect": None, "value": ROUTING_SPLIT}, "bad-keys"),
        ({"op": "reset", "expect": None, "pools": {}}, "bad-keys"),
        ({"op": "reset", "expect": None, "name": "Night shift"}, "bad-keys"),
        ({"op": "save", "value": ROUTING_SPLIT, "omit": ("expect",)}, "bad-keys"),
        ({"op": "save", "expect": None}, "bad-keys"),
        ({"op": "delete", "expect": None}, "bad-op"),
        ({"op": "delete", "expect": None, "value": ROUTING_SPLIT}, "bad-op"),
    ],
    ids=[
        "extra-key", "reset-with-value", "reset-with-pools", "reset-with-name",
        "save-without-expect", "save-without-value", "bad-op-6", "bad-op-7",
    ],
)
def test_routing_refuses_wrong_key_sets_and_unknown_ops(
    tmp_path: Path, kwargs: dict, error: str
) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    rid = box.routing(**kwargs)

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error) == (rid, "refused", error)
    assert box.audit() == [
        {
            "id": rid, "actor": None, "requested_at": None, "applied_at": heal.stamp(NOW),
            "device": None, "field": None, "previous": None, "new": None,
            "result": "refused", "error": error, "backup": None,
            "restarted": [], "pending": [], "version": None,
            "target": None, "account": None,
        }
    ]
    assert _routing_audit(db) == []


@pytest.mark.parametrize(("omit", "extra"), [
    ((), {"expect": None}), ((), {"expect": 1}),
    (("expect", "model"), {}), (("expect", "harness"), {}),
    (("expect",), {"extra": True}),
])
def test_add_model_refuses_wrong_key_sets(tmp_path: Path, omit: tuple, extra: dict) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("add-model", harness="codex", model="gpt-custom", omit=omit, **extra)
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "bad-keys")
    assert _routing_models(db) == _routing_audit(db) == []


def _pool_candidate(harness: str, model: str, effort: str = "high") -> dict[str, str]:
    return {"harness": harness, "model": model, "effort": effort}


_POOL_MARK = "MARKER-7f3a"
_NIGHT_POOL = {"plan": [_pool_candidate("codex", "gpt-custom")]}
_DAY_POOL = {"qa": [_pool_candidate("claude", "claude-custom", "low")]}
_ROUTING_SHARES = json.loads(CANONICAL_ROUTING_SPLIT)
_OTHER_SHARES = {
    "claude": {"build": 100, "difficulty": "any", "review": 0},
    "codex": {"build": 0, "difficulty": "any", "review": 100},
}


def test_a_pools_save_stores_only_the_keys_that_were_sent(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT, pools=_NIGHT_POOL, name="Night shift")
    box.routing("save", expect=1, value=ROUTING_SPLIT, pools=_DAY_POOL)
    box.routing("save", expect=2, value=ROUTING_SPLIT, name="Day shift")

    entries = box.run()

    assert [entry.result for entry in entries] == ["applied", "applied", "applied"]
    stored = [json.loads(row[8]) for row in _routing_audit(db)]
    assert stored == [
        {"name": "Night shift", "pools": _NIGHT_POOL, "shares": _ROUTING_SHARES},
        {"pools": _DAY_POOL, "shares": _ROUTING_SHARES},
        {"name": "Day shift", "pools": {}, "shares": _ROUTING_SHARES},
    ]
    assert [(line["previous"], line["new"], line["error"]) for line in box.audit()] == [
        ("defaults", "v1", None),
        ("v1", "v2", None),
        ("v2", "v3", None),
    ]


def test_a_later_share_only_save_keeps_stored_pools_and_name(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT, pools=_NIGHT_POOL, name="Night shift")
    rid = box.routing("save", expect=1, value=OTHER_ROUTING)
    body = json.loads((box.spool / f"{rid}.json").read_text(encoding="utf-8"))
    assert set(body) == {"id", "actor", "requested_at", "target", "op", "expect", "value"}

    entries = box.run()

    assert [entry.result for entry in entries] == ["applied", "applied"]
    assert json.loads(_routing_audit(db)[1][8]) == {
        "name": "Night shift",
        "pools": _NIGHT_POOL,
        "shares": _OTHER_SHARES,
    }
    assert [(line["previous"], line["new"]) for line in box.audit()] == [
        ("defaults", "v1"),
        ("v1", "v2"),
    ]


@pytest.mark.parametrize(
    ("reason", "kwargs"),
    [
        ("bad-shape", {"value": ROUTING_SPLIT, "pools": "not-a-map", "name": _POOL_MARK}),
        ("unknown-role", {
            "value": ROUTING_SPLIT,
            "pools": {_POOL_MARK: [_pool_candidate("codex", "gpt-custom")]},
            "name": _POOL_MARK,
        }),
        ("empty-pool", {"value": ROUTING_SPLIT, "pools": {"plan": []}, "name": _POOL_MARK}),
        ("duplicate-harness", {
            "value": ROUTING_SPLIT,
            "pools": {"plan": [
                _pool_candidate("codex", "gpt-custom"),
                _pool_candidate("codex", f"gpt-{_POOL_MARK}"),
            ]},
            "name": _POOL_MARK,
        }),
        ("bad-effort", {
            "value": ROUTING_SPLIT,
            "pools": {"plan": [_pool_candidate("codex", "gpt-custom", _POOL_MARK)]},
            "name": _POOL_MARK,
        }),
        ("bad-model", {
            "value": ROUTING_SPLIT,
            "pools": {"plan": [_pool_candidate("codex", f"bad/{_POOL_MARK}")]},
            "name": _POOL_MARK,
        }),
        ("bad-name", {
            "value": ROUTING_SPLIT,
            "pools": {"plan": [_pool_candidate("codex", f"gpt-{_POOL_MARK}")]},
            "name": None,
        }),
        ("model-family-mismatch", {
            "value": ROUTING_SPLIT,
            "pools": {"plan": [_pool_candidate("codex", f"claude-{_POOL_MARK}")]},
            "name": _POOL_MARK,
        }),
        ("unknown-harness", {
            "value": {**ROUTING_SPLIT, "grok": {"difficulty": "any", "build": 0}},
            "name": _POOL_MARK,
        }),
        ("build-total", {
            "value": {**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}},
            "name": _POOL_MARK,
        }),
        ("review-total", {
            "value": {**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 50, "review": 40}},
            "name": _POOL_MARK,
        }),
        ("no-cross-family-reviewer", {
            "value": {
                "claude": {"difficulty": "any", "build": 100},
                "cursor": {"difficulty": "any", "review": 100},
            },
            "pools": {"review": [_pool_candidate("cursor", f"claude-{_POOL_MARK}")]},
        }),
    ],
    ids=[
        "bad-shape", "unknown-role", "empty-pool", "duplicate-harness", "bad-effort",
        "bad-model", "bad-name", "model-family-mismatch", "unknown-harness",
        "build-total", "review-total", "no-cross-family-reviewer",
    ],
)
def test_apply_refuses_pool_and_catalog_faults_without_copying_request_text(
    tmp_path: Path, reason: str, kwargs: dict
) -> None:
    box, db = _routing_box_v1(tmp_path)
    config = role_router.central_routing()
    assert config is not None
    expected_live = routing_settings.parse_override(ROUTING_SPLIT, config).table(version=1)
    rid = box.routing("save", expect=1, **kwargs)

    (entry,) = box.run()

    assert _routing_live(db) == expected_live
    assert _routing_audit(db)[1] == (
        2, NOW, "maxharris1", "save", rid, "refused", reason, CANONICAL_ROUTING_SPLIT, "refused"
    )
    assert box.audit()[1] == {
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": "save",
        "previous": "v1", "new": "v1", "result": "refused", "error": reason,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "routing", "account": None,
    }
    assert entry.result == "refused" and entry.error == reason
    assert _POOL_MARK not in (box.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8")
    assert _POOL_MARK not in repr(_routing_audit(db)[1])


def test_routing_never_leaks_a_token_into_either_audit_log(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT, actor=TOKEN)
    box.routing("save", expect=None, value={**ROUTING_SPLIT, "claude": {**ROUTING_SPLIT["claude"], TOKEN: 1}})
    box.routing("save", expect=None, value={**ROUTING_SPLIT, TOKEN: {"difficulty": "any", "build": 0}})
    box.routing("save", expect=None, value={**ROUTING_SPLIT, TOKEN: {"difficulty": "any"}})
    box.routing("save", expect=None, value=TOKEN)
    box.routing("save", expect=None, value=ROUTING_SPLIT, extra=TOKEN)
    box.routing("save", expect=None, value=ROUTING_SPLIT, **{TOKEN: 1})
    entries = box.run()
    assert [(e.result, e.error) for e in entries] == [
        ("refused", "not-approver"),
        ("refused", "unknown-role"),
        ("refused", "unknown-harness"),
        ("refused", "unknown-harness"),
        ("refused", "bad-shape"),
        ("refused", "bad-keys"),
        ("refused", "bad-keys"),
    ]

    missing_cfg = Box(tmp_path / "no-cfg", db=db, routing=tmp_path / "absent.yml")
    missing_cfg.routing("save", expect=None, value=ROUTING_SPLIT, actor=TOKEN)
    missing_cfg.run()

    missing_db = Box(tmp_path / "no-db", db=tmp_path / "absent.db")
    missing_db.routing("save", expect=None, value=ROUTING_SPLIT, actor=TOKEN)
    missing_db.run()

    for current in (box, missing_cfg, missing_db):
        raw = (current.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8")
        assert TOKEN not in raw
    rows = _routing_audit(db)
    assert len(rows) == 5
    for row in rows:
        for cell in row:
            assert TOKEN not in str(cell)


def test_routing_second_pass_is_a_no_op(tmp_path: Path) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT)
    box.routing("save", expect=1, value=OTHER_ROUTING, actor="someone-else")
    assert [e.result for e in box.run()] == ["applied", "refused"]

    audit_text = (box.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8")
    db_rows = _routing_audit(db)

    assert box.run() == []
    assert (box.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8") == audit_text
    assert _routing_audit(db) == db_rows


@pytest.mark.parametrize(
    ("actor", "value", "expected"),
    [
        ("maxharris1", ROUTING_SPLIT, ("maxharris1", "applied", "defaults", "v1", None)),
        ("someone-else", ROUTING_SPLIT, ("(other)", "refused", "defaults", "defaults", "not-approver")),
        ("maxharris1", {**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}},
         ("maxharris1", "refused", "defaults", "defaults", "build-total")),
    ],
    ids=["applied-save", "refused-non-approver", "refused-bad-split"],
)
def test_routing_replay_after_crash_before_append_audit_writes_no_second_row(
    tmp_path: Path, monkeypatch, actor: str, value: dict, expected: tuple
) -> None:
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    rid = box.routing("save", expect=None, value=value, actor=actor)

    real_append = settings_apply.append_audit

    def fail_once(path, entry):
        raise OSError("disk full")

    monkeypatch.setattr(settings_apply, "append_audit", fail_once)
    with pytest.raises(OSError, match="disk full"):
        box.run()

    rows_after_crash = _routing_audit(db)
    assert len(rows_after_crash) == 1
    assert not (box.state / settings_apply.AUDIT_NAME).exists()

    monkeypatch.setattr(settings_apply, "append_audit", real_append)
    (entry,) = box.run()

    assert _routing_audit(db) == rows_after_crash
    exp_actor, exp_result, exp_prev, exp_new, exp_error = expected
    assert (entry.id, entry.actor, entry.result, entry.previous, entry.new, entry.error, entry.target) == (
        rid, exp_actor, exp_result, exp_prev, exp_new, exp_error, "routing"
    )
    assert box.audit() == [
        {
            "id": rid, "actor": exp_actor, "requested_at": "2026-11-17T10:00:00Z",
            "applied_at": heal.stamp(NOW), "device": None, "field": "save",
            "previous": exp_prev, "new": exp_new, "result": exp_result, "error": exp_error,
            "backup": None, "restarted": [], "pending": [], "version": None,
            "target": "routing", "account": None,
        }
    ]


@pytest.mark.parametrize("outage", ["missing", "invalid"])
@pytest.mark.parametrize(
    ("op", "actor", "value", "expected"),
    [
        ("save", "maxharris1", ROUTING_SPLIT, ("maxharris1", "applied", "defaults", "v1", None)),
        ("save", "someone-else", ROUTING_SPLIT, ("(other)", "refused", "defaults", "defaults", "not-approver")),
        ("save", "maxharris1", {**ROUTING_SPLIT, "claude": {"difficulty": "hard", "build": 40, "review": 50}},
         ("maxharris1", "refused", "defaults", "defaults", "build-total")),
        ("reset", "maxharris1", _OMIT, ("maxharris1", "applied", "v1", "defaults", None)),
    ],
    ids=["applied-save", "refused-non-approver", "refused-bad-split", "applied-reset"],
)
def test_routing_replay_after_crash_recovers_stored_outcome_during_config_outage(
    tmp_path: Path, monkeypatch, outage: str, op: str, actor: str, value: object, expected: tuple
) -> None:
    original_routing = (ROOT / "config" / "routing.yml").read_bytes()
    routing = tmp_path / "routing.yml"
    routing.write_bytes(original_routing)
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db, routing=routing)

    if op == "reset":
        box.routing("save", expect=None, value=ROUTING_SPLIT)
        (seed_entry,) = box.run()
        assert seed_entry.result == "applied"
        rid = box.routing("reset", expect=1, actor=actor)
    else:
        rid = box.routing("save", expect=None, value=value, actor=actor)

    audit_path = box.state / settings_apply.AUDIT_NAME
    prior_audit_len = len(box.audit()) if audit_path.exists() else 0
    prior_db_len = len(_routing_audit(db))

    real_append = settings_apply.append_audit

    def fail_once(path, entry):
        raise OSError("disk full")

    monkeypatch.setattr(settings_apply, "append_audit", fail_once)
    with pytest.raises(OSError, match="disk full"):
        box.run()

    rows_after_crash = _routing_audit(db)
    assert len(rows_after_crash) == prior_db_len + 1
    assert (len(box.audit()) if audit_path.exists() else 0) == prior_audit_len

    monkeypatch.setattr(settings_apply, "append_audit", real_append)
    if outage == "missing":
        routing.unlink()
    else:
        routing.write_text("budget: bogus\n", encoding="utf-8")

    fresh_rid = box.routing("save", expect=None, value=OTHER_ROUTING)
    recovered, fresh = box.run()

    assert _routing_audit(db) == rows_after_crash
    exp_actor, exp_result, exp_prev, exp_new, exp_error = expected
    assert (
        recovered.id, recovered.actor, recovered.result, recovered.previous,
        recovered.new, recovered.error, recovered.field, recovered.target,
    ) == (rid, exp_actor, exp_result, exp_prev, exp_new, exp_error, op, "routing")
    assert (
        fresh.id, fresh.actor, fresh.result, fresh.previous,
        fresh.new, fresh.error, fresh.field, fresh.target,
    ) == (fresh_rid, None, "refused", None, None, "no-routing-config", "save", "routing")
    assert box.audit()[prior_audit_len:] == [
        {
            "id": rid, "actor": exp_actor, "requested_at": "2026-11-17T10:00:00Z",
            "applied_at": heal.stamp(NOW), "device": None, "field": op,
            "previous": exp_prev, "new": exp_new, "result": exp_result, "error": exp_error,
            "backup": None, "restarted": [], "pending": [], "version": None,
            "target": "routing", "account": None,
        },
        {
            "id": fresh_rid, "actor": None, "requested_at": "2026-11-17T10:00:00Z",
            "applied_at": heal.stamp(NOW), "device": None, "field": "save",
            "previous": None, "new": None, "result": "refused", "error": "no-routing-config",
            "backup": None, "restarted": [], "pending": [], "version": None,
            "target": "routing", "account": None,
        },
    ]

    routing.write_bytes(original_routing)
    audit_text = audit_path.read_text(encoding="utf-8")
    assert box.run() == []
    assert audit_path.read_text(encoding="utf-8") == audit_text
    assert _routing_audit(db) == rows_after_crash


def test_routing_apply_leaves_tracked_routing_yml_byte_identical(tmp_path: Path) -> None:
    tracked = ROOT / "config" / "routing.yml"
    before = hashlib.sha256(tracked.read_bytes()).hexdigest()
    db = _orch_db(tmp_path)
    box = Box(tmp_path, db=db)
    box.routing("save", expect=None, value=ROUTING_SPLIT)
    box.routing("reset", expect=1)

    entries = box.run()

    assert [e.result for e in entries] == ["applied", "applied"]
    assert hashlib.sha256(tracked.read_bytes()).hexdigest() == before


def test_parse_request_refuses_unhashable_target() -> None:
    body = json.dumps({"target": []}).encode("utf-8")
    with pytest.raises(settings_apply.BadRequest, match="^bad-target$"):
        settings_apply.parse_request(body, "request-0001-abcdefghij")


def _pause_rows(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'feeder_pause'"
        ).fetchone():
            return []
        return connection.execute("SELECT id, actor, since FROM feeder_pause").fetchall()


def _intake_box(tmp_path: Path, *, paused: bool = False) -> tuple[Box, Path]:
    db = _orch_db(tmp_path)
    if paused:
        with closing(sqlite3.connect(db, isolation_level=None)) as connection:
            intake_pause.pause(connection, actor="earlier-actor", now=NOW - 60)
    box = Box(tmp_path, db=db)

    @contextmanager
    def forbid_claims():
        raise AssertionError("intake requests must not take the claim lock")
        yield

    box.applier = dataclasses.replace(box.applier, claims=forbid_claims)
    return box, db


def test_an_intake_pause_sets_the_flag_and_audits_the_actor(tmp_path: Path) -> None:
    box, db = _intake_box(tmp_path)
    rid = box.intake(False, True)

    (entry,) = box.run()

    assert _pause_rows(db) == [(1, "maxharris1", NOW)]
    assert box.audit() == [{
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": "paused",
        "previous": False, "new": True, "result": "applied", "error": None,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "intake", "account": None,
    }]
    assert settings_apply.describe(entry) == f"settings: {rid} applied intake.paused false -> true"
    box.unchanged()


def test_an_intake_resume_deletes_the_flag(tmp_path: Path) -> None:
    box, db = _intake_box(tmp_path, paused=True)
    rid = box.intake(True, False)

    (entry,) = box.run()

    assert _pause_rows(db) == []
    assert (entry.id, entry.result, entry.previous, entry.new, entry.actor) == (
        rid, "applied", True, False, "maxharris1")
    assert settings_apply.describe(entry) == f"settings: {rid} applied intake.paused true -> false"
    box.unchanged()


@pytest.mark.parametrize("paused", [False, True])
def test_a_stale_intake_request_is_refused_changed(tmp_path: Path, paused: bool) -> None:
    box, db = _intake_box(tmp_path, paused=paused)
    before = _pause_rows(db)
    rid = box.intake(not paused, paused)

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error, entry.previous, entry.new, entry.target) == (
        rid, "refused", "changed", paused, paused, "intake")
    assert _pause_rows(db) == before
    box.unchanged()


def _crash_then_replay(box: Box, monkeypatch, between=lambda: None) -> settings_apply.AuditEntry:
    real_append = settings_apply.append_audit

    def fail_once(path, entry):
        raise OSError("disk full")

    monkeypatch.setattr(settings_apply, "append_audit", fail_once)
    with pytest.raises(OSError, match="disk full"):
        box.run()
    assert not (box.state / settings_apply.AUDIT_NAME).exists()
    monkeypatch.setattr(settings_apply, "append_audit", real_append)
    between()
    box.applier = dataclasses.replace(box.applier, clock=lambda: NOW + 60)
    (entry,) = box.run()
    return entry


@pytest.mark.parametrize("paused", [False, True], ids=["pause", "resume"])
def test_an_intake_replay_after_a_crash_keeps_the_applied_outcome_and_time(
    tmp_path: Path, monkeypatch, paused: bool
) -> None:
    box, db = _intake_box(tmp_path, paused=paused)
    rid = box.intake(paused, not paused)

    entry = _crash_then_replay(box, monkeypatch)

    assert _pause_rows(db) == ([] if paused else [(1, "maxharris1", NOW)])
    assert box.audit() == [{
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": "paused",
        "previous": paused, "new": not paused, "result": "applied", "error": None,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "intake", "account": None,
    }]
    assert entry.result == "applied"


@pytest.mark.parametrize("paused", [False, True], ids=["stale-pause", "stale-resume"])
def test_an_intake_replay_after_a_crash_keeps_the_changed_refusal(
    tmp_path: Path, monkeypatch, paused: bool
) -> None:
    box, db = _intake_box(tmp_path, paused=paused)
    rid = box.intake(not paused, paused)

    def flip() -> None:
        with closing(sqlite3.connect(db, isolation_level=None)) as connection:
            if paused:
                intake_pause.resume(connection)
            else:
                intake_pause.pause(connection, actor="earlier-actor", now=NOW + 30)

    entry = _crash_then_replay(box, monkeypatch, flip)

    assert (entry.id, entry.result, entry.error, entry.previous, entry.new, entry.applied_at) == (
        rid, "refused", "changed", paused, paused, heal.stamp(NOW))
    assert _pause_rows(db) == ([] if paused else [(1, "earlier-actor", NOW + 30)])


@pytest.mark.parametrize("actor", ["someone-else", "claude-bot", "maxharris1[bot]"])
def test_an_intake_request_from_another_login_is_refused(tmp_path: Path, actor: str) -> None:
    box, db = _intake_box(tmp_path)
    box.intake(False, True, actor=actor)

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.actor, entry.previous) == (
        "refused", "not-approver", actor, None)
    assert _pause_rows(db) == []
    box.unchanged()


def test_an_intake_request_without_orch_db_is_refused_and_creates_none(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    box = Box(tmp_path, db=missing)
    box.intake(False, True)
    box_none = Box(tmp_path / "none")
    box_none.intake(False, True)

    entries = [*box.run(), *box_none.run()]

    assert [(e.result, e.error, e.target) for e in entries] == [
        ("refused", "no-orch-db", "intake")] * 2
    assert not missing.exists()


def test_an_intake_request_on_a_corrupt_db_fails(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database\x00\xff")
    box = Box(tmp_path, db=corrupt)
    box.intake(False, True)

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.previous, entry.new) == (
        "failed", "intake-db", None, True)


@pytest.mark.parametrize("extra,error", [
    ({"op": "pause"}, "bad-keys"),
    ({"device": "box"}, "bad-keys"),
    ({"expect": 0}, "bad-value"),
    ({"value": None}, "bad-value"),
    ({"value": "true"}, "bad-value"),
    ({"actor": 7}, "bad-actor"),
    ({"requested_at": "yesterday"}, "bad-requested_at"),
    ({"id": "another-id-abcdefghijkl"}, "id-not-file-name"),
])
def test_a_malformed_intake_request_is_refused_by_its_file_name(
    tmp_path: Path, extra: dict, error: str
) -> None:
    box, db = _intake_box(tmp_path)
    rid = box.intake(**{"expect": False, "value": True, **extra})

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error, entry.target) == (rid, "refused", error, None)
    assert _pause_rows(db) == []


def _main_with_routing_request(tmp_path: Path, *, spool: Path | None = None) -> tuple[Box, Path, int]:
    box = Box(tmp_path)
    db = Db(box.state / "orch.db").path
    box.routing("save", expect=None, value=ROUTING_SPLIT)
    orch = _orch_yml(tmp_path, spool or box.spool)
    code = settings_apply.main(["apply", "--state", str(box.state), "--orch", str(orch)],
                               environ={"HOME": str(tmp_path)}, clock=lambda: NOW)
    return box, db, code


@pytest.mark.parametrize("size", [settings_apply.MAX_REQUEST_BYTES, settings_apply.MAX_REQUEST_BYTES + 1])
def test_routing_spool_size_boundary_through_cli(tmp_path: Path, capsys, monkeypatch, size: int) -> None:
    box = Box(tmp_path)
    db = Db(box.state / "orch.db").path
    rid = box.routing("save", expect=None, value=ROUTING_SPLIT)
    path = box.spool / f"{rid}.json"
    body = path.read_bytes().ljust(size, b" ")
    path.write_bytes(body)
    path.chmod(0o640)
    assert path.stat().st_size == size
    assert path.stat().st_mode & 0o777 == 0o640

    loads = settings_apply.json.loads
    body_text = body.decode("utf-8")

    def reject_oversized_load(data, *args, **kwargs):
        if size > settings_apply.MAX_REQUEST_BYTES:
            assert data not in (body, body_text), "oversized request parsed"
        return loads(data, *args, **kwargs)

    monkeypatch.setattr(settings_apply.json, "loads", reject_oversized_load)
    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(_orch_yml(tmp_path, box.spool))],
        environ={"HOME": str(tmp_path)}, clock=lambda: NOW,
    )

    assert code == 0, capsys.readouterr().err
    (line,) = box.audit()
    assert line["id"] == rid
    config = role_router.central_routing()
    assert config is not None
    if size == settings_apply.MAX_REQUEST_BYTES:
        assert (line["result"], line["error"]) == ("applied", None)
        assert _routing_audit(db) == [
            (1, NOW, "maxharris1", "save", rid, "applied", None, "defaults", CANONICAL_ROUTING_SPLIT)
        ]
        assert _routing_live(db) == routing_settings.parse_override(ROUTING_SPLIT, config).table(version=1)
    else:
        assert (line["result"], line["error"]) == ("refused", "too-large")
        assert _routing_audit(db) == []
        assert _routing_live(db) == role_router.defaults_table(config)
        with closing(sqlite3.connect(db)) as connection:
            assert routing_settings.live_override(connection) is None


def test_a_pools_spool_between_4096_and_16384_applies(tmp_path: Path, capsys) -> None:
    box = Box(tmp_path)
    db = Db(box.state / "orch.db").path
    roles = ("build", "review", "plan", "orchestrate", "qa")
    harnesses = ("claude", "codex", "gemini", "cursor")

    def model(harness: str) -> str:
        return ("gpt-" + "x" * 122) if harness == "cursor" else ("m" + "x" * 125)

    pools = {
        role: [
            {"harness": harness, "model": model(harness), "effort": "high"}
            for harness in harnesses
        ]
        for role in roles
    }
    rid = box.routing(
        "save", expect=None, value=ROUTING_SPLIT, pools=pools, name="n" * 120,
    )
    raw = (box.spool / f"{rid}.json").read_bytes()
    assert 4096 < len(raw) <= 16384

    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(_orch_yml(tmp_path, box.spool))],
        environ={"HOME": str(tmp_path)}, clock=lambda: NOW,
    )

    assert code == 0, capsys.readouterr().err
    row = _routing_audit(db)[0]
    assert (row[3], row[4], row[5], row[6]) == ("save", rid, "applied", None)
    stored = json.loads(row[8])
    assert stored["name"] == "n" * 120
    assert stored["shares"] == _ROUTING_SHARES
    assert set(stored["pools"]) == set(roles)
    assert all(len(candidates) == 4 for candidates in stored["pools"].values())


def _routing_live_row(db: Path) -> tuple | None:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute("SELECT since, computed_at FROM routing_live").fetchone()


def test_the_cli_refreshes_routing_live_after_its_pass(tmp_path: Path, capsys) -> None:
    box, db, code = _main_with_routing_request(tmp_path)

    assert code == 0, capsys.readouterr().err
    (line,) = box.audit()
    assert line["result"] == "applied"
    assert _routing_live_row(db) == (NOW - 7 * 86400, NOW)


def test_a_refresh_that_raises_changes_neither_exit_status_nor_audit(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    def refresh(db, *, now):
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(routing_settings, "refresh_observed", refresh)
    box, db, code = _main_with_routing_request(tmp_path)

    out = capsys.readouterr()
    assert code == 0
    (line,) = box.audit()
    assert out.out == f'settings: {line["id"]} applied routing.save "defaults" -> "v1"\n'
    assert out.err == "settings apply: routing live: RuntimeError\n"
    audit = (box.state / settings_apply.AUDIT_NAME).read_text()
    for text in (audit, out.out, out.err):
        assert TOKEN not in text


def test_a_spool_error_still_refreshes(tmp_path: Path, capsys) -> None:
    _, db, code = _main_with_routing_request(tmp_path, spool=tmp_path / "absent")

    assert code == 1
    assert "spool unreadable" in capsys.readouterr().err
    assert _routing_live_row(db) == (NOW - 7 * 86400, NOW)


JOB_STOP_ID = "job-stop-request-0001"
JOB_STOP_TIME = "2026-11-17T10:00:00Z"


def _job_stop_body(job_id: str = "job-42", actor: str = "maxharris1") -> dict[str, object]:
    return {"id": JOB_STOP_ID, "actor": actor, "requested_at": JOB_STOP_TIME,
            "target": "job", "op": "stop", "job_id": job_id}


def _job_stop_box(tmp_path: Path, db: Path | None = None) -> Box:
    box = Box(tmp_path, db=db)

    def forbid_claims():
        pytest.fail("job stop took the machine claim lock")

    box.applier = dataclasses.replace(box.applier, claims=forbid_claims)
    return box


def test_job_stop_parse() -> None:
    request = settings_apply.parse_request(json.dumps(_job_stop_body()).encode(), JOB_STOP_ID)
    assert request == settings_apply.JobStopRequest(JOB_STOP_ID, "maxharris1", JOB_STOP_TIME, "job-42")


@pytest.mark.parametrize(("key", "value", "error"), [
    ("job_id", _OMIT, "bad-keys"),
    ("extra", 1, "bad-keys"),
    ("op", "cancel", "bad-op"),
    ("job_id", 123, "bad-job_id"),
    ("job_id", "  ", "bad-job_id"),
    ("id", "other-file-name-123", "id-not-file-name"),
    ("actor", None, "bad-actor"),
    ("requested_at", "yesterday", "bad-requested_at"),
])
def test_job_stop_parse_refusals(tmp_path: Path, key: str, value: object, error: str) -> None:
    box = _job_stop_box(tmp_path)
    body = _job_stop_body()
    if value is _OMIT:
        del body[key]
    else:
        body[key] = value
    _write_spool_request(box.spool, JOB_STOP_ID, body)

    box.run()

    box.unchanged()
    audit, = box.audit()
    assert (audit["id"], audit["result"], audit["error"]) == (JOB_STOP_ID, "refused", error)


def _run_job_stop(box: Box, job_id: str, *, actor: str = "maxharris1",
                  result: str, previous: str | None = None, new: str | None = None,
                  error: str | None = None) -> None:
    _write_spool_request(box.spool, JOB_STOP_ID, _job_stop_body(job_id, actor))
    entry, = box.run()
    box.unchanged()
    audit, = box.audit()
    assert (audit["id"], audit["requested_at"], audit["target"], audit["field"],
            audit["device"], audit["account"]) == (JOB_STOP_ID, JOB_STOP_TIME, "job", "stop", None, None)
    assert (audit["result"], audit["previous"], audit["new"], audit["error"]) == (result, previous, new, error)
    if error == "not-approver":
        assert audit["actor"] == "(other)"
        assert actor not in json.dumps(audit)
    else:
        assert audit["actor"].casefold() == actor.casefold()
    description = f"settings: {JOB_STOP_ID} {result} job.stop {json.dumps(previous)} -> {json.dumps(new)}"
    assert settings_apply.describe(entry) == (f"{description} ({error})" if error else description)


@pytest.mark.parametrize(("state", "action", "actor", "error"), [
    ("queued", "build", "MaxHarris1", None),
    ("running", "build", "maxharris1", None),
    ("done", "build", "maxharris1", "too-late"),
    ("queued", "qa", "maxharris1", "not-stoppable"),
    ("queued", "build", "other-user", "not-approver"),
])
def test_job_stop_queue_outcomes(tmp_path: Path, state: str, action: str, actor: str, error: str | None) -> None:
    db = tmp_path / "orch.db"
    box = _job_stop_box(tmp_path, db)
    queue = SQLiteJobQueue(db, clock=lambda: NOW - 60)
    recipient = "qa" if action == "qa" else "claude"
    job = queue.enqueue(JobRequest("owner/repo", "42", action, recipient, "c-1", 3600), dedupe_key="job")
    if state in ("running", "done"):
        assert queue.claim(recipient) is not None
    if state == "done":
        queue.finish(job.id, owner=recipient, handoff_comment_id="c-done")

    if error is None:
        _run_job_stop(box, job.id, actor=actor, result="applied", previous=state, new="cancelled")
    else:
        previous = None if error == "not-approver" else state
        _run_job_stop(box, job.id, actor=actor, result="refused", previous=previous, error=error)

    with queue.connect() as connection:
        row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()
        assert row["state"] == ("cancelled" if error is None else state)
        if error is None:
            event, = connection.execute("SELECT event, detail, recorded_at FROM job_events WHERE job_id = ?", (job.id,))
            assert tuple(event) == ("cancelled", "stopped-by-approver: maxharris1", NOW)


def test_job_stop_unknown_job(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW)
    _run_job_stop(_job_stop_box(tmp_path, db), "unknown", result="refused", error="unknown-job")


@pytest.mark.parametrize(("database", "result", "error"), [
    ("unset", "refused", "no-orch-db"),
    ("missing", "refused", "no-orch-db"),
    ("corrupt", "failed", "job-db"),
    ("empty", "failed", "job-db"),
])
def test_job_stop_database_errors(tmp_path: Path, database: str, result: str, error: str) -> None:
    db = tmp_path / "orch.db"
    if database == "empty":
        db.touch()
    elif database == "corrupt":
        db.write_bytes(b"invalid database")
    box = _job_stop_box(tmp_path, None if database == "unset" else db)
    _run_job_stop(box, "job-42", result=result, error=error)
    if database == "missing":
        assert not db.exists()


def test_job_stop_database_write_failure_keeps_job_queued(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    job = queue.enqueue(JobRequest("owner/repo", "42", "build", "claude", "c-1", 3600), dedupe_key="job")
    with queue.connect() as connection:
        connection.execute("""
            CREATE TRIGGER refuse_stop BEFORE UPDATE OF state ON jobs
            BEGIN SELECT RAISE(ABORT, 'write failed'); END
        """)

    _run_job_stop(_job_stop_box(tmp_path, db), job.id, result="failed", error="job-db")

    with queue.connect() as connection:
        row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()
        assert row["state"] == "queued"


def _owner_db(tmp_path: Path, *, ticket_id: str = "42") -> Path:
    db = tmp_path / "owner-orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW)

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        return conn

    StateSchema(state_path=db, connect=connect).initialize()
    with closing(connect()) as connection:
        connection.execute(
            "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
            ("maxharris1/factory", ticket_id, NOW - 100),
        )
        connection.execute(
            """
            INSERT INTO ticket_state (
                repo, ticket_id, gate_count, stuck, workflow_state, paused_question_id
            ) VALUES (?, ?, 0, 0, 'waiting-max', 'q-42')
            """,
            ("maxharris1/factory", ticket_id),
        )
        connection.commit()
    return db


def _owner_pass_jobs(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        return list(
            connection.execute(
                "SELECT id, action, recipient, ticket_id, detail FROM jobs "
                "WHERE action = 'passed-to-driver' ORDER BY created_at, id"
            ).fetchall()
        )


def _take_flag(ticket_id: str) -> dict:
    return {"repo": "maxharris1/factory", "ticket_id": ticket_id,
            "subject": "flag:dedupe-dropped", "expect": {"reason": "dedupe-dropped"}}


def _seed_take_flags(db: Path) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        for ticket_id in ("42", "43", "44"):
            attention.raise_flag(connection, ("maxharris1/factory", ticket_id, "dedupe-dropped"),
                                 "dropped", NOW - 20)


@pytest.mark.parametrize("selected", [("42",), ("42", "43")], ids=["single", "cause-group"])
def test_owner_take_applies_only_selected_flags(tmp_path: Path, selected: tuple[str, ...]) -> None:
    db = _owner_db(tmp_path)
    _seed_take_flags(db)
    box = Box(tmp_path, db=db)
    rid = box.take([_take_flag(ticket) for ticket in selected], note=f"checking {TOKEN}")

    with closing(sqlite3.connect(db)) as connection:
        jobs = connection.execute("SELECT * FROM jobs").fetchall()
    entry, = box.run()
    assert (entry.id, entry.result, entry.target, entry.field, entry.previous, entry.new) == (
        rid, "applied", "owner", "take", "driver", "approver")
    assert len(box.audit()) == 1
    assert TOKEN not in json.dumps(box.audit()) + settings_apply.describe(entry)
    with closing(sqlite3.connect(db)) as connection:
        rows = connection.execute(
            "SELECT ticket_id, owner, note, set_by, request_id, wake_job_id FROM item_owner ORDER BY seq"
        ).fetchall()
        assert rows == [(ticket, "approver", "checking [redacted-token]", "maxharris1", rid, None)
                        for ticket in selected]
        assert connection.execute("SELECT * FROM jobs").fetchall() == jobs


def test_owner_spool_refuses_invalid_unicode_and_applies_the_next_request(tmp_path: Path) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)
    invalid = {
        box.owner(note="\ud800"): "bad-note",
        box.take([_take_flag("42")], note="\udfff"): "bad-note",
        box.owner(repo="\ud800"): "bad-repo",
        box.take([_take_flag("42"), dict(_take_flag("43"), ticket_id="\udfff")]): "bad-ticket_id",
        box.owner(subject="flag:\ud800"): "bad-subject",
        box.owner(actor="\ud800"): "bad-actor",
        box.owner(expect={"state": "waiting-max", "why": "question", "comment_id": "\udfff"}): "bad-expect",
    }
    valid = box.owner(note="確認済み 🚀")

    for rid, error in invalid.items():
        with pytest.raises(settings_apply.BadRequest, match=f"^{error}$"):
            settings_apply.parse_request((box.spool / f"{rid}.json").read_bytes(), rid)
    assert [(entry.id, entry.result, entry.error) for entry in box.run()] == [
        *((rid, "refused", error) for rid, error in invalid.items()),
        (valid, "applied", None),
    ]
    assert box.run() == []
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT request_id, note FROM item_owner").fetchall() == [
            (valid, "確認済み 🚀"),
        ]


def _db_dump(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as connection:
        return list(connection.iterdump())


@pytest.mark.parametrize(("items", "error"), [
    ([], "bad-items"),
    ({"42": _take_flag("42")}, "bad-items"),
    ([_take_flag("42"), _take_flag("42")], "duplicate-item"),
    ([_take_flag("42"), dict(_take_flag("42"), repo="MaxHarris1/Factory", expect=None)],
     "duplicate-item"),
    ([dict(_take_flag("42"), note="per-item")], "bad-keys"),
    ([{"repo": "a/b"}], "bad-keys"),
    ([dict(_take_flag("42"), repo=[])], "bad-repo"),
    ([dict(_take_flag("42"), subject="flag:")], "bad-subject"),
    pytest.param(None, "bad-keys", id="flat-pass-payload"),
])
def test_owner_take_rejects_malformed_selection(tmp_path: Path, items: object, error: str) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)
    if items is None:
        box.owner("take")
    else:
        box.take(items)
    before = _db_dump(db)
    entry, = box.run()
    assert (entry.result, entry.error) == ("refused", error)
    assert _db_dump(db) == before


@pytest.mark.parametrize("error", [
    "not-approver", "bad-note", "bad-expect", "not-waiting", "changed", "already-taken"
])
@pytest.mark.parametrize("legacy", [False, True], ids=["with-history", "legacy"])
def test_owner_take_refusals_leave_entire_db_unchanged(tmp_path: Path, error: str, legacy: bool) -> None:
    if legacy:
        db = tmp_path / "legacy.db"
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("CREATE TABLE ticket_state (repo, ticket_id, workflow_state)")
            connection.execute("INSERT INTO ticket_state VALUES ('maxharris1/factory', '42', 'waiting-max')")
        wait_comment = None
    else:
        db = _owner_db(tmp_path)
        wait_comment = "q-42"
    _seed_take_flags(db)
    box = Box(tmp_path, db=db)
    if not legacy:
        box.take([_take_flag("44")])
        seeded, = box.run()
        assert seeded.result == "applied"
    second = _take_flag("43")
    if error == "bad-expect":
        second["expect"] = ["bad"]
    elif error == "not-waiting":
        second["ticket_id"] = "absent"
    elif error == "changed":
        second["expect"] = {"reason": "different-cause"}
    elif error == "already-taken":
        second.update(ticket_id="42", subject="wait",
                      expect={"state": "waiting-max", "why": "question", "comment_id": wait_comment})
    box.take([_take_flag("42"), second], actor="outsider" if error == "not-approver" else "maxharris1",
             note="x" * 501 if error == "bad-note" else "")
    before = _db_dump(db)
    entry, = box.run()
    assert (entry.result, entry.error) == ("refused", error)
    assert _db_dump(db) == before


@pytest.mark.parametrize("clear", [False, True], ids=["intact", "after-cleanup"])
def test_owner_take_crash_replay_keeps_committed_batch(tmp_path: Path, monkeypatch, clear: bool) -> None:
    db = _owner_db(tmp_path)
    _seed_take_flags(db)
    box = Box(tmp_path, db=db)
    rid = box.take([_take_flag("42"), _take_flag("43")])
    before_replay = []

    def after_commit():
        with closing(sqlite3.connect(db)) as connection, connection:
            assert connection.execute("SELECT COUNT(*) FROM item_owner").fetchone() == (2,)
            if clear:
                for ticket in ("42", "43"):
                    assert attention.clear_flag(connection, ("maxharris1/factory", ticket, "dedupe-dropped"))
        before_replay.extend(_db_dump(db))

    entry = _crash_then_replay(box, monkeypatch, after_commit)
    assert (entry.id, entry.result, entry.previous, entry.new, entry.actor) == (
        rid, "applied", "driver", "approver", "maxharris1")
    assert [(row["id"], row["result"]) for row in box.audit()] == [(rid, "applied")]
    assert _db_dump(db) == before_replay
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT request_id FROM item_owner_take_receipts").fetchall() == [(rid,)]
        assert connection.execute("SELECT COUNT(*) FROM item_owner").fetchone() == ((0 if clear else 2),)


def test_owner_take_receipt_requires_same_actor_and_selection(tmp_path: Path) -> None:
    db = _owner_db(tmp_path)
    _seed_take_flags(db)
    box = Box(tmp_path, db=db)
    rid = box.take([_take_flag("42"), _take_flag("43")])
    body = json.loads((box.spool / f"{rid}.json").read_bytes())

    def apply(**changes):
        request = settings_apply.parse_request(json.dumps(body | changes).encode(), rid)
        return box.applier.apply(request)

    assert apply().result == "applied"
    before = _db_dump(db)
    box.applier = dataclasses.replace(box.applier, approver="new-approver")
    assert apply(actor="new-approver").error == "not-approver"
    assert apply(items=[_take_flag("44")]).error == "changed"
    replay = apply(items=[dict(_take_flag("43"), repo="MaxHarris1/Factory"), _take_flag("42")])
    assert (replay.result, replay.actor) == ("applied", "maxharris1")
    assert _db_dump(db) == before


def test_owner_take_rolls_back_second_insert_and_can_retry(tmp_path: Path) -> None:
    db = _owner_db(tmp_path)
    _seed_take_flags(db)
    box = Box(tmp_path, db=db)
    rid = box.take([_take_flag("42"), _take_flag("43")])
    request = settings_apply.parse_request((box.spool / f"{rid}.json").read_bytes(), rid)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("""
            CREATE TRIGGER fail_second BEFORE INSERT ON item_owner
            WHEN NEW.ticket_id = '43' AND EXISTS (SELECT 1 FROM item_owner WHERE ticket_id = '42')
            BEGIN SELECT RAISE(ABORT, 'second insert failed'); END
        """)
    before = _db_dump(db)
    failed = box.applier.apply(request)
    assert (failed.result, failed.error) == ("failed", "owner-db")
    assert _db_dump(db) == before
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DROP TRIGGER fail_second")
    assert box.applier.apply(request).result == "applied"
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT ticket_id, request_id FROM item_owner ORDER BY seq").fetchall() == [
            ("42", rid), ("43", rid)]
        assert connection.execute("SELECT request_id FROM item_owner_take_receipts").fetchall() == [(rid,)]


FAULT_REPO = "maxharris1/factory"


def _fault_box(tmp_path: Path, db: Path | None, repo: str | None = FAULT_REPO) -> Box:
    box = Box(tmp_path, db=db)

    def forbidden_claims():
        raise AssertionError("fault requests must not take the claim lock")

    box.applier = dataclasses.replace(box.applier, repo=repo, claims=forbidden_claims)
    return box


def _deliver_faults(queue: SQLiteJobQueue) -> None:
    dispatcher = Dispatcher(queue.path, queue, trusted_logins=TRUSTED_LOGINS,
                            review_actions=FakeReviewActions(), grok_delivery=PullDriverDelivery())
    dispatcher.reconcile_jobs()


def test_fault_queues_one_redacted_driver_wake(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_POLL_LOG", raising=False)
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    box = _fault_box(tmp_path, db)
    log = tmp_path / "poller.log"
    log.write_text(f"health: pc probe timed out\nbox: unrelated failure\npc: retry {TOKEN}\n")
    rid = box.fault(actor="MAXHARRIS1", text=f"pc cannot be reached {TOKEN}")

    (entry,) = box.run()
    assert (entry.id, entry.actor, entry.result, entry.error, entry.target, entry.field,
            entry.previous, entry.new) == (rid, "maxharris1", "applied", None, "owner", "fault", None, None)
    (audit,) = box.audit()
    assert audit == json.loads(entry.line())
    for sentinel in (TOKEN, "pc cannot be reached", "health: pc probe timed out", "unrelated failure"):
        assert sentinel not in json.dumps(audit) + settings_apply.describe(entry)
    box.unchanged()
    [job] = queue.outstanding()
    assert (job.request.repo, job.request.action, job.request.ticket_id, job.request.recipient) == (
        FAULT_REPO, "fault-to-driver", "fault@unreachable:pc", "grok")
    assert job.request.source_comment_id == f"owner-fault:{rid}"
    detail = json.loads(job.request.detail)
    assert (detail["fault"], detail["device"], detail["by"]) == ("unreachable", "pc", "maxharris1")
    assert detail["text"].startswith("pc cannot be reached [redacted")
    assert detail["detail"].startswith(
        "maxharris1 handed the unreachable fault on pc to the driver: pc cannot be reached [redacted")
    first, second = detail["log"]
    assert first == "health: pc probe timed out" and second.startswith("pc: retry [redacted")
    assert TOKEN not in job.request.detail and "unrelated failure" not in job.request.detail
    _deliver_faults(queue)
    claim = claim_next(db, claimer="driver", now=lambda: NOW)
    assert claim is not None
    assert claim.job_id == claim.wake["job_id"] == job.id
    assert (claim.wake["repo"], claim.wake["action"], claim.wake["ticket_id"], claim.wake["detail"]) == (
        job.request.repo, job.request.action, job.request.ticket_id, job.request.detail)
    assert claim_next(db, claimer="driver", now=lambda: NOW) is None
    assert box.run() == []


def test_fault_handoff_accepts_published_redacted_device(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_POLL_LOG", raising=False)
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    box = _fault_box(tmp_path, db)
    selector = "[redacted]"
    title = f"{selector} cannot be reached"
    rid = box.fault(device=selector, text=title)

    (entry,) = box.run()
    assert (entry.id, entry.result, entry.error) == (rid, "applied", None)
    [job] = queue.outstanding()
    assert job.request.ticket_id == f"fault@unreachable:{selector}"
    detail = json.loads(job.request.detail)
    assert (detail["device"], detail["text"]) == (selector, title)


def _fault_rows(db: Path) -> tuple[list[tuple], list[tuple]]:
    with closing(sqlite3.connect(db)) as connection:
        return (connection.execute("SELECT id, state, detail FROM jobs").fetchall(),
                connection.execute("SELECT job_id, pull_state, payload FROM driver_inbox").fetchall())


def test_second_fault_while_open_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_POLL_LOG", raising=False)
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    box = _fault_box(tmp_path, db)
    rid = box.fault(text="original fault diagnostic")
    before_replay = []

    def after_commit():
        before_replay.append(_fault_rows(db))
        assert len(before_replay[0][0]) == 1

    entry = _crash_then_replay(box, monkeypatch, after_commit)
    assert (entry.id, entry.result, entry.error) == (rid, "applied", None)
    assert [(row["id"], row["result"], row["error"]) for row in box.audit()] == [(rid, "applied", None)]
    assert _fault_rows(db) == before_replay[0]
    [job] = queue.outstanding()
    assert json.loads(job.request.detail)["text"] == "original fault diagnostic"

    def refuse_distinct_request(text: str):
        before = _fault_rows(db)
        distinct = box.fault(text=text)
        (refused,) = box.run()
        assert (refused.id, refused.actor, refused.target, refused.field, refused.result,
                refused.error, refused.previous, refused.new) == (
                    distinct, "maxharris1", "owner", "fault", "refused", "already-handed", None, None)
        assert (box.audit()[-1]["id"], box.audit()[-1]["result"], box.audit()[-1]["error"]) == (
            distinct, "refused", "already-handed")
        assert _fault_rows(db) == before
        assert box.run() == []

    refuse_distinct_request("replacement before delivery")
    _deliver_faults(queue)
    assert queue.outstanding() == ()
    claim = claim_next(db, claimer="driver", now=lambda: NOW)
    assert claim is not None and claim.job_id == job.id
    assert claim.wake["detail"] == job.request.detail
    jobs, inbox = _fault_rows(db)
    assert len(jobs) == len(inbox) == 1
    assert jobs[0][0] == inbox[0][0] == claim.job_id
    assert inbox[0][1] == "claimed" and json.loads(inbox[0][2]) == claim.wake
    refuse_distinct_request("replacement after claim")
    assert claim_next(db, claimer="driver", now=lambda: NOW) is None
    box.unchanged()


@pytest.mark.parametrize(("case", "changes", "result", "error"), [
    ("unauthorized", {"actor": f"outsider-{TOKEN}"}, "refused", "not-approver"),
    ("bare", {"fault": "unreachable", "device": None}, "refused", "bad-device"),
    ("scoped-aggregate", {"fault": "down"}, "refused", "bad-device"),
    ("forged-note", {"note": "forged"}, "refused", "bad-keys"),
    ("no-repo", {}, "refused", "no-orch-repo"),
    ("missing-db", {}, "refused", "no-orch-db"),
    ("unset-db", {}, "refused", "no-orch-db"),
    ("corrupt-db", {}, "failed", "owner-db"),
    ("empty-db", {}, "failed", "owner-db"),
    ("unreadable-log", {}, "failed", "fault-evidence"),
])
def test_fault_spool_refusals(tmp_path: Path, monkeypatch, case, changes, result, error) -> None:
    monkeypatch.delenv("ORCH_POLL_LOG", raising=False)
    db = tmp_path / "orch.db"
    queue = None
    if case == "corrupt-db":
        db.write_text("not a sqlite database")
    elif case == "empty-db":
        db.touch()
    elif case not in ("missing-db", "unset-db"):
        queue = SQLiteJobQueue(db, clock=lambda: NOW)
    box = _fault_box(tmp_path, None if case == "unset-db" else db,
                     None if case == "no-repo" else FAULT_REPO)
    log = tmp_path / "poller.log"
    log.write_text("pc probe failed")
    open_file = Path.open

    def read_log(path, *args, **kwargs):
        if path == log:
            if case != "unreadable-log":
                raise AssertionError("refused requests must not read fault evidence")
            raise PermissionError(f"synthetic unreadable log {TOKEN}")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_log)
    rid = box.fault(text=f"private diagnostic {TOKEN}", **changes)
    db_before = db.read_bytes() if db.exists() else None
    (entry,) = box.run()
    assert (entry.id, entry.result, entry.error) == (rid, result, error)
    if case == "unauthorized":
        assert entry.actor == "(other)"
    audit = json.dumps(box.audit()) + settings_apply.describe(entry)
    assert TOKEN not in audit and "private diagnostic" not in audit and "outsider-" not in audit
    box.unchanged()
    if queue is not None:
        assert queue.outstanding() == ()
        if case != "unreadable-log":
            assert db.read_bytes() == db_before
    elif db_before is None:
        assert not db.exists()
    else:
        assert db.read_bytes() == db_before


def test_owner_pass_applies_without_touching_machines_claims_or_services(tmp_path: Path) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)

    def forbidden_claims():
        raise AssertionError("owner requests must not take the claim lock")

    box.applier = dataclasses.replace(box.applier, claims=forbidden_claims)
    rid = box.owner("pass", note=f"go ahead with {TOKEN}")

    (entry,) = box.run()

    box.unchanged()
    assert (
        entry.id,
        entry.actor,
        entry.target,
        entry.field,
        entry.previous,
        entry.new,
        entry.result,
        entry.error,
    ) == (rid, "maxharris1", "owner", "pass", "approver", "driver", "applied", None)
    assert settings_apply.describe(entry) == f'settings: {rid} applied owner.pass "approver" -> "driver"'
    audit_text = (box.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8")
    assert TOKEN not in audit_text
    assert TOKEN not in settings_apply.describe(entry)

    jobs = _owner_pass_jobs(db)
    assert len(jobs) == 1
    assert jobs[0][1:4] == ("passed-to-driver", "grok", "42")
    assert TOKEN not in jobs[0][4]
    with closing(sqlite3.connect(db)) as connection:
        rec = item_owner.current_owner(connection, "maxharris1/factory", "42", item_owner.WAIT_SUBJECT)
    assert rec is not None
    assert rec.owner == "driver"
    assert TOKEN not in rec.note


def test_owner_pass_second_tab_refused_and_crash_replay_queues_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)
    rid1 = box.owner("pass", note="first pass")

    real_append = settings_apply.append_audit

    def fail_once(path, entry):
        raise OSError("disk full")

    monkeypatch.setattr(settings_apply, "append_audit", fail_once)
    with pytest.raises(OSError, match="disk full"):
        box.run()

    assert len(_owner_pass_jobs(db)) == 1
    assert not (box.state / settings_apply.AUDIT_NAME).exists()

    monkeypatch.setattr(settings_apply, "append_audit", real_append)
    rid2 = box.owner("pass", note="second tab")

    replayed, second = box.run()

    box.unchanged()
    assert (replayed.id, replayed.result, replayed.previous, replayed.new, replayed.error) == (
        rid1,
        "applied",
        "approver",
        "driver",
        None,
    )
    assert (second.id, second.result, second.previous, second.new, second.error) == (
        rid2,
        "refused",
        "driver",
        "driver",
        "already-passed",
    )
    assert (
        settings_apply.describe(second)
        == f'settings: {rid2} refused owner.pass "driver" -> "driver" (already-passed)'
    )
    assert len(_owner_pass_jobs(db)) == 1
    assert box.run() == []


def test_owner_pass_refuses_non_approver_without_leaking_actor_or_note(tmp_path: Path) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)
    rid = box.owner("pass", actor=f"evil-{TOKEN}", note=f"secret-{TOKEN}")

    (entry,) = box.run()

    box.unchanged()
    assert (entry.id, entry.actor, entry.result, entry.error, entry.target, entry.field) == (
        rid,
        "(other)",
        "refused",
        "not-approver",
        "owner",
        "pass",
    )
    audit_text = (box.state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8")
    assert TOKEN not in audit_text
    assert TOKEN not in settings_apply.describe(entry)
    assert _owner_pass_jobs(db) == []


def test_owner_pass_refuses_missing_db_and_fails_corrupt_db(tmp_path: Path) -> None:
    missing_db = tmp_path / "missing.db"
    box_missing = Box(tmp_path / "m", db=missing_db)
    rid_missing = box_missing.owner("pass")

    (entry_missing,) = box_missing.run()

    box_missing.unchanged()
    assert not missing_db.exists()
    assert (
        entry_missing.id,
        entry_missing.actor,
        entry_missing.result,
        entry_missing.error,
        entry_missing.target,
        entry_missing.field,
    ) == (rid_missing, None, "refused", "no-orch-db", "owner", "pass")

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_text("not a sqlite database", encoding="utf-8")
    box_corrupt = Box(tmp_path / "c", db=corrupt_db)
    rid_corrupt = box_corrupt.owner("pass")

    (entry_corrupt,) = box_corrupt.run()

    box_corrupt.unchanged()
    assert (
        entry_corrupt.id,
        entry_corrupt.actor,
        entry_corrupt.result,
        entry_corrupt.error,
        entry_corrupt.target,
        entry_corrupt.field,
    ) == (rid_corrupt, None, "failed", "owner-db", "owner", "pass")


@pytest.mark.parametrize(
    ("kwargs", "expected_error"),
    [
        ({"extra": 1}, "bad-keys"),
        ({"omit": ("expect",)}, "bad-keys"),
        ({"op": "assign"}, "bad-op"),
        ({"subject": "other"}, "bad-subject"),
        ({"subject": "flag:"}, "bad-subject"),
        ({"note": 123}, "bad-note"),
        ({"note": None}, "bad-note"),
        ({"id": "different-request-id-0001"}, "id-not-file-name"),
        ({"requested_at": "not-a-timestamp"}, "bad-requested_at"),
        ({"repo": ""}, "bad-repo"),
        ({"ticket_id": ""}, "bad-ticket_id"),
    ],
)
def test_owner_pass_parse_errors_are_refused_cleanly(
    tmp_path: Path, kwargs: dict[str, object], expected_error: str
) -> None:
    db = _owner_db(tmp_path)
    box = Box(tmp_path, db=db)
    rid = box.owner(**kwargs)

    (entry,) = box.run()

    box.unchanged()
    assert (entry.id, entry.result, entry.error) == (rid, "refused", expected_error)
    assert _owner_pass_jobs(db) == []


def test_owner_pass_dedupe_dropped_spool_preserves_flag_and_refuses_second_tab(
    tmp_path: Path,
) -> None:
    db = _owner_db(tmp_path)
    subject = item_owner.flag_subject(attention.DEDUPE_DROPPED)
    with closing(sqlite3.connect(db)) as connection:
        attention.raise_flag(
            connection, ("maxharris1/factory", "42", attention.DEDUPE_DROPPED), "dropped", NOW - 20
        )
        item_owner.record_owner(
            connection,
            repo="maxharris1/factory",
            ticket_id="42",
            subject=subject,
            owner="approver",
            note="taking flag",
            set_by="maxharris1",
            set_at=NOW - 10,
            request_id="req-take-dedupe-0001",
        )
        connection.commit()

    box = Box(tmp_path, db=db)
    rid1 = box.owner(
        "pass",
        subject=subject,
        expect={"reason": attention.DEDUPE_DROPPED},
        note="requeue dropped job",
    )
    rid2 = box.owner(
        "pass",
        subject=subject,
        expect={"reason": attention.DEDUPE_DROPPED},
        note="second tab",
    )

    first, second = box.run()

    box.unchanged()
    assert (first.id, first.result, first.error, first.previous, first.new) == (
        rid1,
        "applied",
        None,
        "approver",
        "driver",
    )
    assert (second.id, second.result, second.error, second.previous, second.new) == (
        rid2,
        "refused",
        "already-passed",
        "driver",
        "driver",
    )
    assert len(_owner_pass_jobs(db)) == 1
    with closing(sqlite3.connect(db)) as connection:
        flags = connection.execute(
            "SELECT reason FROM needs_attention WHERE repo = 'maxharris1/factory' AND ticket_id = '42'"
        ).fetchall()
        current = item_owner.current_owner(connection, "maxharris1/factory", "42", subject)
    assert flags == [(attention.DEDUPE_DROPPED,)]
    assert current is not None
    assert current.owner == "driver"
    assert current.request_id == rid1


_SKIP_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod")


@_SKIP_ROOT
@pytest.mark.parametrize("mode", [0o000, 0o100])
def test_unreadable_spool_directory_raises_spool_error_without_auditing(
    tmp_path: Path, mode: int
) -> None:
    box = Box(tmp_path)
    box.request()
    box.spool.chmod(mode)
    try:
        with pytest.raises(settings_apply.SpoolError) as caught:
            box.run()
        message = str(caught.value)
        for token in ("spool unreadable", str(box.spool), "0750", "2750", "0640"):
            assert token in message, message
        assert not (box.state / settings_apply.AUDIT_NAME).exists()
        box.unchanged()
    finally:
        box.spool.chmod(0o755)


@_SKIP_ROOT
def test_spool_in_unreadable_parent_raises_spool_error_without_auditing(tmp_path: Path) -> None:
    box = Box(tmp_path)
    parent = tmp_path / "restricted"
    spool = parent / "spool"
    spool.mkdir(parents=True)
    spool.chmod(0o750)
    parent.chmod(0o000)
    try:
        for call in (
            lambda: LocalSpool(spool).read(),
            lambda: run_pass(box.applier, LocalSpool(spool), OWNER),
        ):
            with pytest.raises(settings_apply.SpoolError) as caught:
                call()
            message = str(caught.value)
            for token in ("spool unreadable", str(spool), "0750", "2750", "0640"):
                assert token in message, message
        assert not (box.state / settings_apply.AUDIT_NAME).exists()
        box.unchanged()
    finally:
        parent.chmod(0o755)


@_SKIP_ROOT
def test_unreadable_request_file_raises_spool_error_then_applies_once_readable(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path)
    rid = box.request()
    path = box.spool / f"{rid}.json"
    path.chmod(0o000)
    try:
        with pytest.raises(settings_apply.SpoolError) as caught:
            box.run()
        message = str(caught.value)
        for token in ("spool unreadable", str(path), "0750", "2750", "0640"):
            assert token in message, message
        assert not (box.state / settings_apply.AUDIT_NAME).exists()
        box.unchanged()

        path.chmod(0o640)
        box.spool.chmod(0o750)
        (entry,) = box.run()
        assert (entry.id, entry.result) == (rid, "pending")
    finally:
        box.spool.chmod(0o755)
        path.chmod(0o640)


@_SKIP_ROOT
@pytest.mark.parametrize("mode", [0o640, 0o000])
def test_a_fifo_request_file_is_refused(tmp_path: Path, mode: int) -> None:
    box = Box(tmp_path)
    path = box.spool / "fifo-request-000001.json"
    os.mkfifo(path, mode)
    path.chmod(mode)
    try:
        (entry,) = box.run()
        assert (entry.result, entry.error) == ("refused", "not-a-regular-file")
        box.unchanged()
    finally:
        path.chmod(0o640)


@_SKIP_ROOT
def test_ssh_spool_unreadable_request_file_raises_spool_error_then_applies(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path)
    rid = box.request()
    path = box.spool / f"{rid}.json"

    def runner(argv, **kwargs):
        return subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)

    path.chmod(0o000)
    try:
        with pytest.raises(settings_apply.SpoolError) as caught:
            run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
        assert "exit 4" in str(caught.value)
        assert not (box.state / settings_apply.AUDIT_NAME).exists()
        box.unchanged()

        path.chmod(0o640)
        (entry,) = run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
        assert (entry.id, entry.result) == (rid, "pending")
    finally:
        path.chmod(0o640)


@_SKIP_ROOT
def test_ssh_spool_unreadable_directory_raises_spool_error_without_auditing(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path)
    box.request()

    def runner(argv, **kwargs):
        return subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)

    box.spool.chmod(0o100)
    try:
        with pytest.raises(settings_apply.SpoolError) as caught:
            run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
        assert "exit 3" in str(caught.value)
        assert not (box.state / settings_apply.AUDIT_NAME).exists()
        box.unchanged()
    finally:
        box.spool.chmod(0o755)


@pytest.mark.parametrize("dir_mode", [0o750, 0o2750])
def test_group_readable_spool_modes_are_trusted_and_apply(tmp_path: Path, dir_mode: int) -> None:
    item = settings_apply.SpoolFile("request-0001-abcdefghij.json", OWNER, 0o640, True, b"{}")
    listing = settings_apply.SpoolListing(True, dir_mode, (item,))
    assert settings_apply.untrusted(listing, item, OWNER) is None

    box = Box(tmp_path)
    rid = box.request()
    path = box.spool / f"{rid}.json"
    path.chmod(0o640)
    box.spool.chmod(dir_mode)
    try:
        (entry,) = box.run()
        assert (entry.id, entry.result) == (rid, "pending")
    finally:
        box.spool.chmod(0o755)


@pytest.mark.parametrize(
    ("dir_mode", "file_mode", "error"),
    [
        (0o770, 0o640, "spool-writable-by-others"),
        (0o750, 0o660, "untrusted-mode"),
    ],
)
def test_group_writable_spool_and_file_modes_are_refused(
    tmp_path: Path, dir_mode: int, file_mode: int, error: str
) -> None:
    item = settings_apply.SpoolFile("request-0001-abcdefghij.json", OWNER, file_mode, True, b"{}")
    listing = settings_apply.SpoolListing(True, dir_mode, (item,))
    assert settings_apply.untrusted(listing, item, OWNER) == error

    box = Box(tmp_path)
    rid = box.request()
    path = box.spool / f"{rid}.json"
    path.chmod(file_mode)
    box.spool.chmod(dir_mode)
    try:
        (entry,) = box.run()
        assert (entry.id, entry.result, entry.error) == (rid, "refused", error)
        box.unchanged()
    finally:
        box.spool.chmod(0o755)


def test_dashboard_http_spool_round_trip_writes_0640_and_applies_routing(
    tmp_path: Path, capsys
) -> None:
    from tests import test_dashboard_http

    site = tmp_path / "site"
    site.mkdir()
    snapshot = {**test_dashboard_http.SNAPSHOT, "routing_editor": {"version": None}}
    (site / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o750)
    state = tmp_path / "state"
    state.mkdir()
    db = Db(state / "orch.db").path
    orch = _orch_yml(tmp_path, spool)

    fake_github = test_dashboard_http.FakeGitHub()
    github_thread = threading.Thread(target=fake_github.serve_forever, daemon=True)
    github_thread.start()
    server = None
    server_thread = None
    try:
        srv = test_dashboard_http.server_module
        actions = srv.ActionsConfig(
            client_id="Ov23liTESTCLIENT",
            approver="maxharris1",
            clients=frozenset([srv.ipaddress.IPv4Address("127.0.0.1")]),
            api_base=fake_github.base,
            web_base=fake_github.base,
            settings_spool=spool,
        )
        server = srv.make_server("127.0.0.1", 0, site, actions)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        client = test_dashboard_http.Client(server.server_address[1])
        assert client.sign_in(fake_github, test_dashboard_http.MAX_TOKEN) == "signed-in"
        status, answer = client.post(
            "/api/settings",
            {"target": "routing", "op": "save", "expect": None, "value": ROUTING_SPLIT},
        )
        assert status == 202 and set(answer) == {"id"}
        rid = answer["id"]
        spooled = spool / f"{rid}.json"
        assert spooled.stat().st_mode & 0o777 == 0o640

        code = settings_apply.main(
            ["apply", "--state", str(state), "--orch", str(orch)],
            environ={"HOME": str(tmp_path)},
            clock=lambda: NOW,
        )
        out = capsys.readouterr()
        assert code == 0, out.err

        audit = [
            json.loads(line)
            for line in (state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8").splitlines()
        ]
        assert len(audit) == 1
        assert (
            audit[0]["id"],
            audit[0]["target"],
            audit[0]["field"],
            audit[0]["result"],
            audit[0]["previous"],
            audit[0]["new"],
            audit[0]["error"],
        ) == (rid, "routing", "save", "applied", "defaults", "v1", None)
        assert _routing_audit(db) == [
            (1, NOW, "maxharris1", "save", rid, "applied", None, "defaults", CANONICAL_ROUTING_SPLIT)
        ]
        config = role_router.central_routing()
        assert config is not None
        assert _routing_live(db) == routing_settings.parse_override(ROUTING_SPLIT, config).table(
            version=1
        )
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=5)
        fake_github.shutdown()
        fake_github.server_close()
        github_thread.join(timeout=5)
        spool.chmod(0o755)


def _make_stub(bin_dir: Path, name: str, script: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize("failure", ["head-empty", "head-partial", "base64", "tr", "stat-file"])
def test_ssh_spool_post_open_read_and_stat_failures_raise_spool_error_then_apply(
    tmp_path: Path, failure: str
) -> None:
    box = Box(tmp_path)
    rid = box.request()
    fake_bin = tmp_path / "fake-bin"
    if failure == "head-empty":
        _make_stub(
            fake_bin,
            "head",
            "#!/bin/sh\necho 'head: error reading standard input: Input/output error' >&2\nexit 1\n",
        )
    elif failure == "head-partial":
        _make_stub(
            fake_bin,
            "head",
            "#!/bin/sh\nprintf '{\"id\":'\necho 'head: error reading standard input: Input/output error' >&2\nexit 1\n",
        )
    elif failure == "base64":
        _make_stub(fake_bin, "base64", "#!/bin/sh\necho 'base64: read error' >&2\nexit 1\n")
    elif failure == "tr":
        _make_stub(fake_bin, "tr", "#!/bin/sh\necho 'tr: write error' >&2\nexit 1\n")
    elif failure == "stat-file":
        real_stat = shutil.which("stat")
        assert real_stat is not None
        _make_stub(
            fake_bin,
            "stat",
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            "    'F '*) echo 'stat: cannot statx: Input/output error' >&2; exit 1 ;;\n"
            "  esac\n"
            "done\n"
            f'exec {real_stat} "$@"\n',
        )

    failing_env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}

    def failing_runner(argv, **kwargs):
        return subprocess.run(
            ["sh", "-c", argv[-1]], capture_output=True, text=True, check=False, env=failing_env
        )

    def healthy_runner(argv, **kwargs):
        return subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)

    with pytest.raises(settings_apply.SpoolError) as caught:
        run_pass(box.applier, SshSpool("pc", str(box.spool), runner=failing_runner), OWNER)
    assert "exit 4" in str(caught.value)
    assert not (box.state / settings_apply.AUDIT_NAME).exists()
    box.unchanged()

    (entry,) = run_pass(box.applier, SshSpool("pc", str(box.spool), runner=healthy_runner), OWNER)
    assert (entry.id, entry.result) == (rid, "pending")


@_SKIP_ROOT
def test_unreadable_non_request_files_do_not_block_local_or_ssh_spool(tmp_path: Path) -> None:
    box = Box(tmp_path)
    rid = box.request()
    decoy_names = [
        "notes.json",
        f"{'a' * 15}.json",
        f"{'a' * 65}.json",
        "has.dot.1234567890.json",
        f"\u00e9{'a' * 15}.json",
    ]
    decoys: list[Path] = []
    for name in decoy_names:
        path = box.spool / name
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o000)
        decoys.append(path)

    def runner(argv, **kwargs):
        return subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)

    try:
        assert [item.name for item in LocalSpool(box.spool).read().files] == [f"{rid}.json"]
        assert [item.name for item in SshSpool("pc", str(box.spool), runner=runner).read().files] == [
            f"{rid}.json"
        ]
        (entry,) = run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
        assert (entry.id, entry.result) == (rid, "pending")
    finally:
        for path in decoys:
            path.chmod(0o640)


def test_ssh_spool_large_request_completes_without_deadlock_and_is_refused_too_large(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path)
    rid = "large-request-000001"
    path = box.spool / f"{rid}.json"
    path.write_bytes(b'{"id":"' + rid.encode() + b'","pad":"' + b"x" * (5 * settings_apply.MAX_REQUEST_BYTES) + b'"}')
    path.chmod(0o640)

    def runner(argv, **kwargs):
        return subprocess.run(
            ["sh", "-c", argv[-1]], capture_output=True, text=True, check=False, timeout=5
        )

    listing = SshSpool("pc", str(box.spool), runner=runner).read()
    assert [item.name for item in listing.files] == [f"{rid}.json"]
    assert len(listing.files[0].body) == settings_apply.MAX_REQUEST_BYTES + 1

    (entry,) = run_pass(box.applier, SshSpool("pc", str(box.spool), runner=runner), OWNER)
    assert (entry.id, entry.result, entry.error) == (rid, "refused", "too-large")
    box.unchanged()


def _box_only_machines(tmp_path: Path) -> Path:
    path = tmp_path / "machines-box-only.yml"
    path.write_text(
        "orch_host: box\ndevices:\n  - name: box\n    local: true\n    slot_max: 3\n    harnesses: {}\n",
        encoding="utf-8",
    )
    return path


def _health_raw_bytes(db: Path) -> bytes:
    path = health.health_path(db)
    wal = Path(f"{path}-wal")
    return path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")


def test_two_failed_passes_in_a_row_put_settings_apply_down_until_one_passes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        health,
        "box_storage",
        functools.partial(
            health.box_storage,
            statvfs=lambda _path: SimpleNamespace(
                f_blocks=1000, f_bfree=700, f_bavail=700, f_frsize=4096, f_files=1000, f_ffree=900
            ),
        ),
    )
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_only_machines(tmp_path)
    machines_config, _ = load_machines_yml(machines_path)
    spool = tmp_path / "absent-spool"
    orch_path = _orch_yml(tmp_path, spool)
    orch_config, _ = load_orch_yml(orch_path, allow_placeholders=True)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    environ = {"HOME": str(tmp_path), "ORCH_DB": str(db)}
    clock = [NOW]

    health.HealthStore(db, devices={"box"}, clock=lambda: clock[0]).beat(
        "poller", "box", pid=101, version="unknown"
    )

    def run_apply() -> int:
        return settings_apply.main(
            [
                "apply",
                "--state",
                str(state),
                "--orch",
                str(orch_path),
                "--machines",
                str(machines_path),
                "--config",
                str(config_dir),
            ],
            environ=environ,
            clock=lambda: clock[0],
        )

    def run_health_cli() -> tuple[int, str]:
        out = io.StringIO()
        code = health.main(
            ["--db", str(db), "--orch", str(orch_path), "--machines", str(machines_path)],
            stdout=out,
            clock=lambda: clock[0],
        )
        return code, out.getvalue()

    def snap() -> dict:
        return collect_snapshot(
            db, tmp_path / "poller.log", now=clock[0], machines_path=machines_path, alive=None, orch=orch_config
        )

    assert run_apply() == 1
    capsys.readouterr()
    report = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
    assert report.down == ()
    assert not any(c.component == health.SETTINGS_APPLY for c in report.components)
    assert run_health_cli()[0] == 0

    clock[0] = NOW + 10
    assert run_apply() == 1
    capsys.readouterr()
    report = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
    assert [c.component for c in report.down] == [health.SETTINGS_APPLY]
    down = report.down[0]
    assert (down.device, down.configured) == ("box", True)
    assert down.reason.startswith("2 failed passes in a row: ")
    assert "spool unreadable" in down.reason

    snapshot = snap()
    broken = machine.broken_items(snapshot["health"])
    assert [(item["kind"], item["what"], item["device"]) for item in broken] == [
        ("down", "settings-apply", "box")
    ]
    needs = machine.needs_model(snapshot)
    assert any(
        fault.kind == "down"
        and any(label == "settings-apply on box" and "spool unreadable" in detail for label, detail in fault.facts)
        for fault in needs.faults
    )
    assert inbox.machine_down(snapshot) == 1
    assert mc_shell.pulse_model(snapshot).down == 1
    code, text = run_health_cli()
    assert code == 3
    assert "settings-apply @ box down" in text

    spool.mkdir()
    spool.chmod(0o750)
    clock[0] = NOW + 20
    assert run_apply() == 0
    capsys.readouterr()
    recovered = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
    assert recovered.down == ()
    assert not any(c.component == health.SETTINGS_APPLY for c in recovered.components)
    snapshot = snap()
    assert machine.broken_items(snapshot["health"]) == []
    assert machine.needs_model(snapshot).faults == ()
    assert inbox.machine_down(snapshot) == 0
    assert mc_shell.pulse_model(snapshot).down == 0
    assert run_health_cli()[0] == 0


def test_a_settings_apply_failure_stores_no_secret(tmp_path: Path, monkeypatch, capsys) -> None:
    box = Box(tmp_path)
    db = box.state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    orch_path = _orch_yml(tmp_path, box.spool)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    environ = {"HOME": str(tmp_path), "ORCH_DB": str(db)}
    allowed = re.compile(r"^[A-Za-z0-9 ._:/()=,;-]*$")
    dirty = f"secret={TOKEN} <script>[bracket]\n\t!@# " + "x" * 200

    def run_apply(now: float) -> int:
        return settings_apply.main(
            [
                "apply",
                "--state",
                str(box.state),
                "--orch",
                str(orch_path),
                "--machines",
                str(box.base),
                "--deploy",
                str(box.deploy),
                "--config",
                str(config_dir),
            ],
            environ=environ,
            clock=lambda: now,
        )

    def raise_os(*_args, **_kwargs):
        raise PermissionError(f"denied: {dirty}")

    monkeypatch.setattr(settings_apply, "run_pass", raise_os)
    assert run_apply(NOW) == 1
    capsys.readouterr()
    first = health.read_settings_apply(db)
    assert first is not None and first.status == "error" and first.failures == 1
    assert first.reason == "PermissionError"
    assert allowed.fullmatch(first.reason)
    assert len(first.reason) <= health.SETTINGS_APPLY_REASON_MAX
    assert TOKEN.encode() not in _health_raw_bytes(db)

    def raise_spool(*_args, **_kwargs):
        raise settings_apply.SpoolError(f"ssh failed: {dirty}")

    monkeypatch.setattr(settings_apply, "run_pass", raise_spool)
    assert run_apply(NOW + 10) == 1
    capsys.readouterr()
    second = health.read_settings_apply(db)
    assert second is not None and second.status == "error" and second.failures == 2
    assert TOKEN not in second.reason
    assert allowed.fullmatch(second.reason)
    assert len(second.reason) <= health.SETTINGS_APPLY_REASON_MAX
    assert TOKEN.encode() not in _health_raw_bytes(db)
    data = health.report_json(health.load_report(db, NOW + 10), NOW + 10)
    assert TOKEN not in json.dumps(data)
    comp = next(c for c in data["components"] if c["component"] == health.SETTINGS_APPLY)
    assert "[" not in comp["reason"] and "]" not in comp["reason"]

    def return_failed(*_args, **_kwargs):
        return [
            settings_apply.AuditEntry(
                "request-0001-abcdefghij",
                "maxharris1",
                "2026-11-17T10:00:00Z",
                heal.stamp(NOW + 20),
                "box",
                "slot_max",
                6,
                4,
                settings_apply.FAILED,
                error=f"restart failed: {dirty}",
            )
        ]

    monkeypatch.setattr(settings_apply, "run_pass", return_failed)
    assert run_apply(NOW + 20) == 1
    capsys.readouterr()
    third = health.read_settings_apply(db)
    assert third is not None and third.status == "error" and third.failures == 3
    assert TOKEN not in third.reason
    assert allowed.fullmatch(third.reason)
    assert len(third.reason) <= health.SETTINGS_APPLY_REASON_MAX
    assert TOKEN.encode() not in _health_raw_bytes(db)
    data = health.report_json(health.load_report(db, NOW + 20), NOW + 20)
    assert TOKEN not in json.dumps(data)
    comp = next(c for c in data["components"] if c["component"] == health.SETTINGS_APPLY)
    assert "[" not in comp["reason"] and "]" not in comp["reason"]


def test_a_held_lock_records_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    orch_path = _orch_yml(tmp_path, tmp_path / "missing-spool")
    with open(state / settings_apply.LOCK_NAME, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = settings_apply.main(
            ["apply", "--state", str(state), "--orch", str(orch_path)],
            environ={"HOME": str(tmp_path), "ORCH_DB": str(db)},
            clock=lambda: NOW,
        )
    assert code == 0
    assert health.read_settings_apply(db) is None


def test_refusals_count_as_ok_and_failed_or_unexpected_exceptions_count_as_error(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    box = Box(tmp_path)
    db = box.state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    orch_path = _orch_yml(tmp_path, box.spool)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "poller-autostart").touch()
    box.deploy.mkdir()
    failing_service = box.deploy / "poller-service.sh"
    failing_service.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    failing_service.chmod(0o755)
    environ = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "ORCH_DB": str(db)}

    def run_apply(now: float) -> int:
        return settings_apply.main(
            [
                "apply",
                "--state",
                str(box.state),
                "--orch",
                str(orch_path),
                "--machines",
                str(box.base),
                "--deploy",
                str(box.deploy),
                "--config",
                str(config_dir),
            ],
            environ=environ,
            clock=lambda: now,
        )

    box.request(actor="someone-else")
    assert run_apply(NOW) == 0
    capsys.readouterr()
    assert health.read_settings_apply(db) == health.SettingsApplyStatus("ok", NOW, 0, None, NOW, "")

    box.request()
    assert run_apply(NOW + 10) == 1
    capsys.readouterr()
    failed = health.read_settings_apply(db)
    assert failed is not None
    assert (failed.status, failed.at, failed.failures, failed.failing_since, failed.last_ok_at) == (
        "error", NOW + 10, 1, NOW + 10, NOW
    )
    assert failed.reason.startswith("1 request failed: ")
    assert "restart poller exited 1" in failed.reason

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(settings_apply, "run_pass", explode)
    with pytest.raises(RuntimeError, match="boom"):
        run_apply(NOW + 20)
    assert health.read_settings_apply(db) == health.SettingsApplyStatus(
        "error", NOW + 20, 2, NOW + 10, NOW, "RuntimeError"
    )


def _box_codex_machines(tmp_path: Path) -> Path:
    path = tmp_path / "machines-box-codex.yml"
    path.write_text(
        "orch_host: box\ndevices:\n  - name: box\n    local: true\n    slot_max: 3\n"
        "    harnesses:\n      codex: codex-bot\n",
        encoding="utf-8",
    )
    return path


def _safe_box_storage(monkeypatch) -> None:
    monkeypatch.setattr(
        health,
        "box_storage",
        functools.partial(
            health.box_storage,
            statvfs=lambda _path: SimpleNamespace(
                f_blocks=1000, f_bfree=700, f_bavail=700, f_frsize=4096, f_files=1000, f_ffree=900
            ),
        ),
    )


def test_scoped_health_forget_refuses_settings_apply_and_preserves_down_alert(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _safe_box_storage(monkeypatch)
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)
    machines_config, findings = load_machines_yml(machines_path)
    assert machines_config is not None
    assert not any(item.severity == "error" for item in findings), findings
    orch_path = _orch_yml(tmp_path, tmp_path / "absent-spool")
    orch_config, _ = load_orch_yml(orch_path, allow_placeholders=True)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    environ = {"HOME": str(tmp_path), "ORCH_DB": str(db)}
    clock = [NOW]

    writer = health.HealthStore(db, devices={"box"}, clock=lambda: clock[0])
    writer.beat("poller", "box", pid=101, version="unknown")
    writer.beat("waiter", "box", bot="codex-bot", pid=102, version="unknown")

    for offset in (0, 10):
        clock[0] = NOW + offset
        assert (
            settings_apply.main(
                [
                    "apply",
                    "--state",
                    str(state),
                    "--orch",
                    str(orch_path),
                    "--machines",
                    str(machines_path),
                    "--config",
                    str(config_dir),
                ],
                environ=environ,
                clock=lambda: clock[0],
            )
            == 1
        )
        capsys.readouterr()

    report = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
    assert [(c.component, c.device) for c in report.down] == [(health.SETTINGS_APPLY, "box")]

    for extra_args in (
        ["--device", "retired-box"],
        ["--device", "box"],
        ["--bot", "codex-bot"],
    ):
        assert health.main(["forget", "settings-apply", "--db", str(db), *extra_args]) == 2
        captured = capsys.readouterr()
        assert "settings-apply" in captured.err
        status = health.read_settings_apply(db)
        assert status is not None and status.status == "error" and status.failures == 2
        still_down = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
        assert [(c.component, c.device) for c in still_down.down] == [(health.SETTINGS_APPLY, "box")]

    assert health.main(["forget", "settings-apply", "--db", str(db)]) == 0
    capsys.readouterr()
    assert health.read_settings_apply(db) is None
    cleared = health.load_report(db, clock[0], machines=machines_config, orch=orch_config)
    assert cleared.down == ()


def test_settings_apply_without_heartbeats_never_fabricates_unrelated_down_alerts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _safe_box_storage(monkeypatch)
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)
    machines_config, findings = load_machines_yml(machines_path)
    assert machines_config is not None
    assert not any(item.severity == "error" for item in findings), findings
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o750)
    orch_path = _orch_yml(tmp_path, spool)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    environ = {"HOME": str(tmp_path), "ORCH_DB": str(db)}
    clock = [NOW]

    def run_health_json() -> tuple[int, dict]:
        out = io.StringIO()
        code = health.main(
            [
                "--db",
                str(db),
                "--orch",
                str(orch_path),
                "--machines",
                str(machines_path),
                "--json",
            ],
            stdout=out,
            clock=lambda: clock[0],
        )
        return code, json.loads(out.getvalue())

    def run_apply() -> int:
        code = settings_apply.main(
            [
                "apply",
                "--state",
                str(state),
                "--orch",
                str(orch_path),
                "--machines",
                str(machines_path),
                "--config",
                str(config_dir),
            ],
            environ=environ,
            clock=lambda: clock[0],
        )
        capsys.readouterr()
        return code

    code, data = run_health_json()
    assert (code, data["known"], data["components"]) == (0, False, [])

    assert run_apply() == 0
    code, data = run_health_json()
    assert (code, data["known"], data["components"]) == (0, False, [])
    assert health.read_heartbeats(db) is None

    spool.rmdir()
    clock[0] = NOW + 10
    assert run_apply() == 1
    code, data = run_health_json()
    assert (code, data["known"], data["components"]) == (0, False, [])
    assert health.read_heartbeats(db) is None

    clock[0] = NOW + 20
    assert run_apply() == 1
    code, data = run_health_json()
    assert code == 3
    assert data["known"] is False
    assert [(c["component"], c["state"]) for c in data["components"]] == [
        (health.SETTINGS_APPLY, health.DOWN)
    ]
    assert data["no_waiter"] == []

    spool.mkdir()
    spool.chmod(0o750)
    clock[0] = NOW + 30
    assert run_apply() == 0
    code, data = run_health_json()
    assert (code, data["known"], data["components"]) == (0, False, [])
    assert health.read_heartbeats(db) is None


def test_settings_only_down_report_preserves_heal_state_and_alerts_truthfully(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _safe_box_storage(monkeypatch)
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    assert not health.health_path(db).exists()

    machines_path = _box_codex_machines(tmp_path)
    machines_config, findings = load_machines_yml(machines_path)
    assert machines_config is not None
    assert not any(item.severity == "error" for item in findings), findings

    orch_path = _orch_yml(tmp_path, tmp_path / "absent-spool")
    orch_config, _ = load_orch_yml(orch_path, allow_placeholders=True)
    assert orch_config is not None
    assert orch_config.dashboard is not None
    unconfigured_orch = dataclasses.replace(
        orch_config, dashboard=dataclasses.replace(orch_config.dashboard, settings=None)
    )

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    environ = {"HOME": str(tmp_path), "ORCH_DB": str(db)}
    clock = [NOW]

    drain_file = heal.drain_path(state, "codex-bot")
    ack_file = heal.drain_ack_path(state, "codex-bot")
    drain_content = "target-sha-1234\n"
    ack_content = "target-sha-1234\n"
    drain_file.write_text(drain_content, encoding="utf-8")
    ack_file.write_text(ack_content, encoding="utf-8")

    tunnel_label = "tunnel @ box"
    alerted_reason = f"{health.PORT_HELD}: 443 on edge"
    heal.save_state(
        state / heal.STATE_NAME,
        {tunnel_label: heal.KeyState(alerted=alerted_reason)},
    )

    facts = heal.Facts(
        device="box",
        owned=frozenset({"waiter:codex-bot", "linear-webhook"}),
        held=frozenset(),
        listener_busy=False,
        db=db,
        account="codex-bot",
    )

    def fail_run(*_args, **_kwargs):
        raise AssertionError("self-heal runner must not be called on unknown heartbeat health")

    def fail_post(*_args, **_kwargs):
        raise AssertionError("self-heal poster must not be called on unknown heartbeat health")

    seeded_decision = heal.Decision(
        "waiter", "box", "codex-bot", "waiter:codex-bot", "drain", "draining", None, None, None
    )

    def run_apply() -> int:
        code = settings_apply.main(
            [
                "apply",
                "--state",
                str(state),
                "--orch",
                str(orch_path),
                "--machines",
                str(machines_path),
                "--config",
                str(config_dir),
            ],
            environ=environ,
            clock=lambda: clock[0],
        )
        capsys.readouterr()
        return code

    for pass_num, now in ((1, NOW), (2, NOW + 10)):
        clock[0] = now
        assert run_apply() == 1
        assert health.read_heartbeats(db) is None
        if pass_num == 1:
            heal.publish([seeded_decision], facts, now, lambda _line: None)
            assert health.read_heartbeats(db) is None

        report = health.load_report(db, now, machines=machines_config, orch=orch_config)
        report_data = health.report_json(report, now)
        assert report.known is False
        assert report_data["known"] is False

        actions = heal.heal(
            report_data,
            facts=facts,
            state_dir=state,
            deploy=tmp_path,
            webhook=heal.Webhook(),
            environ={},
            now=now,
            run=fail_run,
            post=fail_post,
        )
        assert actions == []
        assert drain_file.is_file() and drain_file.read_text(encoding="utf-8") == drain_content
        assert ack_file.is_file() and ack_file.read_text(encoding="utf-8") == ack_content
        saved = heal.load_state(state / heal.STATE_NAME, lambda _line: None)
        assert saved[tunnel_label].alerted == alerted_reason
        decisions = heal.read_decisions(db)
        assert decisions[("waiter", "box", "codex-bot")][:6] == (
            "waiter", "box", "codex-bot", "waiter:codex-bot", "drain", "draining"
        )

    assert [c.component for c in report.components] == [health.SETTINGS_APPLY]
    assert [c.component for c in report.down] == [health.SETTINGS_APPLY]

    out = io.StringIO()
    cli_code = health.main(
        ["--db", str(db), "--orch", str(orch_path), "--machines", str(machines_path)],
        stdout=out,
        clock=lambda: clock[0],
    )
    cli_text = out.getvalue()
    assert cli_code == 3
    assert "no heartbeats recorded yet" in cli_text
    assert "settings-apply @ box down" in cli_text

    snapshot = collect_snapshot(
        db, tmp_path / "poller.log", now=clock[0], machines_path=machines_path, alive=None, orch=orch_config
    )
    assert [(item["kind"], item["what"], item["device"]) for item in machine.broken_items(snapshot["health"])] == [
        ("down", "settings-apply", "box")
    ]
    fix_html = machine.needs_fixing(machine.needs_model(snapshot))
    assert '<span class="count bad">1</span>' in fix_html
    assert "settings-apply on box" in fix_html
    assert "spool unreadable" in fix_html
    assert '<p class="empty">Health is unknown.</p>' in fix_html
    assert inbox.machine_down(snapshot) == 1
    assert mc_shell.pulse_model(snapshot).down == 1
    box_card = machine.devices_model(snapshot).cards[0]
    assert box_card.comps == ()
    assert box_card.health_summary == "Checking service health…"
    comp_seg = next(seg for seg in mc_shell.status_segments(snapshot) if seg["key"] == "components")
    assert (comp_seg["text"], comp_seg["state"]) == ("components unknown", "bad")
    assert any(
        item["kind"] == "down" and item["component"] == "settings-apply @ box"
        for item in snapshot["attention"]["items"]
    )

    unconfigured_report = health.load_report(db, clock[0], machines=machines_config, orch=unconfigured_orch)
    assert unconfigured_report.known is False
    assert unconfigured_report.down == ()
    unconfigured_snap = collect_snapshot(
        db,
        tmp_path / "poller.log",
        now=clock[0],
        machines_path=machines_path,
        alive=None,
        orch=unconfigured_orch,
    )
    assert machine.broken_items(unconfigured_snap["health"]) == []
    assert inbox.machine_down(unconfigured_snap) is None
    assert mc_shell.pulse_model(unconfigured_snap).down is None
    unconfigured_fix = machine.needs_fixing(machine.needs_model(unconfigured_snap))
    assert '<p class="empty">Health is unknown.</p>' in unconfigured_fix
    assert "count bad" not in unconfigured_fix
    assert "settings-apply" not in unconfigured_fix
    unconfigured_seg = next(
        seg for seg in mc_shell.status_segments(unconfigured_snap) if seg["key"] == "components"
    )
    assert (unconfigured_seg["text"], unconfigured_seg["state"]) == ("components unknown", "muted")


class _FakeWatcherChild:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


class _FakeWatcherSpawn:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        finish: int | None = None,
    ) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.children: list[_FakeWatcherChild] = []
        self.error = error
        self.finish = finish

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.error is not None:
            raise self.error
        child = _FakeWatcherChild(self.finish)
        self.children.append(child)
        return child


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _write_spool_request(
    spool: Path, rid: str, body: dict[str, object], *, mode: int = 0o640
) -> Path:
    path = spool / f"{rid}.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    path.chmod(mode)
    return path


def _device_request_body(
    rid: str, *, device: str = "box", field: str = "slot_max", expect: int = 3, value: int = 5
) -> dict[str, object]:
    return {
        "id": rid,
        "actor": "maxharris1",
        "requested_at": "2026-11-17T10:00:00Z",
        "device": device,
        "field": field,
        "expect": expect,
        "value": value,
    }


def _mark_all_services_owned_and_held(config_dir: Path, state_dir: Path) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "poller-autostart").write_text("1\n", encoding="utf-8")
    (state_dir / "poller.stopped").write_text("1\n", encoding="utf-8")
    for bot in settings_apply.OWNING_BOTS:
        (config_dir / f"waiter-autostart-{bot}").write_text("1\n", encoding="utf-8")
        (state_dir / f"waiter-{bot}.stopped").write_text("1\n", encoding="utf-8")


def test_settings_watcher_constants_and_factory_selection(tmp_path: Path) -> None:
    assert settings_apply.LOCAL_WATCH_SECONDS == 3.0
    assert settings_apply.SSH_WATCH_SECONDS == 10.0

    db = tmp_path / "orch.db"
    state = tmp_path / "state"
    state.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o750)
    logs: list[str] = []

    assert (
        settings_apply.settings_watcher_for(
            None,
            PushConfig(),
            db=db,
            state_dir=state,
            environ={"HOME": str(tmp_path)},
            log=logs.append,
        )
        is None
    )

    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    local_spawn = _FakeWatcherSpawn(finish=0)
    local_watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        state_dir=state,
        environ={"HOME": str(tmp_path)},
        spawn=local_spawn,
        log=logs.append,
    )
    assert local_watcher is not None
    assert local_watcher.interval == 3.0
    assert local_watcher.has_work is not None

    local_watcher.tick()
    assert local_spawn.calls == []

    rid_done = "audited-request-0001"
    _write_spool_request(spool, rid_done, _device_request_body(rid_done))
    settings_apply.append_audit(
        state / settings_apply.AUDIT_NAME,
        settings_apply.AuditEntry(
            rid_done, "maxharris1", "2026-11-17T10:00:00Z", "2026-11-17T10:00:01Z",
            "box", "slot_max", 3, 5, settings_apply.APPLIED,
        ),
    )
    local_watcher.tick()
    assert local_spawn.calls == []

    rid_new = "pending-request-0002"
    _write_spool_request(spool, rid_new, _device_request_body(rid_new))
    local_watcher.tick()
    assert len(local_spawn.calls) == 1

    ssh_spawn = _FakeWatcherSpawn(finish=0)
    ssh_watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="ssh", host="pc-wsl-cursor-bot", remote_dir="factory-dashboard"),
        db=db,
        state_dir=state,
        environ={"HOME": str(tmp_path)},
        spawn=ssh_spawn,
        log=logs.append,
    )
    assert ssh_watcher is not None
    assert ssh_watcher.interval == 10.0
    assert ssh_watcher.has_work is None
    ssh_watcher.tick()
    assert len(ssh_spawn.calls) == 1
    assert logs == []


def test_settings_watcher_local_probe_skips_broker_and_handles_edge_cases(tmp_path: Path) -> None:
    box = Box(tmp_path)
    audit = box.state / settings_apply.AUDIT_NAME
    spool = box.spool

    def make_watcher(spool_path: Path) -> tuple[settings_apply.SettingsWatcher, _FakeWatcherSpawn]:
        spawn = _FakeWatcherSpawn(finish=0)
        cfg = SettingsConfig(spool=str(spool_path), spool_owner=OWNER, approver="maxharris1")
        watcher = settings_apply.settings_watcher_for(
            cfg,
            PushConfig(transport="none"),
            db=tmp_path / "orch.db",
            state_dir=box.state,
            environ={"HOME": str(tmp_path)},
            spawn=spawn,
            log=lambda _line: None,
        )
        assert watcher is not None
        return watcher, spawn

    rid_broker = "broker-signin-000001"
    _write_spool_request(
        spool,
        rid_broker,
        {
            "id": rid_broker,
            "actor": "maxharris1",
            "requested_at": "2026-11-17T10:00:00Z",
            "target": "account",
            "op": "signin",
            "account": "claude-b",
            "device": "box",
        },
    )
    watcher, spawn = make_watcher(spool)
    watcher.tick()
    assert spawn.calls == []

    rid_real = "device-setting-00001"
    real_path = _write_spool_request(spool, rid_real, _device_request_body(rid_real))
    watcher.tick()
    assert len(spawn.calls) == 1
    real_path.unlink()
    (spool / f"{rid_broker}.json").unlink()

    missing_watcher, missing_spawn = make_watcher(tmp_path / "missing-spool")
    missing_watcher.tick()
    assert len(missing_spawn.calls) == 1

    try:
        spool.chmod(0o000)
        unreadable_dir_watcher, unreadable_dir_spawn = make_watcher(spool)
        unreadable_dir_watcher.tick()
        assert len(unreadable_dir_spawn.calls) == 1
    finally:
        spool.chmod(0o750)

    rid_unreadable = "unreadable-req-00001"
    unreadable_file = _write_spool_request(
        spool, rid_unreadable, _device_request_body(rid_unreadable), mode=0o000
    )
    try:
        unreadable_file_watcher, unreadable_file_spawn = make_watcher(spool)
        unreadable_file_watcher.tick()
        assert len(unreadable_file_spawn.calls) == 1
    finally:
        unreadable_file.chmod(0o640)
        unreadable_file.unlink()

    rid_for_audit = "audit-err-request-01"
    audit_req_path = _write_spool_request(spool, rid_for_audit, _device_request_body(rid_for_audit))
    audit.write_text("", encoding="utf-8")
    try:
        audit.chmod(0o000)
        bad_audit_watcher, bad_audit_spawn = make_watcher(spool)
        bad_audit_watcher.tick()
        assert len(bad_audit_spawn.calls) == 1
    finally:
        audit.chmod(0o640)
        audit.unlink()
        audit_req_path.unlink()

    spool_symlink = tmp_path / "spool-symlink"
    spool_symlink.symlink_to(spool)
    symlink_spool_watcher, symlink_spool_spawn = make_watcher(spool_symlink)
    symlink_spool_watcher.tick()
    assert symlink_spool_spawn.calls == []

    spool_file = tmp_path / "spool-as-file"
    spool_file.write_text("not a dir", encoding="utf-8")
    file_spool_watcher, file_spool_spawn = make_watcher(spool_file)
    file_spool_watcher.tick()
    assert file_spool_spawn.calls == []

    target_file = tmp_path / "outside.json"
    target_file.write_text("{}", encoding="utf-8")
    rid_link = "symlink-entry-000001"
    (spool / f"{rid_link}.json").symlink_to(target_file)
    link_watcher, link_spawn = make_watcher(spool)
    link_watcher.tick()
    assert len(link_spawn.calls) == 1

    entries = run_pass(box.applier, LocalSpool(spool), OWNER)
    assert [(e.id, e.result, e.error) for e in entries] == [
        (rid_link, settings_apply.REFUSED, "not-a-regular-file")
    ]
    link_watcher.tick()
    assert len(link_spawn.calls) == 1


def test_settings_watcher_child_env_isolates_secrets_and_propagates_cli_flags(
    tmp_path: Path,
) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    _write_spool_request(spool, "secret-check-0000001", _device_request_body("secret-check-0000001"))
    db = tmp_path / "custom" / "orch.db"
    orch_path = tmp_path / "custom" / "orch.yml"
    machines_path = tmp_path / "custom" / "machines.yml"
    state_dir = tmp_path / "custom" / "state"
    env_state = tmp_path / "env-state"
    home_dir = tmp_path / "home"
    secrets = {
        "GH_TOKEN": TOKEN,
        "GITHUB_TOKEN": "gho_FAKEtokenFAKEtokenFAKEtokenFAKE5678",
        "FACTORY_WEBHOOK_URL": f"https://hooks.example.test/{WEBHOOK}",
        "FACTORY_WEBHOOK_SECRET": WEBHOOK,
        "LINEAR_API_KEY": "lin_api_FAKEKEYFAKEKEYFAKEKEY123456",
        "ANTHROPIC_API_KEY": "sk-ant-FAKEKEYFAKEKEYFAKEKEY123456",
    }
    environ = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home_dir),
        "USER": OWNER,
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "ORCH_STATE_DIR": str(env_state),
        "ORCH_DB": str(tmp_path / "stale-orch.db"),
        "PYTHONPATH": "/should/not/leak",
        **secrets,
    }
    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    spawn = _FakeWatcherSpawn(finish=0)
    logs: list[str] = []
    watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        orch=orch_path,
        machines=machines_path,
        state_dir=state_dir,
        environ=environ,
        spawn=spawn,
        log=logs.append,
    )
    assert watcher is not None
    assert watcher.argv == [
        sys.executable,
        str(ROOT / "bin" / "orch"),
        "settings",
        "apply",
        "--state",
        str(state_dir),
        "--orch",
        str(orch_path),
        "--machines",
        str(machines_path),
        "--exit-skipped",
    ]
    assert set(watcher.env) <= set(dashboard_push.CHILD_ENV) | {"PYTHONUNBUFFERED"}
    assert watcher.env == {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home_dir),
        "USER": OWNER,
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "ORCH_STATE_DIR": str(env_state),
        "ORCH_DB": str(db),
        "PYTHONUNBUFFERED": "1",
    }
    for key, value in secrets.items():
        assert key not in watcher.env
        assert value not in repr(watcher.env)
    assert "PYTHONPATH" not in watcher.env

    from_env_state = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        environ=environ,
        spawn=spawn,
        log=logs.append,
    )
    assert from_env_state is not None
    assert from_env_state.argv == [
        sys.executable,
        str(ROOT / "bin" / "orch"),
        "settings",
        "apply",
        "--state",
        str(env_state),
        "--exit-skipped",
    ]

    from_home = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        environ={"HOME": str(home_dir)},
        spawn=spawn,
        log=logs.append,
    )
    assert from_home is not None
    assert from_home.argv == [
        sys.executable,
        str(ROOT / "bin" / "orch"),
        "settings",
        "apply",
        "--state",
        str(home_dir / ".local/state/factory"),
        "--exit-skipped",
    ]

    error_spawn = _FakeWatcherSpawn(error=OSError(f"exec failed with {TOKEN} and {secrets['FACTORY_WEBHOOK_URL']}"))
    err_logs: list[str] = []
    err_watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        state_dir=state_dir,
        environ=environ,
        spawn=error_spawn,
        log=err_logs.append,
    )
    assert err_watcher is not None
    err_watcher.tick()
    assert len(err_logs) == 1
    assert TOKEN not in err_logs[0]
    assert WEBHOOK not in err_logs[0]


def test_settings_watcher_single_in_flight_and_spawn_kwargs() -> None:
    pending = [True]
    spawn = _FakeWatcherSpawn()
    clock = _FakeClock()
    logs: list[str] = []
    watcher = settings_apply.SettingsWatcher(
        ["orch", "settings", "apply"],
        {"ORCH_DB": "/tmp/orch.db"},
        3.0,
        has_work=lambda: pending[0],
        spawn=spawn,
        clock=clock,
        log=logs.append,
    )

    watcher.tick()
    assert len(spawn.calls) == 1
    argv, kwargs = spawn.calls[0]
    assert argv == ["orch", "settings", "apply"]
    assert kwargs["env"] == {"ORCH_DB": "/tmp/orch.db"}
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True
    assert kwargs["start_new_session"] is True
    assert kwargs["shell"] is False

    clock.now += 3.0
    watcher.tick()
    clock.now += 3.0
    watcher.tick()
    assert len(spawn.calls) == 1

    spawn.children[0].returncode = 0
    clock.now += 3.0
    watcher.tick()
    assert len(spawn.calls) == 2

    pending[0] = False
    spawn.children[1].returncode = 0
    clock.now += 3.0
    watcher.tick()
    assert len(spawn.calls) == 2
    clock.now += 3.0
    watcher.tick()
    assert len(spawn.calls) == 2
    assert logs == []


def test_settings_watcher_lifecycle_stop_while_probing_does_not_deadlock() -> None:
    entered = threading.Event()
    release = threading.Event()
    spawn = _FakeWatcherSpawn(finish=0)

    def blocking_probe() -> bool:
        entered.set()
        release.wait(timeout=5.0)
        return True

    watcher = settings_apply.SettingsWatcher(
        ["orch", "settings", "apply"],
        {},
        0.05,
        has_work=blocking_probe,
        spawn=spawn,
        log=lambda _line: None,
    )
    assert watcher.watching is False
    watcher.start()
    watcher.start()
    assert watcher.watching is True
    assert entered.wait(timeout=5.0)

    stopper = threading.Thread(target=watcher.stop)
    stopper.start()
    time.sleep(0.05)
    release.set()
    stopper.join(timeout=5.0)
    assert not stopper.is_alive()
    assert watcher.watching is False
    watcher.stop()
    assert spawn.calls == []


def _record_real_popen() -> tuple[list[subprocess.Popen], settings_apply.dashboard_push.Spawn]:
    spawned: list[subprocess.Popen] = []

    def spawn(*args, **kwargs):
        child = subprocess.Popen(*args, **kwargs)
        spawned.append(child)
        return child

    return spawned, spawn


def test_settings_watcher_detached_real_subprocess_survives_stop_with_unblocked_sigterm(
    tmp_path: Path,
) -> None:
    ready_file = tmp_path / "child-ready.json"
    release_file = tmp_path / "release"
    leaked_fd = os.open(tmp_path / "parent-lock", os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(leaked_fd, True)
    script = (
        "import json, os, signal, time\n"
        "from pathlib import Path\n"
        f"ready = Path({str(ready_file)!r})\n"
        f"release = Path({str(release_file)!r})\n"
        "blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
        "try:\n"
        f"    os.fstat({leaked_fd})\n"
        "    inherited_fd = True\n"
        "except OSError:\n"
        "    inherited_fd = False\n"
        "info = {'pid': os.getpid(), 'sid': os.getsid(os.getpid()), "
        "'sigterm_blocked': int(signal.SIGTERM) in blocked, 'inherited_fd': inherited_fd}\n"
        "ready.write_text(json.dumps(info), encoding='utf-8')\n"
        "deadline = time.monotonic() + 15.0\n"
        "while not release.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
    )
    spawned_flag = [False]

    def once() -> bool:
        if spawned_flag[0]:
            return False
        spawned_flag[0] = True
        return True

    children, spawn = _record_real_popen()
    watcher = settings_apply.SettingsWatcher(
        [sys.executable, "-c", script],
        {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        0.05,
        has_work=once,
        spawn=spawn,
        log=lambda _line: None,
    )
    try:
        watcher.start()
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists(), "detached child did not report readiness"
        info = json.loads(ready_file.read_text(encoding="utf-8"))
        child_pid = info["pid"]
        assert info["sid"] == child_pid
        assert info["sigterm_blocked"] is False
        assert info["inherited_fd"] is False

        watcher.stop()
        assert watcher.watching is False
        os.kill(child_pid, 0)

        release_file.write_text("go\n", encoding="utf-8")
        assert len(children) == 1
        assert children[0].wait(timeout=10.0) == 0
    finally:
        os.close(leaked_fd)
        release_file.write_text("go\n", encoding="utf-8")
        if watcher.watching:
            watcher.stop()
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5.0)


def test_settings_watcher_orch_poll_wiring(tmp_path: Path, monkeypatch) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    orch_path = _orch_yml(tmp_path, spool)
    machines_path = _box_codex_machines(tmp_path)
    db = tmp_path / "orch.db"
    db.write_bytes(b"")

    def run_poll(*flags: str) -> tuple[list[str], list[settings_apply.SettingsWatcher]]:
        events: list[str] = []
        started: list[settings_apply.SettingsWatcher] = []

        class FakeLoop:
            def __init__(self, dispatcher, source, **_kwargs) -> None:
                pass

            def cycle_state(self):
                return None, None

            def run(self, **_kwargs) -> None:
                events.append("run")

        class FakeBeats:
            def start(self):
                return self

            def stop(self) -> None:
                pass

        monkeypatch.delenv("ORCH_DB", raising=False)
        monkeypatch.setattr(cli.signal, "signal", lambda *_args: None)
        monkeypatch.setattr(poll_command, "_runtime", lambda *_a, **_kw: (object(), object()))
        monkeypatch.setattr(poll_command, "PollLoop", FakeLoop)
        monkeypatch.setattr(poll_command.health, "poller_beats", lambda *_a, **_kw: FakeBeats())
        monkeypatch.setattr(poll_command, "_migrate_usage", lambda _path: False)
        monkeypatch.setattr(
            settings_apply.SettingsWatcher,
            "start",
            lambda self: (started.append(self), events.append("start")),
        )
        monkeypatch.setattr(
            settings_apply.SettingsWatcher,
            "stop",
            lambda self: events.append("stop"),
        )
        code = cli.main(
            [
                "poll",
                "--db",
                str(db),
                "--orch",
                str(orch_path),
                "--machines",
                str(machines_path),
                "--pidfile",
                str(tmp_path / "poller.pid"),
                *flags,
            ]
        )
        assert code == 0
        return events, started

    events, started = run_poll()
    assert events == ["start", "run", "stop"]
    assert len(started) == 1
    assert "--orch" in started[0].argv and str(orch_path) in started[0].argv
    assert "--machines" in started[0].argv and str(machines_path) in started[0].argv
    assert started[0].env["ORCH_DB"] == str(db)

    once_events, once_started = run_poll("--once")
    assert once_events == ["run"]
    assert once_started == []


def test_settings_watcher_respects_settings_apply_lock_integration(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    config_dir = tmp_path / ".config" / "factory"
    _mark_all_services_owned_and_held(config_dir, state)
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)
    original_machines = machines_path.read_text(encoding="utf-8")
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o750)
    orch_path = _orch_yml(tmp_path, spool)
    rid = "lock-test-request-01"
    _write_spool_request(spool, rid, _device_request_body(rid, expect=3, value=5))

    children, spawn = _record_real_popen()
    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        orch=orch_path,
        machines=machines_path,
        state_dir=state,
        environ={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        spawn=spawn,
        log=lambda _line: None,
    )
    assert watcher is not None

    with open(state / settings_apply.LOCK_NAME, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        watcher.tick()
        assert len(children) == 1
        assert children[0].wait(timeout=30.0) == settings_apply.EXIT_SKIPPED
        assert machines_path.read_text(encoding="utf-8") == original_machines
        assert not (state / settings_apply.AUDIT_NAME).exists()

    watcher.tick()
    assert len(children) == 2
    assert children[1].wait(timeout=30.0) == 0
    updated, _ = load_machines_yml(machines_path)
    assert updated is not None and updated.device("box").slot_max == 5
    audit_lines = (state / settings_apply.AUDIT_NAME).read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    entry = json.loads(audit_lines[0])
    assert (entry["id"], entry["result"], entry["new"]) == (rid, settings_apply.APPLIED, 5)


def test_settings_watcher_backoff_on_nonzero_and_spawn_error() -> None:
    spawn = _FakeWatcherSpawn()
    clock = _FakeClock(100.0)
    logs: list[str] = []
    watcher = settings_apply.SettingsWatcher(
        ["orch", "settings", "apply"],
        {},
        3.0,
        has_work=lambda: True,
        spawn=spawn,
        clock=clock,
        log=logs.append,
    )

    watcher.tick()
    assert len(spawn.calls) == 1
    spawn.children[0].returncode = 1

    clock.now = 103.0
    watcher.tick()
    assert len(spawn.calls) == 1
    assert len(logs) == 1 and "30s" in logs[0]

    clock.now = 132.9
    watcher.tick()
    assert len(spawn.calls) == 1

    clock.now = 133.0
    watcher.tick()
    assert len(spawn.calls) == 2
    spawn.children[1].returncode = 1

    clock.now = 136.0
    watcher.tick()
    assert len(spawn.calls) == 2
    assert len(logs) == 2 and "60s" in logs[1]

    clock.now = 195.9
    watcher.tick()
    assert len(spawn.calls) == 2

    clock.now = 196.0
    watcher.tick()
    assert len(spawn.calls) == 3
    spawn.children[2].returncode = 1

    clock.now = 199.0
    watcher.tick()
    assert len(spawn.calls) == 3
    assert len(logs) == 3 and "60s" in logs[2]

    clock.now = 258.9
    watcher.tick()
    assert len(spawn.calls) == 3
    clock.now = 259.0
    watcher.tick()
    assert len(spawn.calls) == 4

    err_clock = _FakeClock(500.0)
    err_logs: list[str] = []
    err_spawn = _FakeWatcherSpawn(error=OSError(f"cannot spawn using {TOKEN}"))
    err_watcher = settings_apply.SettingsWatcher(
        ["orch", "settings", "apply"],
        {},
        3.0,
        has_work=lambda: True,
        spawn=err_spawn,
        clock=err_clock,
        log=err_logs.append,
    )

    err_watcher.tick()
    assert len(err_spawn.calls) == 1
    assert len(err_logs) == 1 and TOKEN not in err_logs[0] and "30s" in err_logs[0]

    err_clock.now = 529.9
    err_watcher.tick()
    assert len(err_spawn.calls) == 1

    err_clock.now = 530.0
    err_watcher.tick()
    assert len(err_spawn.calls) == 2
    assert len(err_logs) == 2 and TOKEN not in err_logs[1] and "60s" in err_logs[1]

    err_clock.now = 589.9
    err_watcher.tick()
    assert len(err_spawn.calls) == 2

    err_clock.now = 590.0
    err_watcher.tick()
    assert len(err_spawn.calls) == 3


def test_settings_watcher_empty_spool_recovery_clears_health_down_integration(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)
    machines_config, _ = load_machines_yml(machines_path)
    spool = tmp_path / "spool"
    orch_path = _orch_yml(tmp_path, spool)
    orch_config, _ = load_orch_yml(orch_path, allow_placeholders=True)

    clock = _FakeClock(100.0)
    logs: list[str] = []
    children, spawn = _record_real_popen()
    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        orch=orch_path,
        machines=machines_path,
        state_dir=state,
        environ={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        spawn=spawn,
        clock=clock,
        log=logs.append,
    )
    assert watcher is not None

    watcher.tick()
    assert len(children) == 1
    assert children[0].wait(timeout=30.0) == 1

    clock.now = 103.0
    watcher.tick()
    assert len(children) == 1
    assert len(logs) == 1

    clock.now = 132.0
    watcher.tick()
    assert len(children) == 1

    clock.now = 133.0
    watcher.tick()
    assert len(children) == 2
    assert children[1].wait(timeout=30.0) == 1

    status = health.read_settings_apply(db)
    assert status is not None and status.status == "error" and status.failures == 2
    report = health.load_report(db, time.time(), machines=machines_config, orch=orch_config)
    assert [c.component for c in report.down] == [health.SETTINGS_APPLY]

    clock.now = 136.0
    watcher.tick()
    assert len(children) == 2
    assert len(logs) == 2

    spool.mkdir()
    spool.chmod(0o750)

    clock.now = 195.0
    watcher.tick()
    assert len(children) == 2

    clock.now = 196.0
    watcher.tick()
    assert len(children) == 3
    assert children[2].wait(timeout=30.0) == 0

    recovered = health.read_settings_apply(db)
    assert recovered is not None and recovered.status == "ok" and recovered.failures == 0

    clock.now = 199.0
    watcher.tick()
    assert len(children) == 3

    clock.now = 202.0
    watcher.tick()
    assert len(children) == 3


def _intake_paused(db: Path) -> bool:
    with closing(sqlite3.connect(db, timeout=30)) as connection:
        return intake_pause.read(connection) is not None


def test_settings_watcher_export_barrier_covers_detached_pass_and_retired_markers(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    config_dir = home / ".config" / "factory"
    config_dir.mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    source_db = state / "orch.db"
    export_db = tmp_path / "export-orch.db"
    SQLiteJobQueue(source_db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)

    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o750)
    rid_pause = "export-barrier-pause01"
    _write_spool_request(
        spool,
        rid_pause,
        {
            "id": rid_pause,
            "actor": "maxharris1",
            "requested_at": "2026-11-17T10:00:00Z",
            "target": "intake",
            "expect": False,
            "value": True,
        },
    )

    data = yaml.safe_load((ROOT / "orch.yml").read_text(encoding="utf-8"))
    data["dashboard"] = {
        "push": {"transport": "ssh", "host": "pc", "remote_dir": "dash"},
        "settings": {"spool": str(spool), "spool_owner": OWNER, "approver": "maxharris1"},
    }
    orch_path = tmp_path / "orch.yml"
    orch_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    started = tmp_path / "ssh-started"
    release = tmp_path / "ssh-release"
    ssh_stub = stub_bin / "ssh"
    ssh_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f": > {shlex.quote(str(started))}\n"
        f"while [ ! -e {shlex.quote(str(release))} ]; do\n"
        "    sleep 0.05\n"
        "done\n"
        'for last; do :; done\n'
        'exec sh -c "$last"\n',
        encoding="utf-8",
    )
    ssh_stub.chmod(0o755)

    stub_path = f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"
    environ = {"HOME": str(home), "PATH": stub_path}
    children, spawn = _record_real_popen()
    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="ssh", host="pc", remote_dir="dash"),
        db=source_db,
        orch=orch_path,
        machines=machines_path,
        state_dir=state,
        environ=environ,
        spawn=spawn,
        log=lambda _line: None,
    )
    assert watcher is not None

    wait_idle: subprocess.Popen[str] | None = None
    try:
        watcher.start()
        deadline = time.monotonic() + 15.0
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists(), "detached settings apply pass did not reach ssh stub"

        drain_file = state / "waiter-claude-bot.drain"
        drain_file.write_text("orch-move\n", encoding="utf-8")
        retired_file = config_dir / "orch-retired"
        retired_file.write_text("pc 2026-11-17T12:00:00Z\n", encoding="utf-8")

        watcher.stop()
        assert len(children) == 1
        assert children[0].poll() is None, "ordinary watcher stop must leave detached child alive"

        wait_idle = subprocess.Popen(
            ["bash", str(ROOT / "deploy" / "self-heal.sh"), "wait-idle"],
            env={
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "ORCH_STATE_DIR": str(state),
                "ORCH_HEAL_IDLE_WAIT": "15",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)
        assert wait_idle.poll() is None, "wait-idle must block until detached settings apply finishes"

        release.write_text("go\n", encoding="utf-8")
        assert children[0].wait(timeout=30.0) == 0
        assert wait_idle.wait(timeout=15.0) == 0
    finally:
        release.write_text("go\n", encoding="utf-8")
        if watcher.watching:
            watcher.stop()
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5.0)
        if wait_idle is not None and wait_idle.poll() is None:
            wait_idle.terminate()
            wait_idle.wait(timeout=5.0)

    clean_env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    backup = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin" / "orch"),
            "backup-db",
            "--db",
            str(source_db),
            "--backup",
            str(export_db),
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    assert _intake_paused(source_db) is True
    assert _intake_paused(export_db) is True
    audit_path = state / settings_apply.AUDIT_NAME
    audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert len(audit_lines) == 1
    assert audit_lines[0]["id"] == rid_pause
    assert audit_lines[0]["result"] == settings_apply.APPLIED

    health_before = health.read_settings_apply(source_db)
    assert health_before is not None and health_before.status == "ok"

    rid_resume = "export-barrier-resume2"
    _write_spool_request(
        spool,
        rid_resume,
        {
            "id": rid_resume,
            "actor": "maxharris1",
            "requested_at": "2026-11-17T10:05:00Z",
            "target": "intake",
            "expect": True,
            "value": False,
        },
    )
    cli_env = {"HOME": str(home), "PATH": stub_path, "ORCH_DB": str(source_db)}
    base_argv = [
        "apply",
        "--state",
        str(state),
        "--orch",
        str(orch_path),
        "--machines",
        str(machines_path),
    ]

    def assert_no_writes() -> None:
        assert _intake_paused(source_db) is True
        assert len(audit_path.read_text(encoding="utf-8").splitlines()) == 1
        assert health.read_settings_apply(source_db) == health_before

    unused_state = tmp_path / "retired-unused-state"
    assert (
        settings_apply.main(
            ["apply", "--state", str(unused_state), "--orch", str(orch_path)],
            environ=cli_env,
            clock=lambda: NOW + 10,
        )
        == 79
    )
    assert not unused_state.exists()
    assert settings_apply.main(base_argv, environ=cli_env, clock=lambda: NOW + 11) == 79
    assert (
        settings_apply.main([*base_argv, "--exit-skipped"], environ=cli_env, clock=lambda: NOW + 12)
        == 79
    )
    assert_no_writes()

    retired_file.unlink()
    assert settings_apply.main(base_argv, environ=cli_env, clock=lambda: NOW + 13) == 0
    assert (
        settings_apply.main([*base_argv, "--exit-skipped"], environ=cli_env, clock=lambda: NOW + 14)
        == 75
    )
    assert_no_writes()

    drain_file.unlink()
    with open(state / "self-heal-work.lock", "a") as work_lock:
        fcntl.flock(work_lock, fcntl.LOCK_EX)
        assert settings_apply.main(base_argv, environ=cli_env, clock=lambda: NOW + 15) == 0
        assert (
            settings_apply.main(
                [*base_argv, "--exit-skipped"], environ=cli_env, clock=lambda: NOW + 16
            )
            == 75
        )
        assert_no_writes()


def test_settings_watcher_recovery_preserved_across_lock_contention_integration(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    db = state / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW - 30)
    machines_path = _box_codex_machines(tmp_path)
    machines_config, _ = load_machines_yml(machines_path)
    spool = tmp_path / "spool"
    orch_path = _orch_yml(tmp_path, spool)
    orch_config, _ = load_orch_yml(orch_path, allow_placeholders=True)

    clock = _FakeClock(100.0)
    logs: list[str] = []
    children, spawn = _record_real_popen()
    cfg = SettingsConfig(spool=str(spool), spool_owner=OWNER, approver="maxharris1")
    watcher = settings_apply.settings_watcher_for(
        cfg,
        PushConfig(transport="none"),
        db=db,
        orch=orch_path,
        machines=machines_path,
        state_dir=state,
        environ={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        spawn=spawn,
        clock=clock,
        log=logs.append,
    )
    assert watcher is not None

    watcher.tick()
    assert len(children) == 1
    assert children[0].wait(timeout=30.0) == 1

    clock.now = 103.0
    watcher.tick()
    assert len(children) == 1
    assert len(logs) == 1

    clock.now = 133.0
    watcher.tick()
    assert len(children) == 2
    assert children[1].wait(timeout=30.0) == 1

    status = health.read_settings_apply(db)
    assert status is not None and status.status == "error" and status.failures == 2
    report = health.load_report(db, time.time(), machines=machines_config, orch=orch_config)
    assert [c.component for c in report.down] == [health.SETTINGS_APPLY]

    clock.now = 136.0
    watcher.tick()
    assert len(children) == 2
    assert len(logs) == 2

    spool.mkdir()
    spool.chmod(0o750)

    with open(state / settings_apply.LOCK_NAME, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        clock.now = 196.0
        watcher.tick()
        assert len(children) == 3
        assert children[2].wait(timeout=30.0) == 75
        still_down = health.read_settings_apply(db)
        assert still_down is not None and still_down.status == "error" and still_down.failures == 2

    clock.now = 199.0
    watcher.tick()
    assert len(children) == 4
    assert children[3].wait(timeout=30.0) == 0

    recovered = health.read_settings_apply(db)
    assert recovered is not None and recovered.status == "ok" and recovered.failures == 0
    recovered_report = health.load_report(
        db, time.time(), machines=machines_config, orch=orch_config
    )
    assert recovered_report.down == ()
    assert len(logs) == 2

    clock.now = 202.0
    watcher.tick()
    clock.now = 205.0
    watcher.tick()
    assert len(children) == 4


def test_settings_watcher_migration_blocked_and_skipped_exit_state_machine() -> None:
    pending = [False]
    blocked = [False]
    spawn = _FakeWatcherSpawn()
    clock = _FakeClock(100.0)
    logs: list[str] = []
    watcher = settings_apply.SettingsWatcher(
        ["orch", "settings", "apply", "--exit-skipped"],
        {},
        3.0,
        has_work=lambda: pending[0],
        blocked=lambda: blocked[0],
        spawn=spawn,
        clock=clock,
        log=logs.append,
    )

    pending[0] = True
    watcher.tick()
    assert len(spawn.calls) == 1
    spawn.children[0].returncode = 75
    pending[0] = False

    clock.now = 103.0
    watcher.tick()
    assert len(spawn.calls) == 1
    assert logs == []

    pending[0] = True
    clock.now = 106.0
    watcher.tick()
    assert len(spawn.calls) == 2
    spawn.children[1].returncode = 1
    pending[0] = False

    clock.now = 109.0
    watcher.tick()
    assert len(spawn.calls) == 2
    assert len(logs) == 1

    clock.now = 139.0
    watcher.tick()
    assert len(spawn.calls) == 3
    spawn.children[2].returncode = 75

    clock.now = 142.0
    watcher.tick()
    assert len(spawn.calls) == 4
    assert len(logs) == 1
    spawn.children[3].returncode = 79

    clock.now = 145.0
    watcher.tick()
    assert len(spawn.calls) == 4
    assert len(logs) == 1

    blocked[0] = True
    clock.now = 148.0
    watcher.tick()
    assert len(spawn.calls) == 4
    clock.now = 151.0
    watcher.tick()
    assert len(spawn.calls) == 4

    blocked[0] = False
    clock.now = 154.0
    watcher.tick()
    assert len(spawn.calls) == 5
    spawn.children[4].returncode = 0

    clock.now = 157.0
    watcher.tick()
    assert len(spawn.calls) == 5
    assert len(logs) == 1


def _linear_act_db(tmp_path: Path) -> Path:
    db = tmp_path / "orch.db"
    queue = make_db(db)
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "ENG-7", tracker="linear", state="waiting-max")
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = ? WHERE repo = 'owner/repo' AND ticket_id = 'ENG-7'",
            (LINEAR_UUID,),
        )
        connection.commit()
    return db


def _linear_act_box(tmp_path: Path, db: Path | None) -> Box:
    box = Box(tmp_path, db=db)

    @contextmanager
    def forbid_claims():
        raise AssertionError("linear-act requests must not take the claim lock")
        yield

    box.applier = dataclasses.replace(box.applier, claims=forbid_claims)
    return box


@pytest.fixture
def linear_spy(monkeypatch) -> list[str]:
    calls: list[str] = []

    def graphql(self, operation, *args, **kwargs):
        calls.append(operation)
        raise AssertionError("linear-act must not call Linear")

    def upload(self, *args, **kwargs):
        calls.append("upload")
        raise AssertionError("linear-act must not call Linear")

    monkeypatch.setattr(linear_upload.HttpLinear, "_graphql", graphql)
    monkeypatch.setattr(linear_upload.HttpLinear, "upload", upload)
    return calls


def test_the_linear_act_spy_sees_a_linear_call(linear_spy: list[str]) -> None:
    with pytest.raises(AssertionError):
        linear_upload.HttpLinear("key").comment("issue", "body")
    assert linear_spy == ["commentCreate"]


def test_the_seeded_linear_act_ticket_waits_on_a_question(tmp_path: Path) -> None:
    db = _linear_act_db(tmp_path)
    with closing(sqlite3.connect(db)) as connection:
        found = max_actions.ticket_wait(connection, "owner/repo", "ENG-7")
    assert found is not None and found.wait is not None
    assert (found.state, found.wait.why, found.wait.comment_id) == ("waiting-max", "question", LINEAR_UUID)
    assert "answer" in found.actions and "close" in found.actions and "retry" not in found.actions


@pytest.mark.parametrize(("overrides", "omit", "error"), [
    ({"extra": 1}, (), "bad-keys"),
    ({}, ("body",), "bad-keys"),
    ({"id": 7}, (), "bad-id"),
    ({"actor": None}, (), "bad-actor"),
    ({"requested_at": 1763373600}, (), "bad-requested_at"),
    ({"requested_at": "yesterday"}, (), "bad-requested_at"),
    ({"id": "request-9999-abcdefghij"}, (), "id-not-file-name"),
    ({"repo": "nope"}, (), "bad-repo"),
    ({"repo": None}, (), "bad-repo"),
    ({"ticket_id": "12"}, (), "bad-ticket_id"),
    ({"ticket_id": "eng-7"}, (), "bad-ticket_id"),
    ({"action": "dance"}, (), "bad-action"),
    ({"action": ["answer"]}, (), "bad-action"),
    ({"action": "ok"}, (), "bad-action"),
    ({"action": "change-criterion"}, (), "bad-action"),
    ({"expect_state": ""}, (), "bad-expect"),
    ({"expect_state": None}, (), "bad-expect"),
    ({"expect_why": "bored"}, (), "bad-expect"),
    ({"expect_comment_id": "q-42"}, (), "bad-expect"),
    ({"body": ""}, (), "bad-body"),
    ({"body": None}, (), "bad-body"),
    ({"body": ANSWER_BODY + "x" * linear_act.MAX_BODY}, (), "bad-body"),
    ({"body": "no header here"}, (), "bad-header"),
    ({"body": "<!-- orch:v1 kind=answers from=claude-bot role=builder -->\nx"}, (), "bad-header"),
    ({"body": "<!-- orch:v1 kind=answers from=approver role=builder -->\nx"}, (), "bad-header"),
    ({"body": "\n" + ANSWER_BODY}, (), "bad-header"),
])
def test_a_malformed_linear_act_request_is_refused_before_any_check(
    tmp_path: Path, linear_spy: list[str], overrides: dict, omit: tuple[str, ...], error: str
) -> None:
    box = _linear_act_box(tmp_path, _linear_act_db(tmp_path))
    rid = box.linear_act(omit=omit, **overrides)

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error, entry.target) == (rid, "refused", error, None)
    assert len(box.audit()) == 1
    assert linear_spy == []
    box.unchanged()


def test_a_well_formed_linear_act_request_parses(tmp_path: Path) -> None:
    box = Box(tmp_path)
    rid = box.linear_act(expect_comment_id=None)

    request = settings_apply.parse_request((box.spool / f"{rid}.json").read_bytes(), rid)

    assert request == linear_act.LinearActRequest(
        id=rid, actor="maxharris1", requested_at="2026-11-17T10:00:00Z", repo="owner/repo",
        ticket_id="ENG-7", action="answer", expect_state="waiting-max", expect_why="question",
        expect_comment_id=None, body=ANSWER_BODY,
    )


@pytest.mark.parametrize(("overrides", "error"), [
    ({"actor": "someone-else"}, "not-approver"),
    ({"actor": "maxharris1[bot]"}, "not-approver"),
    ({"ticket_id": "ENG-99"}, "not-tracked"),
    ({"expect_state": "building"}, "changed"),
    ({"expect_why": "stuck"}, "changed"),
    ({"expect_comment_id": OTHER_UUID}, "already-answered"),
    ({"expect_comment_id": None}, "already-answered"),
    ({"action": "retry"}, "not-applicable"),
])
def test_a_linear_act_request_that_no_longer_fits_the_ticket_is_refused(
    tmp_path: Path, linear_spy: list[str], overrides: dict, error: str
) -> None:
    box = _linear_act_box(tmp_path, _linear_act_db(tmp_path))
    rid = box.linear_act(**overrides)
    request = {"action": "answer", "expect_state": "waiting-max"} | overrides

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error, entry.target, entry.field, entry.previous, entry.new) == (
        rid, "refused", error, "linear-act", request["action"], request["expect_state"], None)
    assert linear_spy == []
    box.unchanged()


@pytest.mark.parametrize("missing", [False, True], ids=["no-db-configured", "db-path-missing"])
def test_a_linear_act_request_without_an_orch_db_is_refused(
    tmp_path: Path, linear_spy: list[str], missing: bool
) -> None:
    db = tmp_path / "missing.db" if missing else None
    box = _linear_act_box(tmp_path, db)
    box.linear_act()

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.target) == ("refused", "no-orch-db", "linear-act")
    assert not (tmp_path / "missing.db").exists()
    assert linear_spy == []


def test_a_linear_act_request_against_a_corrupt_orch_db_fails(tmp_path: Path, linear_spy: list[str]) -> None:
    db = tmp_path / "orch.db"
    db.write_bytes(b"not a database" * 100)
    box = _linear_act_box(tmp_path, db)
    box.linear_act()

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.target) == ("failed", "orch-db", "linear-act")
    assert linear_spy == []


def test_a_linear_act_request_that_passes_every_check_fails_with_no_linear_key(
    tmp_path: Path, linear_spy: list[str]
) -> None:
    db = _linear_act_db(tmp_path)
    before = db.read_bytes()
    box = _linear_act_box(tmp_path, db)
    rid = box.linear_act()

    (entry,) = box.run()

    assert box.audit() == [{
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": "answer",
        "previous": "waiting-max", "new": None, "result": "failed", "error": "no-linear-key",
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "linear-act", "account": None,
    }]
    assert settings_apply.describe(entry) == (
        f'settings: {rid} failed linear-act.answer "waiting-max" -> null (no-linear-key)')
    assert db.read_bytes() == before
    assert linear_spy == []
    box.unchanged()


def test_a_linear_act_close_also_reaches_no_linear_key(tmp_path: Path, linear_spy: list[str]) -> None:
    box = _linear_act_box(tmp_path, _linear_act_db(tmp_path))
    close = "<!-- orch:v1 kind=answers from=approver role=approver state=abandoned -->\nClosing."
    box.linear_act(action="close", body=close)

    (entry,) = box.run()

    assert (entry.result, entry.error, entry.field) == ("failed", "no-linear-key", "close")
    assert linear_spy == []


CLOSE_BODY = "<!-- orch:v1 kind=answers from=approver role=approver state=abandoned -->\nClosing."
ISSUE_FOUND = ok({"issue": {"id": "issue-uuid"}})
NO_MARKER = page([{"id": "lin-c-0", "body": "an unrelated comment"}])
CREATED = ok({"commentCreate": {"success": True, "comment": {"id": "lin-c-1"}}})
HTTP_502 = HTTPResult(502, "")


def _linear_box(tmp_path: Path, linear) -> tuple[Box, Path]:
    db = _linear_act_db(tmp_path)
    box = _linear_act_box(tmp_path, db)
    box.applier = dataclasses.replace(box.applier, linear=linear)
    return box, db


def _marked(body: str, rid: str) -> str:
    return body.rstrip("\n") + f"\n\n<!-- dashboard-act {rid} -->"


@pytest.mark.parametrize(("action", "body"), [("answer", ANSWER_BODY), ("close", CLOSE_BODY)],
                         ids=["answer", "close"])
def test_a_linear_act_request_that_passes_every_check_is_posted_once(
    tmp_path: Path, action: str, body: str
) -> None:
    post = Recorder(ISSUE_FOUND, NO_MARKER, CREATED)
    box, db = _linear_box(tmp_path, linear_upload.HttpLinear("key", post=post))
    before = db.read_bytes()
    rid = box.linear_act(action=action, body=body)

    (entry,) = box.run()

    queries = [json.loads(call[2]) for call in post.calls]
    assert len(queries) == 3
    assert "issue(" in queries[0]["query"] and queries[0]["variables"] == {"id": "ENG-7"}
    assert "comments(" in queries[1]["query"] and queries[1]["variables"]["id"] == "issue-uuid"
    assert "commentCreate(" in queries[2]["query"]
    assert queries[2]["variables"] == {"issueId": "issue-uuid", "body": _marked(body, rid)}
    assert box.audit() == [{
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
        "applied_at": heal.stamp(NOW), "device": None, "field": action,
        "previous": "waiting-max", "new": "lin-c-1", "result": "applied", "error": None,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": "linear-act", "account": None,
    }]
    assert settings_apply.describe(entry) == (
        f'settings: {rid} applied linear-act.{action} "waiting-max" -> "lin-c-1"')
    assert db.read_bytes() == before
    box.unchanged()


@pytest.mark.parametrize(("replies", "error"), [
    ([HTTP_502], "issue: HTTP 502"),
    ([ISSUE_FOUND, HTTP_502], "comments: HTTP 502"),
    ([ISSUE_FOUND, NO_MARKER, HTTP_502], "commentCreate: HTTP 502"),
    ([ISSUE_FOUND, NO_MARKER, ok({"commentCreate": {"success": False, "comment": None}})],
     "commentCreate: not created"),
])
def test_a_linear_error_fails_the_linear_act_request_naming_the_operation(
    tmp_path: Path, replies: list, error: str
) -> None:
    post = Recorder(*replies)
    box, _ = _linear_box(tmp_path, linear_upload.HttpLinear("key", post=post))
    rid = box.linear_act()

    (entry,) = box.run()

    assert (entry.id, entry.result, entry.error, entry.new) == (rid, "failed", error, None)
    assert len(post.calls) == len(replies)
    assert post.replies == []


def _linear_main(tmp_path: Path, monkeypatch, linear, environ: dict[str, str]):
    db = _linear_act_db(tmp_path)
    box = _linear_act_box(tmp_path, db)
    rid = box.linear_act()
    orch = _orch_yml(tmp_path, box.spool)
    data = yaml.safe_load(orch.read_text(encoding="utf-8"))
    data["linear"] = {"api_key_env": "TEST_LINEAR_KEY"}
    orch.write_text(yaml.safe_dump(data), encoding="utf-8")
    keys: list[str] = []

    def build(api_key: str, **kwargs):
        keys.append(api_key)
        return linear

    monkeypatch.setattr(linear_upload, "HttpLinear", build)
    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(orch), "--machines", str(box.base),
         "--deploy", str(box.deploy), "--config", str(tmp_path / "config")],
        environ={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "ORCH_DB": str(db), **environ},
        clock=lambda: NOW)
    return box, rid, db, code, keys


def test_main_builds_the_linear_client_from_api_key_env(tmp_path: Path, monkeypatch, capsys) -> None:
    fake = linear_upload.FakeLinear(issues={"ENG-7": "issue-uuid"})

    box, rid, _, code, seen = _linear_main(tmp_path, monkeypatch, fake, {"TEST_LINEAR_KEY": "lin_api_TEST"})

    assert code == 0, capsys.readouterr().err
    assert seen == ["lin_api_TEST"]
    (line,) = box.audit()
    assert (line["id"], line["result"], line["error"], line["new"]) == (rid, "applied", None, "comment-1")


def test_a_keyless_pass_leaves_a_configured_linear_act_for_a_keyed_pass(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    fake = linear_upload.FakeLinear(issues={"ENG-7": "issue-uuid"})

    box, rid, db, code, seen = _linear_main(tmp_path, monkeypatch, fake, {})

    assert code == 0, capsys.readouterr().err
    assert seen == []
    assert not (box.state / settings_apply.AUDIT_NAME).exists()
    assert (box.spool / f"{rid}.json").exists()
    assert f"settings: {rid} deferred linear-act (no-linear-key)" in capsys.readouterr().err
    status = health.read_settings_apply(db)
    assert status is not None and status.status == "ok"

    code = settings_apply.main(
        ["apply", "--state", str(box.state), "--orch", str(tmp_path / "orch.yml"),
         "--machines", str(box.base), "--deploy", str(box.deploy), "--config", str(tmp_path / "config")],
        environ={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "ORCH_DB": str(db),
                 "TEST_LINEAR_KEY": "lin_api_TEST"},
        clock=lambda: NOW)

    assert code == 0, capsys.readouterr().err
    assert seen == ["lin_api_TEST"]
    (line,) = box.audit()
    assert (line["id"], line["result"], line["error"], line["new"]) == (rid, "applied", None, "comment-1")
    assert fake.comments == {"issue-uuid": [("comment-1", _marked(ANSWER_BODY, rid))]}


@pytest.mark.parametrize(("environ", "expected"), [
    ({"LINEAR_API_KEY": "lin_api_TEST"}, True),
    ({}, False),
], ids=["key-set", "key-unset"])
def test_a_keyless_watcher_does_not_count_a_linear_act_as_work(
    tmp_path: Path, environ: dict[str, str], expected: bool
) -> None:
    box = _linear_act_box(tmp_path, _linear_act_db(tmp_path))
    box.linear_act()
    watcher = settings_apply.settings_watcher_for(
        SettingsConfig(spool=str(box.spool), spool_owner=OWNER, approver="maxharris1"),
        PushConfig(transport="none"),
        db=tmp_path / "orch.db",
        state_dir=box.state,
        environ={"HOME": str(tmp_path), **environ},
        spawn=_FakeWatcherSpawn(finish=0),
        log=lambda line: None,
        linear_key_env="LINEAR_API_KEY",
    )

    assert watcher is not None and watcher.has_work is not None
    assert watcher.has_work() is expected
    box.request()
    assert watcher.has_work() is True


def test_a_linear_error_through_main_exits_1_and_records_health(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    client = linear_upload.HttpLinear("key", post=Recorder(HTTP_502))

    _, _, db, code, _ = _linear_main(tmp_path, monkeypatch, client, {"TEST_LINEAR_KEY": "k"})

    assert code == 1, capsys.readouterr().err
    status = health.read_settings_apply(db)
    assert status is not None
    assert (status.status, status.reason) == ("error", "1 request failed: issue: HTTP 502")


def test_settings_watcher_forwards_only_the_linear_key(tmp_path: Path) -> None:
    secrets = {
        "GH_TOKEN": TOKEN,
        "FACTORY_WEBHOOK_SECRET": WEBHOOK,
        "LINEAR_API_KEY": "lin_api_FAKEKEYFAKEKEYFAKEKEY123456",
        "ANTHROPIC_API_KEY": "sk-ant-FAKEKEYFAKEKEYFAKEKEY123456",
    }
    watcher = settings_apply.settings_watcher_for(
        SettingsConfig(spool=str(tmp_path), spool_owner=OWNER, approver="maxharris1"),
        PushConfig(transport="none"),
        db=tmp_path / "orch.db",
        state_dir=tmp_path / "state",
        environ={"HOME": str(tmp_path), **secrets},
        spawn=_FakeWatcherSpawn(finish=0),
        log=lambda line: None,
        linear_key_env="LINEAR_API_KEY",
    )

    assert watcher is not None
    assert watcher.env["LINEAR_API_KEY"] == secrets["LINEAR_API_KEY"]
    assert set(watcher.env) & set(secrets) == {"LINEAR_API_KEY"}


def test_an_audited_linear_act_id_is_not_posted_again(tmp_path: Path) -> None:
    fake = linear_upload.FakeLinear(issues={"ENG-7": "issue-uuid"})
    box, _ = _linear_box(tmp_path, fake)
    rid = box.linear_act()

    box.run()

    assert box.run() == []
    assert fake.comments == {"issue-uuid": [("comment-1", _marked(ANSWER_BODY, rid))]}
    assert len(box.audit()) == 1


def test_a_linear_act_already_marked_on_linear_posts_nothing(tmp_path: Path) -> None:
    fake = linear_upload.FakeLinear(issues={"ENG-7": "issue-uuid"})
    box, _ = _linear_box(tmp_path, fake)
    rid = box.linear_act()
    fake.comments["issue-uuid"] = [("lin-c-0", _marked(ANSWER_BODY, rid))]
    before = {key: list(value) for key, value in fake.comments.items()}

    (entry,) = box.run()

    assert (entry.result, entry.new, entry.error) == ("applied", "lin-c-0", None)
    assert fake.comments == before


def test_a_linear_act_replay_after_a_crash_posts_nothing_more(tmp_path: Path, monkeypatch) -> None:
    fake = linear_upload.FakeLinear(issues={"ENG-7": "issue-uuid"})
    box, _ = _linear_box(tmp_path, fake)
    rid = box.linear_act()

    entry = _crash_then_replay(box, monkeypatch)

    assert (entry.result, entry.new, entry.error) == ("applied", "comment-1", None)
    assert fake.comments == {"issue-uuid": [("comment-1", _marked(ANSWER_BODY, rid))]}
    (line,) = box.audit()
    assert (line["result"], line["new"]) == ("applied", "comment-1")
