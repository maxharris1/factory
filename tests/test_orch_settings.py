"""Changing one orch.yml number from Mission Control (lib/orch_settings.py)."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lib import config_home, config_move, orch_settings, orch_yml, settings_apply
from lib.config_overlay import effective, overlay_path
from lib.dashboard import _settings_rows
from lib.orch_yml import EDITABLE, TERMINAL_ONLY, load_orch_yml
from tests.test_settings_apply import NOW, OWNER, Box

pytestmark = pytest.mark.usefixtures("local_overlay")

BASE = """\
# tracked by Git
poll_seconds: 30
driver: pull
trusted_logins:
  maxharris1: [claude-bot]
approver_logins: [maxharris1]
projects:
  - repo: owner/repo
    factory_ref: main
    intake:
      label: factory:ready
job_states:
  stale_minutes: 20
"""
OVERLAY = """\
# mine; every comment stays
driver: pull   # said twice on purpose

job_states:
  # slow box
  stale_minutes: 45  # was 20
  driver_wake_minutes: 15
"""


class Poller:
    """Stands in for the service: each start reports the settings it reads."""

    def __init__(self, box: OrchBox, *, dead: int = 0, code: int = 0):
        self.box, self.dead, self.code, self.starts = box, dead, code, 0

    def __call__(self, argv, env, log_path) -> int:
        self.starts += 1
        if self.starts > self.dead:
            orch_settings.record_loaded(self.box.db, orch_settings.fingerprint_of(self.box.orch), NOW + self.starts)
        return self.code


class OrchBox(Box):
    def __init__(self, tmp_path: Path, overlay: str | None = OVERLAY, **poller):
        super().__init__(tmp_path)
        self.orch = self.base.with_name("orch.yml")
        self.orch.write_text(BASE, encoding="utf-8")
        self.local = overlay_path(self.orch)
        if overlay is not None:
            self.local.write_bytes(overlay.encode())
        self.db = self.state / "orch.db"
        self.poller = Poller(self, **poller)
        orch_settings.record_loaded(self.db, orch_settings.fingerprint_of(self.orch), NOW)
        self.applier = dataclasses.replace(
            self.applier, orch=self.orch, db=self.db, run=self.poller, confirm_seconds=0.4)

    def ask(self, field="job_states.stale_minutes", expect=45, value=60, **extra) -> str:
        self.count += 1
        rid = f"request-{self.count:04d}-abcdefghij"
        body = {"id": rid, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z", "target": "orch",
                "field": field, "expect": expect, "value": value,
                "config": orch_settings.fingerprint_of(self.orch), **extra}
        path = self.spool / f"{rid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o644)
        return rid

    def backups(self) -> list[Path]:
        return sorted(self.local.parent.glob("orch.local.yml.bak-settings-*"))

    def untouched(self, overlay: str | None = OVERLAY) -> None:
        assert self.orch.read_text(encoding="utf-8") == BASE
        assert (self.local.read_bytes().decode() if self.local.exists() else None) == overlay
        assert self.backups() == []
        assert self.poller.starts == 0


def rows(box: OrchBox, loaded: str) -> list[dict]:
    return _settings_rows(box.applier.audit_path.read_text(encoding="utf-8").splitlines(), None, loaded)


# --- what may be edited ----------------------------------------------------------------------


def test_every_key_the_schema_knows_is_editable_or_terminal_only() -> None:
    known = {key for key in orch_yml._TOP_KEYS if key != "job_states"}
    known |= {f"job_states.{key}" for key in orch_yml._JOB_STATES_KEYS}
    assert not set(EDITABLE) & TERMINAL_ONLY
    assert set(EDITABLE) | TERMINAL_ONLY == known, "list a new orch.yml key in EDITABLE or TERMINAL_ONLY"
    assert set(orch_yml.TRUST_KEYS) <= TERMINAL_ONLY


def test_the_editable_list_is_exactly_these_six_numbers() -> None:
    assert set(EDITABLE) == {
        "poll_seconds", "job_timeout", "job_states.stale_minutes", "job_states.release_claimed_minutes",
        "job_states.unreachable_lost_minutes", "job_states.driver_wake_minutes"}
    assert tuple(EDITABLE["poll_seconds"].allowed) == orch_yml.POLL_SECONDS_ALLOWED


@pytest.mark.parametrize("field", list(EDITABLE))
def test_both_ends_of_every_range_load(tmp_path: Path, field: str) -> None:
    box = OrchBox(tmp_path)
    for value in (EDITABLE[field].allowed.start, EDITABLE[field].allowed[-1]):
        box.local.write_text(orch_settings.edit(OVERLAY, field, value), encoding="utf-8")
        config, findings = load_orch_yml(box.orch)
        assert config is not None, findings
        assert orch_settings.value_at(effective(box.orch), field) == value


@pytest.mark.parametrize("field", [
    *sorted(TERMINAL_ONLY), "job_states", "nonsense", "projects.0.repo", "dashboard.settings.approver",
    "job_states.nonsense", ""])
def test_any_other_field_is_refused(tmp_path: Path, field: str) -> None:
    box = OrchBox(tmp_path)
    box.ask(field=field, expect=None, value=30)
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "this field can only be changed in the terminal")
    box.untouched()


@pytest.mark.parametrize("change", [
    {"value": 0}, {"value": 1441}, {"value": True}, {"value": "60"}, {"value": 60.0}, {"value": None},
    {"value": [60]}, {"field": "poll_seconds", "expect": 30, "value": 45}])
def test_a_value_outside_the_range_is_refused(tmp_path: Path, change: dict) -> None:
    box = OrchBox(tmp_path)
    box.ask(**change)
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "bad-value")
    box.untouched()


@pytest.mark.parametrize("actor", ["someone-else", "claude-bot", "maxharris1[bot]"])
def test_only_the_approver_may_change_it(tmp_path: Path, actor: str) -> None:
    box = OrchBox(tmp_path)
    box.ask(actor=actor)
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "not-approver")
    box.untouched()


@pytest.mark.parametrize("extra", [{"op": "save"}, {"config": 5}])
def test_a_malformed_body_is_refused(tmp_path: Path, extra: dict) -> None:
    box = OrchBox(tmp_path)
    box.ask(**extra)
    (entry,) = box.run()
    assert entry.result == "refused" and entry.error in ("bad-keys", "bad-config")
    box.untouched()


# --- the edit --------------------------------------------------------------------------------


@pytest.mark.parametrize(("before", "field", "after"), [
    (None, "poll_seconds", "poll_seconds: 60\n"),
    ("", "job_states.stale_minutes", "job_states:\n  stale_minutes: 60\n"),
    ("# note\n", "job_states.stale_minutes", "# note\njob_states:\n  stale_minutes: 60\n"),
    ("driver: pull", "job_states.stale_minutes", "driver: pull\njob_states:\n  stale_minutes: 60\n"),
    (OVERLAY, "job_states.stale_minutes", OVERLAY.replace("45  #", "60  #")),
    (OVERLAY.replace("\n", "\r\n"), "job_states.stale_minutes",
     OVERLAY.replace("45  #", "60  #").replace("\n", "\r\n")),
    ("poll_seconds: 30 # quick\ndriver: pull\n", "poll_seconds", "poll_seconds: 60 # quick\ndriver: pull\n"),
    ("job_states:\n    # deep\n    driver_wake_minutes: 9\ndriver: pull\n", "job_states.stale_minutes",
     "job_states:\n    # deep\n    driver_wake_minutes: 9\n    stale_minutes: 60\ndriver: pull\n"),
])
def test_only_the_one_line_changes(tmp_path: Path, before: str | None, field: str, after: str) -> None:
    box = OrchBox(tmp_path, before)
    now = orch_settings.value_at(effective(box.orch), field)
    box.ask(field=field, expect=now, value=60)

    (entry,) = box.run()

    assert entry.result == "applied", entry
    assert box.local.read_bytes().decode() == after
    assert box.orch.read_text(encoding="utf-8") == BASE, "orch.yml is never written"
    assert [b.read_bytes().decode() for b in box.backups()] == ([] if before is None else [before])
    assert entry.backup == (None if before is None else box.backups()[0].name)


@pytest.mark.parametrize("overlay", [
    "job_states: {stale_minutes: 45}\n",
    "job_states: &a\n  stale_minutes: 45\n",
    "{job_states: {stale_minutes: 45}}\n"])
def test_an_overlay_that_cannot_be_edited_by_line_is_left_alone(tmp_path: Path, overlay: str) -> None:
    box = OrchBox(tmp_path, overlay)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "refused", entry
    box.untouched(overlay)


def test_an_edit_that_reaches_another_field_is_refused(tmp_path: Path, monkeypatch) -> None:
    box = OrchBox(tmp_path)
    monkeypatch.setattr(orch_settings, "edit", lambda text, field, value: text.replace("45", "60").replace("15", "16"))
    box.ask()
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "the edit changed more than that field")
    box.untouched()


def test_a_merged_result_the_loader_rejects_is_refused(tmp_path: Path) -> None:
    broken = OVERLAY + "no_such_key: 1\n"
    box = OrchBox(tmp_path, broken)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "refused" and entry.error.startswith("invalid after the edit: "), entry
    box.untouched(broken)


def test_overlays_switched_off_refuses(tmp_path: Path, monkeypatch) -> None:
    box = OrchBox(tmp_path)
    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", "1")
    box.ask(expect=20)
    (entry,) = box.run()
    assert entry.result == "refused" and "ORCH_NO_LOCAL_OVERLAY" in entry.error
    box.untouched()


# --- conflicts -------------------------------------------------------------------------------


def test_a_conflicting_edit_is_refused_and_names_both_values(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.ask()
    edited = OVERLAY.replace("45", "90")
    box.local.write_text(edited, encoding="utf-8")
    (entry,) = box.run()
    assert (entry.result, entry.previous) == ("refused", 90)
    assert entry.error == "changed: the page showed 45, it is now 90"
    box.untouched(edited)


def test_an_edit_of_another_field_since_the_page_loaded_is_refused(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.ask()
    edited = OVERLAY + "poll_seconds: 60\n"
    box.local.write_text(edited, encoding="utf-8")
    (entry,) = box.run()
    assert entry.error == "changed: other settings were edited since the page loaded; this one is still 45"
    box.untouched(edited)


def test_of_two_requests_from_one_page_only_the_first_lands(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.ask(value=60)
    box.ask(value=70)
    first, second = box.run()
    assert (first.result, second.result) == ("applied", "refused")
    assert second.error == "changed: the page showed 45, it is now 60"
    assert box.poller.starts == 1


def test_a_request_is_applied_once(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.ask()
    assert [e.result for e in box.run()] == ["applied"]
    box.local.write_text(OVERLAY, encoding="utf-8")
    assert box.run() == []
    assert box.local.read_text(encoding="utf-8") == OVERLAY


def test_moved_settings_wait_for_the_next_pass(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.applier = dataclasses.replace(box.applier, settled=lambda: False)
    box.ask()
    assert box.run() == []
    box.untouched()


# --- the poller comes back, or does not ------------------------------------------------------


def test_applied_only_once_the_poller_reports_the_settings_written(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    before = orch_settings.fingerprint_of(box.orch)
    box.ask()

    def slow(argv, env, log_path) -> int:
        threading.Timer(0.2, box.poller, (argv, env, log_path)).start()
        return 0

    box.applier = dataclasses.replace(box.applier, run=slow, confirm_seconds=20)
    (entry,) = box.run()

    after = orch_settings.fingerprint_of(box.orch)
    assert (entry.result, entry.config, entry.restarted) == ("applied", after, ("poller",))
    assert after != before and orch_settings._loaded(box.db)[0] == after
    assert box.poller.starts == 1


@pytest.mark.parametrize("overlay", [OVERLAY, None])
def test_a_poller_that_does_not_come_back_is_rolled_back(tmp_path: Path, overlay: str | None) -> None:
    box = OrchBox(tmp_path, overlay, dead=1)
    box.ask(expect=45 if overlay else 20)

    (entry,) = box.run()

    assert entry.result == "failed" and "did not come back" in entry.error, entry
    assert ("restored orch.local.yml.bak-settings-" if overlay else "removed the new orch.local.yml") in entry.error
    assert (box.local.read_text(encoding="utf-8") if box.local.exists() else None) == overlay
    assert box.orch.read_text(encoding="utf-8") == BASE
    assert box.poller.starts == 2, "restarted again on the old settings"
    assert orch_settings._loaded(box.db)[0] == orch_settings.fingerprint_of(box.orch)


def test_a_poller_that_reports_other_settings_is_rolled_back(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)

    def other(argv, env, log_path) -> int:
        orch_settings.record_loaded(box.db, "", time.time())
        return 0

    box.applier = dataclasses.replace(box.applier, run=other)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "failed" and "; then the poller did not come back" in entry.error
    assert box.local.read_text(encoding="utf-8") == OVERLAY


def test_a_failed_restart_command_is_rolled_back(tmp_path: Path) -> None:
    box = OrchBox(tmp_path, code=3)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "failed" and entry.error.startswith("restart poller exited 3; restored ")
    assert box.local.read_text(encoding="utf-8") == OVERLAY


def test_a_poller_stopped_while_this_waits_stays_stopped(tmp_path: Path) -> None:
    box = OrchBox(tmp_path, dead=9)
    box.applier = dataclasses.replace(box.applier, confirm_seconds=1)
    box.ask()
    threading.Timer(0.3, (box.state / "poller.stopped").touch).start()
    (entry,) = box.run()
    assert (entry.result, entry.pending, box.poller.starts) == ("pending", ("poller",), 1)
    assert "stale_minutes: 60" in box.local.read_text(encoding="utf-8"), "used when the poller starts"


def test_an_edit_saved_just_before_the_write_is_kept(tmp_path: Path, monkeypatch) -> None:
    box = OrchBox(tmp_path)
    newer = OVERLAY + "# by hand\n"
    backup = settings_apply.Applier.backup_overlay

    def edited(*args):
        name = backup(*args)
        box.local.write_text(newer, encoding="utf-8")
        return name

    monkeypatch.setattr(settings_apply.Applier, "backup_overlay", edited)
    box.ask()
    (entry,) = box.run()
    assert (entry.result, entry.error) == ("refused", "changed: orch.local.yml was edited just now")
    assert box.local.read_text(encoding="utf-8") == newer and box.poller.starts == 0


def test_a_linked_overlay_is_left_to_the_terminal(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    real = box.local.rename(tmp_path / "dotfiles.yml")
    box.local.symlink_to(real)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "refused" and "not a plain file" in entry.error
    assert box.local.is_symlink() and real.read_text(encoding="utf-8") == OVERLAY


def test_a_full_disk_refuses_one_request_and_the_next_still_runs(tmp_path: Path, monkeypatch) -> None:
    box = OrchBox(tmp_path)
    write = settings_apply._write
    full = [True]

    def once(path, *args, **kwargs):
        if "orch.local.yml.settings" in path.name and full.pop():
            full.append(False)
            raise OSError(28, "No space left on device")
        write(path, *args, **kwargs)

    monkeypatch.setattr(settings_apply, "_write", once)
    box.ask()
    box.ask(value=61)
    first, second = box.run()
    assert (first.result, first.error) == ("refused", "nothing was written: No space left on device")
    assert second.result == "applied"


def test_a_key_that_is_not_text_still_has_a_fingerprint(tmp_path: Path) -> None:
    box = OrchBox(tmp_path, "job_states:\n  7: 8\n  stale_minutes: 45\n")
    assert orch_settings.fingerprint_of(box.orch)


def test_a_rollback_never_overwrites_a_newer_edit(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    newer = OVERLAY.replace("45", "77")

    def edited_meanwhile(argv, env, log_path) -> int:
        box.local.write_text(newer, encoding="utf-8")
        return 0

    box.applier = dataclasses.replace(box.applier, run=edited_meanwhile)
    box.ask()
    (entry,) = box.run()
    assert entry.result == "failed" and "not restored: orch.local.yml was edited since" in entry.error
    assert box.local.read_text(encoding="utf-8") == newer


def test_a_poller_this_account_may_not_restart_leaves_it_pending(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    box.applier = dataclasses.replace(box.applier, restart=())
    box.ask()
    (entry,) = box.run()
    assert (entry.result, entry.pending, box.poller.starts) == ("pending", ("poller",), 0)

    (row,) = rows(box, "")
    assert row["result"] == "pending"
    (row,) = rows(box, orch_settings.fingerprint_of(box.orch))
    assert row["result"] == "applied"

    box.ask(expect=60, value=61)
    box.run()
    first, second = rows(box, "")
    assert (first["result"], first["superseded_by"], second["result"]) == ("superseded", second["id"], "pending")


def test_a_poller_whose_settings_changed_while_it_started_reports_none(tmp_path: Path, capsys) -> None:
    from lib.commands.poll import _record_settings

    box = OrchBox(tmp_path)
    started_with = orch_settings.fingerprint_of(box.orch)
    _record_settings(box.db, box.orch, started_with)
    assert orch_settings._loaded(box.db)[:2] == (started_with, os.getpid())
    box.local.write_text(OVERLAY.replace("45", "46"), encoding="utf-8")
    _record_settings(box.db, box.orch, started_with)
    assert orch_settings._loaded(box.db)[0] == ""
    assert "changed while the poller was starting" in capsys.readouterr().err


# --- two writers, and a killed one -----------------------------------------------------------


def test_a_write_waits_for_the_settings_lock_no_longer_than_its_bound(tmp_path: Path, monkeypatch) -> None:
    box = OrchBox(tmp_path)
    monkeypatch.setattr(config_move, "LOCK_SECONDS", 0.2)
    rid = box.ask()
    with config_move.settings_lock(config_home.folder(settings_apply.ROOT)):
        started = time.monotonic()
        assert box.run() == []
        assert time.monotonic() - started < 5
        box.untouched()
    (entry,) = box.run()
    assert (entry.id, entry.result) == (rid, "applied")


WRITER = """
import dataclasses, os, signal, sys
from pathlib import Path
from lib import orch_settings, settings_apply
from tests import test_orch_settings as t

class Attached(t.OrchBox):
    def __init__(self, folder):
        self.orch, self.state = folder / "checkout/orch.yml", folder / "state"
        self.db, self.poller = self.state / "orch.db", None

where, kill, field, expect, value, config = sys.argv[1:7]
box = Attached(Path(where))
box.poller = t.Poller(box)
applier = settings_apply.Applier(
    machines=box.orch.with_name("machines.yml"), state_dir=box.state, deploy=Path(where) / "deploy",
    approver="maxharris1", environ={}, restart=("poller",), pending=(), claims=t.Box, run=box.poller,
    clock=lambda: t.NOW, db=box.db, orch=box.orch, confirm_seconds=5)

def die(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGKILL)

real = os.replace
def replace(source, target):
    if Path(target).name == "orch.local.yml":
        if kill == "before":
            die()
        real(source, target)
        if kill == "after":
            die()
    else:
        real(source, target)
os.replace = replace
print(orch_settings.apply(orch_settings.OrchRequest(
    f"request-000{1 + (int(expect) == 15)}-abcdefghij", "maxharris1", "2026-11-17T10:00:00Z", field, int(expect), int(value), config),
    applier).result)
"""


def writer(tmp_path: Path, kill: str, field: str, expect: int, value: int, config: str) -> subprocess.Popen:
    env = {k: v for k, v in os.environ.items() if k != "ORCH_NO_LOCAL_OVERLAY"}
    return subprocess.Popen(
        [sys.executable, "-c", WRITER, str(tmp_path), kill, field, str(expect), str(value), config],
        cwd=settings_apply.ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_two_writers_at_once_lose_no_update(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    shown = orch_settings.fingerprint_of(box.orch)
    both = [writer(tmp_path, "", "job_states.stale_minutes", 45, 60, shown),
            writer(tmp_path, "", "job_states.driver_wake_minutes", 15, 16, shown)]
    said = [child.communicate(timeout=60) for child in both]
    assert sorted(out.strip() for out, _ in said) == ["applied", "refused"], said
    text = box.local.read_text(encoding="utf-8")
    assert text in (OVERLAY.replace("45", "60"), OVERLAY.replace("15", "16"))


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_writer_killed_mid_write_leaves_a_whole_file_and_is_finished_later(tmp_path: Path, when: str) -> None:
    box = OrchBox(tmp_path)
    shown = orch_settings.fingerprint_of(box.orch)
    child = writer(tmp_path, when, "job_states.stale_minutes", 45, 60, shown)
    child.communicate(timeout=60)
    assert child.returncode == -signal.SIGKILL
    written = OVERLAY.replace("45", "60")
    assert box.local.read_text(encoding="utf-8") == (OVERLAY if when == "before" else written)

    box.ask(config=shown)
    (entry,) = box.run(OWNER)

    assert (entry.result, entry.previous, entry.new) == ("applied", 45, 60), entry
    assert box.local.read_text(encoding="utf-8") == written
    assert box.poller.starts == 1


# --- what the page is given ------------------------------------------------------------------


def test_the_view_holds_only_the_editable_fields(tmp_path: Path) -> None:
    box = OrchBox(tmp_path)
    shown = orch_settings.view(box.orch, "abc")
    assert [row["field"] for row in shown["fields"]] == list(EDITABLE)
    assert (shown["config"], shown["loaded"]) == (orch_settings.fingerprint_of(box.orch), "abc")
    assert next(r["value"] for r in shown["fields"] if r["field"] == "job_states.stale_minutes") == 45
    assert "maxharris1" not in json.dumps(shown)
    box.orch.unlink()
    assert orch_settings.view(box.orch, "abc") is None
