"""`orch prune run` (issue #2284): the WSL prune engine's classes, guards and report."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from lib import job_cleanup, job_leftovers, scratch, state_backup, wsl_prune
from lib.job_cleanup import Plan
from lib.qa_runners import _claude_cloud_exec, cursor_cloud
from lib.remote import SSH_UNREACHABLE, Called
from tests.test_job_cleanup import ROOT as FACTORY_ROOT
from tests.test_job_cleanup import (
    HOUR,
    NOW,
    OLD,
    OLD_REPLAY,
    OTHER_RUN,
    WAKE_RUN,
    InProcessTransport,
    add_process,
    database,
    fake_proc,
    flock_on_path,
    job_folder,
    machines,
    replay_dirs,
    replay_files,
    replay_telemetry,
    wake_inbox,
    wake_replay,
    work_root,
)

SQLITE = b"SQLite format 3\x00"
GIB = 2**30


FAKE_DOCKER = """#!/bin/sh
echo "$*" >> LOG
case "$1" in
image) echo "Deleted Images:"; echo "Total reclaimed space: 1.5GB" ;;
builder) printf 'ID\\tRECLAIMABLE\\tSIZE\\nab12\\ttrue\\t2MB\\nTotal:\\t2.5MiB\\n' ;;
system)
    echo '{"Reclaimable":"700MB (40%)","Size":"1.7GB","Type":"Images"}'
    echo '{"Reclaimable":"0B","Size":"0B","Type":"Containers"}'
    echo '{"Reclaimable":"3kB","Size":"3kB","Type":"Local Volumes"}'
    echo '{"Reclaimable":"1.25GiB","Size":"1.25GiB","Type":"Build Cache"}' ;;
esac
"""


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, tmp_path_factory, monkeypatch) -> Path:
    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.delenv("ORCH_QA_DOCKER_WORK_ROOT", raising=False)
    monkeypatch.delenv("ORCH_RUNNER_HOMES", raising=False)
    monkeypatch.delenv("ORCH_REPLAY_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("ORCH_REPLAY_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(wsl_prune, "TMP", tmp_path / "tmp")
    monkeypatch.setenv(state_backup.BACKUP_ENV, str(tmp_path / "backup" / "orch.db"))
    monkeypatch.setattr(job_cleanup, "PROC",
                        fake_proc(tmp_path / "fake", {"1": ("0", tmp_path / "fake")}))
    monkeypatch.setattr(wsl_prune.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    fakes = tmp_path_factory.mktemp("bin")
    for name, script in (("docker", FAKE_DOCKER),
                         ("systemctl", '#!/bin/sh\necho "$*" >> LOG\n')):
        (fakes / name).write_text(script.replace("LOG", str(fakes / f"{name}.log")))
        (fakes / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakes}{os.pathsep}{os.environ['PATH']}")
    return fakes


def statvfs(*used_gib: float, total_gib: float = 10):
    readings = iter(used_gib)
    block = 4096

    def read(path: str):
        assert path == "/"
        used = next(readings)
        return SimpleNamespace(f_frsize=block, f_blocks=int(total_gib * GIB / block),
                               f_bfree=int((total_gib - used) * GIB / block))

    return read


def prune(tmp_path: Path, capsys, *args: str, root: Path | None = None,
          used=(3, 3)) -> tuple[int, str]:
    code = wsl_prune.main(
        ["run", *args, "--db", str(tmp_path / "orch.db"), "--machines", str(tmp_path / "m.yml")],
        clock=lambda: NOW, transport=InProcessTransport(root or work_root(tmp_path)),
        statvfs=statvfs(*used))
    return code, capsys.readouterr().out


def db_copy(path: Path, age: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SQLITE + os.urandom(8192))
    os.utime(path, (NOW - age, NOW - age))
    return path


def copies_beside(tmp_path: Path) -> list[Path]:
    db_copy(tmp_path / "backup" / "orch.db", HOUR)
    return [db_copy(tmp_path / f"orch.db.bak-{days}", days * 86400) for days in range(3, 11)]


def class_line(out: str, name: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"wsl-prune: {name} "))


def freed(out: str, name: str) -> int:
    return int(re.search(r"(?:would free|freed) (\d+) bytes", class_line(out, name)).group(1))


NAMES = ["job-checkouts", "db-copies", "qa-scratch", "tmp", "npm", "playwright", "deno",
         "docker", "runner-work", "bot-homes"]


def test_classes_run_in_order(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    assert [c.name for c in wsl_prune.CLASSES] == NAMES
    code, out = prune(tmp_path, capsys)
    assert code == 0, out
    assert [line.split()[1] for line in out.splitlines()[1:-1]] == NAMES


def test_only_rejects_an_unknown_class(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    code, _ = prune(tmp_path, capsys, "--only", "nope")
    assert code == 2


def test_missing_db_exits_1(tmp_path: Path, capsys) -> None:
    code = wsl_prune.main(["run", "--db", str(tmp_path / "orch.db")], statvfs=statvfs())
    assert code == 1
    assert "no orch.db" in capsys.readouterr().err


def test_job_checkouts_remove_finished_and_keep_live_and_recent(tmp_path: Path, capsys) -> None:
    root = work_root(tmp_path)
    done = job_folder(root, "done1")
    running = job_folder(root, "run1")
    fresh = job_folder(root, "fresh1", when=NOW - HOUR)
    database(tmp_path, [("done1", "t1", "done", OLD), ("run1", "t2", "running", None),
                        ("fresh1", "t3", "done", NOW - HOUR)])

    code, out = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 0, out
    assert not done.exists()
    assert (root / "jobs-kept" / "done1" / "done1.run" / "tag" / "log").read_text() == "log of done1\n"
    assert running.is_dir() and fresh.is_dir()
    label = f"pc claude-bot {root}"
    assert "1 removed, 2 kept (live 1, recent 1)" in class_line(out, "job-checkouts")
    assert f"wsl-prune: job-checkouts kept {label}: run1 live" in out
    assert f"wsl-prune: job-checkouts kept {label}: fresh1 recent" in out
    assert re.search(rf"wsl-prune: job-checkouts removed {re.escape(label)}: done1 [1-9]\d* bytes", out)
    assert "db-copies" not in out


def test_job_checkouts_expire_old_finished_wake_replay(tmp_path: Path, capsys) -> None:
    db = database(tmp_path, [])
    finished = wake_replay(tmp_path, WAKE_RUN, "wake-done")
    active = wake_replay(tmp_path, OTHER_RUN, "wake-live")
    wake_inbox(db, "wake-done", "done")
    wake_inbox(db, "wake-live", "claimed")
    homes = {WAKE_RUN: str(finished), OTHER_RUN: str(active)}

    code, dry = prune(tmp_path, capsys, "--dry-run", "--only", "job-checkouts", "-v")

    assert code == 0, dry
    assert f"wsl-prune: job-checkouts would remove replay: {WAKE_RUN} 150 bytes" in dry
    assert f"wsl-prune: job-checkouts kept replay: {OTHER_RUN} wake-active" in dry
    assert sorted(os.listdir(finished)) == ["stream.jsonl", "stream.jsonl.1"]
    assert replay_dirs(db) == homes

    code, real = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 0, real
    assert "1 removed, 1 kept (wake-active 1)" in class_line(real, "job-checkouts")
    assert f"wsl-prune: job-checkouts removed replay: {WAKE_RUN} 150 bytes" in real
    assert os.listdir(finished) == []
    assert sorted(os.listdir(active)) == ["stream.jsonl", "stream.jsonl.1"]
    assert replay_dirs(db) == {WAKE_RUN: None, OTHER_RUN: str(active)}


@pytest.mark.skipif(os.getuid() == 0, reason="root reads a mode-000 directory")
def test_daily_sweep_reports_unrecognized_and_unreachable_bot_replay_homes_and_keeps_them(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    shared = tmp_path / "replay"
    monkeypatch.setenv("ORCH_REPLAY_ROOT", str(shared))
    db = database(tmp_path, [("A1", "t1", "done", OLD_REPLAY), ("B1", "t2", "done", OLD_REPLAY)])
    elsewhere = replay_files(tmp_path / "bot-home" / ".local" / "state" / "factory"
                             / "waiter-claude-bot" / "jobs" / "A1")
    behind = replay_files(shared / "claude-bot" / "B1")
    replay_telemetry(db, "A1", "claude-bot", elsewhere)
    replay_telemetry(db, "B1", "claude-bot", behind)
    behind.parent.chmod(0)
    try:
        code, out = prune(tmp_path, capsys, "--dry-run", "--only", "job-checkouts", "-v")
    finally:
        behind.parent.chmod(0o755)

    assert code == 0, out
    assert "wsl-prune: job-checkouts kept replay: A1 unsafe-path" in out
    assert "wsl-prune: job-checkouts kept replay: B1 cannot-scan" in out
    assert replay_dirs(db) == {"A1": str(elsewhere), "B1": str(behind)}


@pytest.mark.parametrize("doc", [
    wsl_prune.__doc__, job_cleanup.__doc__, (FACTORY_ROOT / "deploy" / "wsl-prune.sh").read_text(),
], ids=["wsl_prune", "job_cleanup", "wsl-prune.sh"])
def test_owner_context_docs_name_every_reason_another_accounts_replay_stays(doc: str) -> None:
    flat = " ".join(re.sub(r"^\s*#", "", line) for line in doc.splitlines())
    sentence = next(chunk for chunk in re.split(r"(?<=\.)\s", flat)
                    if "unsafe-path" in chunk and "cannot-scan" in chunk and "not-owner" in chunk)
    assert "waiter" in sentence and "--bot" in sentence


def test_bad_replay_retention_fails_job_checkouts_and_the_others_still_run(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    root = both_classes(tmp_path)
    monkeypatch.setenv("ORCH_REPLAY_RETENTION_DAYS", "abc")

    code, out = prune(tmp_path, capsys)

    assert code == 1, out
    assert class_line(out, "job-checkouts").endswith(
        "; failed: replay: ORCH_REPLAY_RETENTION_DAYS must be a positive number of days, not 'abc'")
    assert not (root / "jobs" / "done1").exists()
    assert class_line(out, "db-copies") and freed(out, "db-copies") > 0


def test_db_copies_keep_newest_five_and_leave_the_live_db(tmp_path: Path, capsys) -> None:
    db = database(tmp_path, [])
    live = db.read_bytes()
    copies = copies_beside(tmp_path)

    code, out = prune(tmp_path, capsys, "--only", "db-copies", "-v")

    assert code == 0, out
    assert [path.exists() for path in copies] == [True] * 5 + [False] * 3
    assert db.read_bytes() == live
    line = class_line(out, "db-copies")
    assert "3 removed" in line and "newest 5" in line
    assert f"wsl-prune: db-copies removed {copies[-1]} " in out
    assert f"wsl-prune: db-copies kept {copies[0]} newest" in out


def both_classes(tmp_path: Path) -> Path:
    root = work_root(tmp_path)
    job_folder(root, "done1")
    job_folder(root, "run1")
    database(tmp_path, [("done1", "t1", "done", OLD), ("run1", "t2", "running", None)])
    copies_beside(tmp_path)
    (tmp_path / "wsl-prune.lock").touch()
    return root


def snapshot(top: Path) -> dict[str, tuple[int, int, int, int]]:
    found = {}
    for here, directories, files in os.walk(top):
        for name in (".", *directories, *files):
            path = os.path.join(here, name)
            info = os.lstat(path)
            found[os.path.relpath(path, top)] = (info.st_ino, info.st_size, info.st_mtime_ns,
                                                 info.st_mode)
    return found


def without_reader_mark(found: dict[str, tuple[int, int, int, int]]) -> dict:
    """SQLite moves orch.db-shm's mtime whenever any reader opens the live db."""
    ino, size, _, mode = found.pop("orch.db-shm")
    return {**found, "orch.db-shm": (ino, size, mode)}


def test_dry_run_changes_no_inode(tmp_path: Path, capsys) -> None:
    both_classes(tmp_path)
    poller = sqlite3.connect(tmp_path / "orch.db")
    poller.execute("SELECT count(*) FROM jobs").fetchone()
    before = snapshot(tmp_path)

    code, out = prune(tmp_path, capsys, "--dry-run")
    after = snapshot(tmp_path)
    poller.close()

    assert code == 0, out
    assert without_reader_mark(after) == without_reader_mark(before)
    assert freed(out, "job-checkouts") > 0 and freed(out, "db-copies") > 0
    assert "would free" in class_line(out, "db-copies")


def test_report_prints_used_before_after_bytes_and_kept_reasons(tmp_path: Path, capsys) -> None:
    both_classes(tmp_path)

    _, dry = prune(tmp_path, capsys, "--dry-run", used=(3, 3))
    code, real = prune(tmp_path, capsys, used=(3, 2.5))

    assert code == 0, real
    lines = real.splitlines()
    assert dry.splitlines()[0] == "wsl-prune: / used before 3.00 GiB of 10.00 GiB (dry run, nothing deleted)"
    assert lines[0] == "wsl-prune: / used before 3.00 GiB of 10.00 GiB"
    assert re.fullmatch(r"wsl-prune: job-checkouts freed \d+ bytes \(\d+\.\d\d GiB\): "
                        r"1 removed, 1 kept \(live 1\)", lines[1]), lines[1]
    assert re.fullmatch(r"wsl-prune: db-copies     freed \d+ bytes \(\d+\.\d\d GiB\): "
                        r"3 removed, \d+ kept \(.*newest 5.*\)", lines[2]), lines[2]
    assert re.fullmatch(r"wsl-prune: / used after 2\.50 GiB; classes freed \d+\.\d\d GiB", lines[-1])
    assert len(lines) == 2 + len(NAMES)
    assert re.fullmatch(r"wsl-prune: / used after 3\.00 GiB; classes would free \d+\.\d\d GiB",
                        dry.splitlines()[-1])
    for name in ("job-checkouts", "db-copies"):
        assert freed(dry, name) == freed(real, name) > 0


def test_a_failing_class_exits_1_and_the_others_still_run(tmp_path: Path, capsys, monkeypatch) -> None:
    root = both_classes(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(state_backup, "prune_unlabelled", boom)
    code, out = prune(tmp_path, capsys)

    assert code == 1
    assert class_line(out, "db-copies").endswith("; failed: RuntimeError: boom")
    assert not (root / "jobs" / "done1").exists()
    assert out.splitlines()[-1].startswith("wsl-prune: / used after ")


def test_a_held_lock_exits_75_and_removes_nothing(tmp_path: Path, capsys) -> None:
    root = both_classes(tmp_path)
    with open(tmp_path / "wsl-prune.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, out = prune(tmp_path, capsys)

    assert code == 75
    assert f"wsl-prune: another prune holds {tmp_path / 'wsl-prune.lock'}" in out
    assert (root / "jobs" / "done1").is_dir()
    assert len(list(tmp_path.glob("orch.db.bak-*"))) == 8


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "entry" / "deep").mkdir(parents=True)
    (root / "entry" / "deep" / "blob").write_bytes(os.urandom(16384))
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "keep").write_text("keep\n")
    return root


def remove(root: Path, relative: str, *, dry_run: bool = False):
    return wsl_prune._remove(root, relative, dry_run=dry_run,
                             at_delete=(lambda: wsl_prune._held_open(root / relative),))


def test_remove_refuses_a_symlinked_root(tree: Path, tmp_path: Path) -> None:
    (tmp_path / "alias").symlink_to(tree)
    assert remove(tmp_path / "alias", "entry") == "root-symlink"
    assert (tree / "entry" / "deep" / "blob").is_file()


def test_remove_refuses_a_root_another_user_owns(tree: Path, monkeypatch) -> None:
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    assert remove(tree, "entry") == "not-owner"
    assert (tree / "entry" / "deep" / "blob").is_file()


STICKY_TMP = Path("/tmp")


@pytest.mark.skipif(os.getuid() == 0 or STICKY_TMP.stat().st_uid == os.getuid()
                    or not STICKY_TMP.stat().st_mode & stat.S_ISVTX,
                    reason="needs a sticky /tmp another user owns")
def test_remove_takes_this_users_entry_from_a_sticky_root_another_user_owns() -> None:
    mine = Path(tempfile.mkdtemp(dir=STICKY_TMP))
    try:
        (mine / "blob").write_bytes(os.urandom(4096))
        size = job_cleanup.disk_bytes([mine])
        assert remove(STICKY_TMP, mine.name) == size
        assert not mine.exists()
    finally:
        shutil.rmtree(mine, ignore_errors=True)


@pytest.mark.parametrize("relative", ["../outside", "entry/../../outside", ".", "OUTSIDE"])
def test_remove_refuses_anything_not_strictly_under_root(tree: Path, tmp_path: Path,
                                                         relative: str) -> None:
    relative = str(tmp_path / "outside") if relative == "OUTSIDE" else relative
    assert remove(tree, relative) == "escapes-root"
    assert (tmp_path / "outside" / "keep").is_file() and (tree / "entry").is_dir()


def test_remove_refuses_a_symlink_entry(tree: Path) -> None:
    (tree / "alias").symlink_to(tree / "entry")
    assert remove(tree, "alias") == "symlink"
    assert (tree / "alias").is_symlink() and (tree / "entry" / "deep" / "blob").is_file()


def test_remove_refuses_a_tree_reaching_another_filesystem(tree: Path, monkeypatch) -> None:
    real = wsl_prune._device
    monkeypatch.setattr(wsl_prune, "_device",
                        lambda path: real(path) + (Path(path).name == "deep"))
    assert remove(tree, "entry") == "other-filesystem"
    assert (tree / "entry" / "deep" / "blob").is_file()


def test_remove_keeps_everything_when_the_hold_scan_failed(tree: Path, monkeypatch) -> None:
    monkeypatch.setattr(job_cleanup, "jobs_held_open", lambda _: None)
    assert remove(tree, "entry") == "held-scan-failed"
    assert (tree / "entry" / "deep" / "blob").is_file()


def test_remove_keeps_an_entry_a_process_works_in(tree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(job_cleanup, "PROC",
                        fake_proc(tmp_path / "busy", {"1": ("0", tree / "entry" / "deep")}))
    assert job_cleanup.jobs_held_open(tree) == {"entry"}
    assert remove(tree, "entry") == "held-open"
    assert (tree / "entry" / "deep" / "blob").is_file()


def read_only(top: Path) -> None:
    for here, directories, _ in os.walk(top, topdown=False):
        for name in directories:
            os.chmod(os.path.join(here, name), 0o555)
    top.chmod(0o555)


def test_remove_leaves_a_held_open_read_only_tree_unmodified(tree: Path, tmp_path: Path,
                                                             monkeypatch) -> None:
    read_only(tree / "entry")
    before = snapshot(tree)
    monkeypatch.setattr(job_cleanup, "PROC",
                        fake_proc(tmp_path / "busy", {"1": ("0", tree / "entry" / "deep")}))
    assert remove(tree, "entry") == "held-open"
    assert snapshot(tree) == before


def test_remove_restores_the_modes_of_a_tree_held_while_it_is_opened(tree: Path) -> None:
    read_only(tree / "entry")
    before = snapshot(tree)
    checks = iter([None, "held-open"])
    assert wsl_prune._remove(tree, "entry", dry_run=False,
                             at_delete=(lambda: next(checks),)) == "held-open"
    assert snapshot(tree) == before


def test_remove_reports_a_missing_entry(tree: Path) -> None:
    assert remove(tree, "gone") == "missing"


def test_remove_dry_run_measures_and_deletes_nothing(tree: Path) -> None:
    before = snapshot(tree)
    size = remove(tree, "entry", dry_run=True)
    assert size == job_cleanup.disk_bytes([tree / "entry"]) > 0
    assert snapshot(tree) == before


def test_remove_deletes_a_read_only_tree_without_following_symlinks(tree: Path,
                                                                    tmp_path: Path) -> None:
    entry = tree / "entry"
    (entry / "link").symlink_to(tmp_path / "outside")
    locked = entry / "deep" / "locked"
    locked.mkdir()
    (locked / "f").write_text("x")
    locked.chmod(0o500)
    (tree / "loose").write_bytes(b"x" * 9000)
    size = job_cleanup.disk_bytes([entry])

    assert remove(tree, "entry") == size
    assert remove(tree, "loose") > 0
    assert not entry.exists() and not (tree / "loose").exists()
    assert (tmp_path / "outside" / "keep").read_text() == "keep\n"


def kept_archive(root: Path, job_id: str, age_days: float) -> Path:
    archive = root / "jobs-kept" / job_id
    (archive / f"{job_id}.run").mkdir(parents=True)
    (archive / f"{job_id}.run" / "log").write_bytes(os.urandom(2**20))
    (archive / "kept.json").write_text(json.dumps({"at": time.time() - age_days * 86400}))
    return archive


def test_job_checkouts_count_the_jobs_kept_sweep(tmp_path: Path, capsys) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    old = kept_archive(root, "old", 15)
    fresh = kept_archive(root, "fresh", 0.01)
    size = job_cleanup.disk_bytes([old])
    database(tmp_path, [])

    code, dry = prune(tmp_path, capsys, "--dry-run", "--only", "job-checkouts", "-v")
    assert code == 0, dry
    assert old.is_dir()
    code, real = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 0, real
    assert not old.exists() and fresh.is_dir()
    for out in (dry, real):
        assert freed(out, "job-checkouts") == size > 2**20
        assert "1 removed, 0 kept" in class_line(out, "job-checkouts")
        assert f"pc claude-bot {root}: jobs-kept/old {size} bytes" in out


def test_a_cleanup_error_on_one_job_exits_1_and_keeps_it(tmp_path: Path, capsys) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "done1")
    (folder / ".git").write_text("gitdir: /nowhere/.git/worktrees/done1\n")
    database(tmp_path, [("done1", "t1", "done", OLD)])
    copies = copies_beside(tmp_path)

    code, out = prune(tmp_path, capsys, "-v")

    assert code == 1, out
    assert folder.is_dir()
    assert "is a worktree with no job record" in out
    line = class_line(out, "job-checkouts")
    assert "0 removed, 1 kept (error 1); failed: " in line and "done1" in line
    assert [path.exists() for path in copies] == [True] * 5 + [False] * 3


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores directory permissions")
def test_a_db_copies_failure_still_reports_what_it_removed(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    live_copies = copies_beside(tmp_path)
    backup_copies = [db_copy(tmp_path / "backup" / f"orch.db.bak-{days}", days * 86400)
                     for days in range(3, 11)]
    size = job_cleanup.disk_bytes(backup_copies[5:])
    (tmp_path / "wsl-prune.lock").touch()
    tmp_path.chmod(0o555)
    try:
        code, out = prune(tmp_path, capsys, "--only", "db-copies", "-v")
    finally:
        tmp_path.chmod(0o755)

    assert code == 1, out
    assert [path.exists() for path in backup_copies] == [True] * 5 + [False] * 3
    assert all(path.exists() for path in live_copies)
    line = class_line(out, "db-copies")
    assert freed(out, "db-copies") == size > 0
    assert "3 removed, " in line and "error 3" in line and "newest 10" in line
    assert "; failed: " in line and "Permission denied" in line
    assert f"wsl-prune: db-copies removed {backup_copies[-1]} " in out


class FinishUnreachable(InProcessTransport):
    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        if Plan.parse(input.decode()).step == job_cleanup.FINISH:
            return Called(SSH_UNREACHABLE, "", "")
        return super().call(argv, timeout=timeout, input=input)


def finished_checkout_and_old_archive(tmp_path: Path) -> tuple[Path, Path, int]:
    root = work_root(tmp_path)
    job_folder(root, "done1")
    archive = kept_archive(root, "old", 15)
    database(tmp_path, [("done1", "t1", "done", OLD)])
    return root, archive, job_cleanup.disk_bytes([archive])


def test_a_failed_finish_step_still_reports_the_archives_hold_pruned(tmp_path: Path,
                                                                     capsys) -> None:
    root, archive, size = finished_checkout_and_old_archive(tmp_path)

    code = wsl_prune.main(
        ["run", "--only", "job-checkouts", "-v", "--db", str(tmp_path / "orch.db"),
         "--machines", str(tmp_path / "m.yml")],
        clock=lambda: NOW, transport=FinishUnreachable(root), statvfs=statvfs(3, 3))
    out = capsys.readouterr().out

    assert code == 1, out
    assert not archive.exists()
    assert (root / "jobs" / f"done1{job_cleanup.SET_ASIDE}").is_dir()
    assert freed(out, "job-checkouts") == size > 2**20
    line = class_line(out, "job-checkouts")
    assert "1 removed, 1 kept (error 1); failed: " in line, line
    assert "set aside 1 checkouts, then ssh failed" in line
    assert f"pc claude-bot {root}: done1 error: " in line

    code = job_cleanup.main(
        ["run", "--backlog", "--db", str(tmp_path / "orch.db"),
         "--machines", str(tmp_path / "m.yml")],
        clock=lambda: NOW, transport=FinishUnreachable(root))
    out = capsys.readouterr().out
    assert code == 1, out
    assert "set aside 1 checkouts, then ssh failed" in out


def test_a_failed_reread_between_hold_and_finish_keeps_the_hold_accounting(
        tmp_path: Path, capsys, monkeypatch) -> None:
    root, archive, size = finished_checkout_and_old_archive(tmp_path)
    real = job_cleanup.read_jobs

    def read_jobs(db: Path):
        if (root / "jobs" / f"done1{job_cleanup.SET_ASIDE}").is_dir():
            raise sqlite3.OperationalError("database is locked")
        return real(db)

    monkeypatch.setattr(job_cleanup, "read_jobs", read_jobs)
    code, out = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 1, out
    assert not archive.exists()
    assert (root / "jobs" / f"done1{job_cleanup.SET_ASIDE}").is_dir()
    assert freed(out, "job-checkouts") == size > 2**20
    line = class_line(out, "job-checkouts")
    assert "database is locked" in line and "set aside 1 checkouts" in line, line


def test_a_partly_removed_archive_counts_the_bytes_it_freed(tmp_path: Path, capsys,
                                                            monkeypatch) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    archive = kept_archive(root, "old", 15)
    log = archive / "old.run" / "log"
    size = job_cleanup.disk_bytes([log])
    database(tmp_path, [])

    def remove(path: Path) -> str | None:
        log.unlink()
        return f"could not remove {path}: Permission denied"

    monkeypatch.setattr(scratch, "remove", remove)
    code, out = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 1, out
    assert not log.exists() and archive.is_dir()
    assert freed(out, "job-checkouts") == size >= 2**20
    line = class_line(out, "job-checkouts")
    assert "1 removed, 1 kept (error 1); failed: " in line and "Permission denied" in line


@pytest.mark.parametrize("crashed", [False, True], ids=["checkout", "gone"])
def test_a_failed_record_after_the_checkout_is_gone_counts_its_bytes_once(
    tmp_path: Path, capsys, monkeypatch, crashed: bool
) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "done1")
    database(tmp_path, [("done1", "t1", "done", OLD)])
    size = (job_cleanup.disk_bytes([folder])
            - job_cleanup.disk_bytes(job_leftovers.kept_entries(folder)))
    if crashed:
        folder.rename(folder.with_name(f"done1{job_leftovers.GONE}"))

    def commit_record(root: Path, job_id: str) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as failing:
        failing.setattr(job_leftovers, "commit_record", commit_record)
        code, first = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 1, first
    assert not any(path.is_dir() for path in (root / "jobs").glob("done1*"))
    assert job_leftovers.pending(root) == {"done1"}
    assert freed(first, "job-checkouts") == size > 64 * 1024
    line = class_line(first, "job-checkouts")
    assert "1 removed, 1 kept (error 1); failed: " in line and "disk full" in line, line

    code, second = prune(tmp_path, capsys, "--only", "job-checkouts", "-v")

    assert code == 0, second
    assert job_leftovers.pending(root) == set()
    assert (root / "jobs-kept" / "done1" / "kept.json").is_file()
    assert freed(second, "job-checkouts") == 0, second


def test_a_copy_whose_shm_will_not_unlink_still_counts_its_wal(tmp_path: Path, capsys,
                                                               monkeypatch) -> None:
    database(tmp_path, [])
    copies = copies_beside(tmp_path)
    oldest = copies[-1]
    sidecars = {}
    for suffix in ("-wal", "-shm"):
        sidecar = oldest.with_name(oldest.name + suffix)
        sidecar.write_bytes(os.urandom(12000))
        os.utime(sidecar, (oldest.stat().st_atime, oldest.stat().st_mtime))
        sidecars[suffix] = sidecar
    size = job_cleanup.disk_bytes([*copies[5:7], sidecars["-wal"]])
    real = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path == sidecars["-shm"]:
            raise PermissionError(13, "Permission denied", str(path))
        real(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    code, out = prune(tmp_path, capsys, "--only", "db-copies", "-v")

    assert code == 1, out
    assert not sidecars["-wal"].exists() and sidecars["-shm"].exists() and oldest.exists()
    assert [path.exists() for path in copies[:7]] == [True] * 5 + [False] * 2
    assert freed(out, "db-copies") == size > 0
    line = class_line(out, "db-copies")
    assert "error 1" in line and "Permission denied" in line, line


def entry(path: Path, hours: float, *, file: bool = False, size: int = 8192) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if file:
        path.write_bytes(os.urandom(size))
    else:
        path.mkdir(exist_ok=True)
        (path / "blob").write_bytes(os.urandom(size))
    when = NOW - hours * HOUR
    for here, directories, files in os.walk(path):
        for name in (*directories, *files):
            os.utime(os.path.join(here, name), (when, when))
    os.utime(path, (when, when))
    return path


def removed_keys(out: str, name: str) -> set[str]:
    return {line.split()[3] for line in out.splitlines()
            if line.startswith(f"wsl-prune: {name} removed ")}


def kept_lines(out: str, name: str) -> dict[str, str]:
    return dict(line.split()[3:5] for line in out.splitlines()
                if line.startswith(f"wsl-prune: {name} kept "))


def measured_as(monkeypatch, size: int, *paths: Path) -> None:
    real = job_cleanup.disk_bytes

    def disk_bytes(found) -> int:
        found = list(found)
        return size if found == list(paths) else real(found)

    monkeypatch.setattr(job_cleanup, "disk_bytes", disk_bytes)


def holding(tmp_path: Path, monkeypatch, *, cwd: Path | None = None,
            open_file: Path | None = None) -> None:
    proc = fake_proc(tmp_path / "busy", {"1": ("0", tmp_path / "busy")})
    process = add_process(proc, "2", "1", cwd or tmp_path)
    if open_file:
        (process / "fd" / "3").symlink_to(open_file)
    monkeypatch.setattr(job_cleanup, "PROC", proc)


def qa_tree(tmp_path: Path) -> tuple[list[Path], list[Path]]:
    tmp = wsl_prune.TMP
    claude = tmp / "factory-qa-claude"
    old = [
        entry(claude / "checkouts" / "o__n" / "main", 80),
        entry(claude / "lanes" / "l1.json", 80, file=True),
        entry(claude / "sessions" / "s1.json", 80, file=True),
        entry(tmp / "factory-qa-repos" / "o__n.git", 80),
        entry(tmp / "factory-qa-cursor" / "lanes" / "c1", 80),
        entry(tmp / "factory-qa-lane" / "x", 80),
        entry(tmp / "factory-qa-lanes" / "d1", 80),
    ]
    survivors = [
        entry(claude / "checkouts" / "o__n" / "main.lock", 80, file=True, size=0),
        entry(claude / "lanes" / "l1.lock", 80, file=True, size=0),
        entry(tmp / "factory-qa-repos" / "o__n.lock", 80, file=True, size=0),
        entry(claude / "launches" / "old", 80),
        entry(tmp / "factory-qa-cursor" / "other", 80),
        entry(claude / "checkouts" / "o__n" / "fresh", 10),
    ]
    return old, survivors


def test_qa_scratch_removes_entries_untouched_72h_and_keeps_locks_launches_and_young(
        tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    old, survivors = qa_tree(tmp_path)
    size = job_cleanup.disk_bytes(old)

    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert not any(path.exists() for path in old)
    assert all(path.exists() for path in survivors)
    assert removed_keys(out, "qa-scratch") == {str(path) for path in old}
    assert kept_lines(out, "qa-scratch") == {str(survivors[-1]): "young"}
    assert freed(out, "qa-scratch") == size > 0


def test_qa_scratch_honours_the_docker_work_root_env(tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    monkeypatch.setenv("ORCH_QA_DOCKER_WORK_ROOT", str(tmp_path / "docker-work"))
    moved = entry(tmp_path / "docker-work" / "d1", 80)
    default = entry(wsl_prune.TMP / "factory-qa-lanes" / "d1", 80)

    code, out = prune(tmp_path, capsys, "--only", "qa-scratch")

    assert code == 0, out
    assert not moved.exists() and default.exists()


def test_qa_scratch_keeps_entries_whose_lock_is_held_or_a_process_works_in(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    tmp = wsl_prune.TMP
    checkout = entry(tmp / "factory-qa-claude" / "checkouts" / "o__n" / "main", 80)
    mirror = entry(tmp / "factory-qa-repos" / "o__n.git", 80)
    busy = entry(tmp / "factory-qa-claude" / "sessions" / "busy", 80)
    idle = entry(tmp / "factory-qa-claude" / "sessions" / "idle", 80)
    holding(tmp_path, monkeypatch, cwd=busy)
    locks = [checkout.with_name("main.lock"), mirror.with_name("o__n.lock")]
    handles = [open(lock, "a") for lock in locks]
    try:
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")
    finally:
        for handle in handles:
            handle.close()

    assert code == 0, out
    assert checkout.is_dir() and mirror.is_dir() and busy.is_dir() and not idle.exists()
    assert kept_lines(out, "qa-scratch") == {str(checkout): "lock-held", str(mirror): "lock-held",
                                             str(busy): "held-open"}


def test_qa_scratch_keeps_an_entry_whose_files_vanish_while_it_is_aged(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    lane = entry(wsl_prune.TMP / "factory-qa-lane" / "x", 80)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path).parent == lane:
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert lane.is_dir()
    assert kept_lines(out, "qa-scratch") == {str(lane): "young"}


@pytest.mark.parametrize("over", [True, False], ids=["over-20GiB", "under-20GiB"])
def test_qa_scratch_cuts_to_24h_when_its_root_is_over_20_gib(tmp_path: Path, capsys, monkeypatch,
                                                             over: bool) -> None:
    database(tmp_path, [])
    root = wsl_prune.TMP / "factory-qa-lane"
    lane = entry(root / "x", 30)
    measured_as(monkeypatch, (30 if over else 19) * GIB, root)

    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert lane.exists() is not over


def test_qa_scratch_reports_a_symlinked_or_foreign_root_once(tmp_path: Path, capsys,
                                                             monkeypatch) -> None:
    database(tmp_path, [])
    target = entry(tmp_path / "elsewhere" / "x", 80).parent
    wsl_prune.TMP.mkdir()
    (wsl_prune.TMP / "factory-qa-lane").symlink_to(target)
    foreign = entry(wsl_prune.TMP / "factory-qa-repos" / "o__n.git", 80)
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)

    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert (target / "x").is_dir() and foreign.is_dir()
    assert kept_lines(out, "qa-scratch") == {
        str(wsl_prune.TMP / "factory-qa-lane"): "root-symlink",
        str(foreign.parent): "not-owner"}


def test_npm_drops_cacache_over_1_gib_and_npx_untouched_7_days(tmp_path: Path, capsys,
                                                               monkeypatch) -> None:
    database(tmp_path, [])
    npm = tmp_path / "home" / ".npm"
    cacache = entry(npm / "_cacache", 1)
    old = entry(npm / "_npx" / "a", 8 * 24)
    young = entry(npm / "_npx" / "b", 6 * 24)
    old_size = job_cleanup.disk_bytes([old])

    code, out = prune(tmp_path, capsys, "--only", "npm", "-v")
    assert code == 0, out
    assert cacache.is_dir() and not old.exists() and young.is_dir()
    assert kept_lines(out, "npm") == {str(cacache): "under-cap", str(young): "young"}
    assert freed(out, "npm") == old_size

    measured_as(monkeypatch, 2 * GIB, cacache)
    code, out = prune(tmp_path, capsys, "--only", "npm", "-v")
    assert code == 0, out
    assert not cacache.exists() and young.is_dir()
    assert freed(out, "npm") == 2 * GIB


def test_npm_leaves_a_held_open_read_only_npx_entry_unmodified(tmp_path: Path, capsys,
                                                               monkeypatch) -> None:
    database(tmp_path, [])
    held = entry(tmp_path / "home" / ".npm" / "_npx" / "a", 8 * 24)
    read_only(held)
    before = snapshot(held.parent)
    holding(tmp_path, monkeypatch, cwd=held)

    code, out = prune(tmp_path, capsys, "--only", "npm", "-v")

    assert code == 0, out
    assert kept_lines(out, "npm")[str(held)] == "held-open"
    assert snapshot(held.parent) == before


def test_playwright_keeps_the_newest_build_per_browser_and_young_ones(tmp_path: Path,
                                                                     capsys) -> None:
    database(tmp_path, [])
    root = tmp_path / "home" / ".cache" / "ms-playwright"
    stale = entry(root / "chromium-1000", 30 * 24)
    young = entry(root / "chromium-1050", 2 * 24)
    newest = entry(root / "chromium-1100", 30 * 24)
    only = entry(root / "firefox-900", 30 * 24)
    unversioned = entry(root / "ffmpeg", 30 * 24)
    size = job_cleanup.disk_bytes([stale])

    code, out = prune(tmp_path, capsys, "--only", "playwright", "-v")

    assert code == 0, out
    assert not stale.exists()
    assert all(path.is_dir() for path in (young, newest, only, unversioned))
    assert kept_lines(out, "playwright") == {str(young): "young", str(newest): "newest",
                                             str(only): "newest"}
    assert freed(out, "playwright") == size


@pytest.mark.parametrize("over", [True, False], ids=["over-1GiB", "under-1GiB"])
def test_deno_drops_deps_gen_and_npm_together_over_1_gib(tmp_path: Path, capsys, monkeypatch,
                                                         over: bool) -> None:
    database(tmp_path, [])
    root = tmp_path / "home" / ".cache" / "deno"
    caches = [entry(root / name, 1) for name in ("deps", "gen", "npm")]
    other = entry(root / "location_data", 30 * 24)
    size = job_cleanup.disk_bytes(caches)
    if over:
        measured_as(monkeypatch, 2 * GIB, *caches)

    code, out = prune(tmp_path, capsys, "--only", "deno", "-v")

    assert code == 0, out
    assert other.is_dir()
    assert [path.exists() for path in caches] == [not over] * 3
    assert freed(out, "deno") == (size if over else 0)
    assert kept_lines(out, "deno") == ({} if over else
                                       {str(path): "under-cap" for path in caches})


@pytest.mark.parametrize("name", ["npm", "playwright", "deno"])
def test_a_cache_a_process_holds_open_stays(tmp_path: Path, capsys, monkeypatch,
                                            name: str) -> None:
    database(tmp_path, [])
    home = tmp_path / "home"
    held = {"npm": home / ".npm" / "_npx" / "a",
            "playwright": home / ".cache" / "ms-playwright" / "chromium-1000",
            "deno": home / ".cache" / "deno" / "deps"}[name]
    entry(held, 30 * 24)
    entry(home / ".cache" / "ms-playwright" / "chromium-1100", 30 * 24)
    measured_as(monkeypatch, 2 * GIB, held)
    holding(tmp_path, monkeypatch, open_file=held / "blob")

    code, out = prune(tmp_path, capsys, "--only", name, "-v")

    assert code == 0, out
    assert held.is_dir()
    assert kept_lines(out, name)[str(held)] == "held-open"


def docker_log(fakes: Path) -> list[str]:
    log = fakes / "docker.log"
    return log.read_text().splitlines() if log.exists() else []


def test_docker_prunes_only_dangling_images_and_build_cache_older_than_a_week(
        tmp_path: Path, capsys, sandbox: Path) -> None:
    database(tmp_path, [])

    code, out = prune(tmp_path, capsys, "--only", "docker", "-v")

    assert code == 0, out
    assert docker_log(sandbox) == ["image prune -f --filter until=168h",
                                   "builder prune -f --filter until=168h"]
    assert not any(word in call.split() for call in docker_log(sandbox)
                   for word in ("volume", "container", "system", "-a", "--all"))
    assert "wsl-prune: docker removed images 1500000000 bytes" in out
    assert f"wsl-prune: docker removed build-cache {int(2.5 * 2**20)} bytes" in out
    assert freed(out, "docker") == 1_500_000_000 + int(2.5 * 2**20)


def test_docker_dry_run_reads_system_df_only(tmp_path: Path, capsys, sandbox: Path) -> None:
    database(tmp_path, [])

    code, out = prune(tmp_path, capsys, "--dry-run", "--only", "docker", "-v")

    assert code == 0, out
    assert docker_log(sandbox) == ["system df --format {{json .}}"]
    assert "wsl-prune: docker would remove images 700000000 bytes" in out
    assert freed(out, "docker") == 700_000_000 + int(1.25 * 2**30)


def test_docker_missing_is_kept_not_failed(tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    code, out = prune(tmp_path, capsys, "--only", "docker", "-v")

    assert code == 0, out
    assert kept_lines(out, "docker") == {"docker": "no-docker"}


def test_a_failing_docker_fails_the_class_with_its_first_stderr_line(tmp_path: Path, capsys,
                                                                    sandbox: Path) -> None:
    database(tmp_path, [])
    (sandbox / "docker").write_text("#!/bin/sh\necho 'Cannot connect to the daemon' >&2\n"
                                    "echo 'second line' >&2\nexit 1\n")

    code, out = prune(tmp_path, capsys, "--only", "docker")

    assert code == 1, out
    line = class_line(out, "docker")
    assert "failed: " in line and "Cannot connect to the daemon" in line
    assert "second line" not in out


def runner_home(home: Path) -> Path:
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "Runner.Listener").write_text("")
    (home / ".runner").write_text("{}")
    for name in ("_tool", "_actions", "repo"):
        entry(home / "_work" / name, 48)
    entry(home / "_work" / "fresh", 2)
    return home


def runner_worker(proc: Path, pid: str, *, comm: str, argv: list[str],
                  exe: Path | None = None, cwd: Path | None = None) -> None:
    process = proc / pid
    process.mkdir()
    (process / "comm").write_text(f"{comm}\n")
    (process / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
    for link, target in (("exe", exe), ("cwd", cwd)):
        if target:
            (process / link).symlink_to(target)


def runners(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    homes = tmp_path / "home"
    busy = runner_home(homes / "factory-ci-runners" / "a")
    idle = runner_home(homes / "actions-runner")
    listed = runner_home(tmp_path / "elsewhere" / "runner")
    entry(homes / "actions-runner-unconfigured" / "_work" / "repo", 48)
    monkeypatch.setenv("ORCH_RUNNER_HOMES", f"{listed}{os.pathsep}{tmp_path / 'missing'}")
    return busy, idle, listed


def test_runner_work_clears_idle_runners_and_keeps_tool_actions_and_young(
        tmp_path: Path, capsys, monkeypatch, sandbox: Path) -> None:
    database(tmp_path, [])
    homes = runners(tmp_path, monkeypatch)
    size = job_cleanup.disk_bytes([home / "_work" / "repo" for home in homes])

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    for home in homes:
        assert not (home / "_work" / "repo").exists()
        assert all((home / "_work" / name).is_dir() for name in ("_tool", "_actions", "fresh"))
        assert (home / ".runner").is_file()
    assert (tmp_path / "home" / "actions-runner-unconfigured" / "_work" / "repo").is_dir()
    assert kept_lines(out, "runner-work") == {str(home / "_work" / "fresh"): "young"
                                              for home in homes}
    assert freed(out, "runner-work") == size
    assert not (sandbox / "systemctl.log").exists()


def test_runner_work_keeps_a_home_with_a_worker_running(tmp_path: Path, capsys, monkeypatch,
                                                         sandbox: Path) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    runner_worker(job_cleanup.PROC, "7", comm="Runner.Worker", argv=["Runner.Worker"],
                  exe=busy / "bin" / "Runner.Worker")

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (busy / "_work" / "repo").is_dir()
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy / "_work")] == "worker-running"
    assert not (sandbox / "systemctl.log").exists()


def test_an_unplaceable_worker_keeps_every_runner(tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    homes = runners(tmp_path, monkeypatch)
    runner_worker(job_cleanup.PROC, "7", comm="dotnet",
                  argv=["dotnet", "/opt/runner/bin/Runner.Worker.dll", "spawnclient"])

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert all((home / "_work" / "repo").is_dir() for home in homes)
    assert kept_lines(out, "runner-work") == {str(home / "_work"): "worker-running"
                                              for home in homes}


def test_runner_work_reports_a_foreign_home_not_owner(tmp_path: Path, capsys,
                                                      monkeypatch) -> None:
    database(tmp_path, [])
    homes = runners(tmp_path, monkeypatch)
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert all((home / "_work" / "repo").is_dir() for home in homes)
    assert kept_lines(out, "runner-work") == {str(home): "not-owner" for home in homes}


def test_dry_run_deletes_nothing_in_the_host_classes(tmp_path: Path, capsys,
                                                     monkeypatch) -> None:
    database(tmp_path, [])
    qa_tree(tmp_path)
    home = tmp_path / "home"
    entry(home / ".npm" / "_npx" / "a", 30 * 24)
    entry(home / ".cache" / "ms-playwright" / "chromium-1000", 30 * 24)
    entry(home / ".cache" / "ms-playwright" / "chromium-1100", 30 * 24)
    deno = entry(home / ".cache" / "deno" / "deps", 30 * 24)
    measured_as(monkeypatch, 2 * GIB, deno)
    runners(tmp_path, monkeypatch)
    entry(sticky_tmp() / "stale", 80)
    (tmp_path / "wsl-prune.lock").touch()
    poller = sqlite3.connect(tmp_path / "orch.db")
    poller.execute("SELECT count(*) FROM jobs").fetchone()
    before = snapshot(tmp_path)
    names = NAMES[2:-1]

    code, out = prune(tmp_path, capsys, "--dry-run", *(f"--only={name}" for name in names))
    after = snapshot(tmp_path)
    poller.close()

    assert code == 0, out
    assert without_reader_mark(after) == without_reader_mark(before)
    assert all(freed(out, name) > 0 for name in names)


ROOT = os.getuid() == 0


@pytest.mark.parametrize("name", ["qa-scratch", "playwright"])
def test_an_entry_opened_while_its_sibling_is_removed_stays(tmp_path: Path, capsys, monkeypatch,
                                                            name: str) -> None:
    database(tmp_path, [])
    if name == "qa-scratch":
        parent = wsl_prune.TMP / "factory-qa-lane"
        first, second = entry(parent / "a", 80), entry(parent / "b", 80)
    else:
        parent = tmp_path / "home" / ".cache" / "ms-playwright"
        first = entry(parent / "chromium-1000", 30 * 24)
        second = entry(parent / "chromium-1050", 30 * 24)
        entry(parent / "chromium-1100", 30 * 24)
    process = add_process(job_cleanup.PROC, "2", "1", tmp_path)
    real = shutil.rmtree

    def rmtree(path, *args, **kwargs) -> None:
        real(path, *args, **kwargs)
        if not (process / "fd" / "3").is_symlink():
            (process / "fd" / "3").symlink_to(second / "blob")

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    code, out = prune(tmp_path, capsys, "--only", name, "-v")

    assert code == 0, out
    assert not first.exists() and second.is_dir()
    assert kept_lines(out, name)[str(second)] == "held-open"


def test_a_qa_marker_rewritten_before_its_lock_is_taken_stays(tmp_path: Path, capsys,
                                                              monkeypatch) -> None:
    database(tmp_path, [])
    lanes = wsl_prune.TMP / "factory-qa-cursor" / "lanes"
    marker = entry(lanes / "c1.json", 80, file=True)
    real = wsl_prune._settle

    def settle(ctx, candidates):
        with cursor_cloud._lock(lanes / "c1.lock"):
            cursor_cloud._write_json_atomic(marker, {"agent_id": "bc-new"})
            os.utime(marker, (NOW, NOW))
        return real(ctx, candidates)

    monkeypatch.setattr(wsl_prune, "_settle", settle)
    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert json.loads(marker.read_text()) == {"agent_id": "bc-new"}
    assert kept_lines(out, "qa-scratch") == {str(marker): "young"}


def test_a_qa_producer_cannot_take_its_lock_while_prune_deletes_its_entry(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    sessions = wsl_prune.TMP / "factory-qa-claude" / "sessions"
    marker = entry(sessions / "s1.json", 80, file=True)
    producer = []
    real = job_cleanup.jobs_held_open

    def held_open(parent: Path):
        with open(sessions / "s1.lock", "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                producer.append("blocked")
            else:
                producer.append("acquired")
        return real(parent)

    monkeypatch.setattr(job_cleanup, "jobs_held_open", held_open)
    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert producer and set(producer) == {"blocked"}
    assert not marker.exists()


@pytest.mark.parametrize("placed_by", ["dll", "cwd"])
def test_a_dotnet_worker_keeps_the_home_its_dll_or_cwd_is_in(tmp_path: Path, capsys, monkeypatch,
                                                             placed_by: str) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    dll = (busy if placed_by == "dll" else Path()) / "bin" / "Runner.Worker.dll"
    runner_worker(job_cleanup.PROC, "7", comm="dotnet",
                  argv=["/usr/bin/dotnet", str(dll), "spawnclient"], exe=Path("/usr/bin/dotnet"),
                  cwd=busy if placed_by == "cwd" else tmp_path / "elsewhere")

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (busy / "_work" / "repo").is_dir()
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy / "_work")] == "worker-running"


def test_a_worker_placed_outside_every_runner_keeps_them_all(tmp_path: Path, capsys,
                                                             monkeypatch) -> None:
    database(tmp_path, [])
    homes = runners(tmp_path, monkeypatch)
    runner_worker(job_cleanup.PROC, "7", comm="dotnet",
                  argv=["/usr/bin/dotnet", "/opt/runner/bin/Runner.Worker.dll", "spawnclient"],
                  exe=Path("/usr/bin/dotnet"), cwd=tmp_path / "elsewhere")

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert all((home / "_work" / "repo").is_dir() for home in homes)


def test_a_worker_that_starts_while_runner_work_is_aged_keeps_its_home(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    real = os.walk

    def walk(top, *args, **kwargs):
        if (str(top).startswith(str(busy / "_work") + os.sep)
                and not (job_cleanup.PROC / "7").exists()):
            runner_worker(job_cleanup.PROC, "7", comm="Runner.Worker",
                          argv=[str(busy / "bin" / "Runner.Worker")])
        return real(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", walk)
    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (job_cleanup.PROC / "7").exists()
    assert (busy / "_work" / "repo").is_dir()
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy / "_work" / "repo")] == "worker-running"


@pytest.mark.parametrize("step", ["disk_bytes", "jobs_held_open"])
def test_a_worker_that_starts_while_a_workspace_is_readied_for_deletion_keeps_its_home(
        tmp_path: Path, capsys, monkeypatch, step: str) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    real = getattr(job_cleanup, step)

    def starting(arg):
        if str(busy / "_work") in str(arg) and not (job_cleanup.PROC / "7").exists():
            runner_worker(job_cleanup.PROC, "7", comm="Runner.Worker",
                          argv=[str(busy / "bin" / "Runner.Worker")],
                          exe=busy / "bin" / "Runner.Worker", cwd=busy)
        return real(arg)

    monkeypatch.setattr(job_cleanup, step, starting)
    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (job_cleanup.PROC / "7").exists()
    assert (busy / "_work" / "repo").is_dir()
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy / "_work" / "repo")] == "worker-running"


def test_a_worker_that_starts_while_a_workspace_is_opened_for_deletion_keeps_its_home(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    nested = busy / "_work" / "repo" / "nested"
    nested.mkdir()
    os.utime(nested, (NOW - 48 * HOUR,) * 2)
    os.utime(nested.parent, (NOW - 48 * HOUR,) * 2)
    nested.chmod(0o555)
    real = os.chmod

    def chmod(path, *args, **kwargs):
        if str(path) == str(nested) and not (job_cleanup.PROC / "7").exists():
            runner_worker(job_cleanup.PROC, "7", comm="Runner.Worker",
                          argv=[str(busy / "bin" / "Runner.Worker")],
                          exe=busy / "bin" / "Runner.Worker", cwd=busy)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (job_cleanup.PROC / "7").exists()
    assert nested.is_dir() and nested.stat().st_mode & 0o777 == 0o555
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy / "_work" / "repo")] == "worker-running"


def test_runner_work_reports_a_sibling_gha_runner_home_not_owner(tmp_path: Path, capsys,
                                                                 monkeypatch) -> None:
    database(tmp_path, [])
    homes = runners(tmp_path, monkeypatch)
    sibling = runner_home(tmp_path / "gha-runner-1" / "actions-runner")
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)

    code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")

    assert code == 0, out
    assert (sibling / "_work" / "repo").is_dir()
    assert kept_lines(out, "runner-work") == {str(home): "not-owner"
                                              for home in (*homes, sibling)}


@pytest.mark.skipif(ROOT, reason="root reads a mode-000 directory")
def test_a_private_runner_home_keeps_only_itself(tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    busy, idle, listed = runners(tmp_path, monkeypatch)
    busy.chmod(0)
    try:
        code, out = prune(tmp_path, capsys, "--only", "runner-work", "-v")
    finally:
        busy.chmod(0o755)

    assert code == 0, out
    assert (busy / "_work" / "repo").is_dir()
    assert not (idle / "_work" / "repo").exists() and not (listed / "_work" / "repo").exists()
    assert kept_lines(out, "runner-work")[str(busy)] == "unreadable"


@pytest.mark.skipif(ROOT, reason="root reads a mode-000 directory")
@pytest.mark.parametrize("name", ["qa-scratch", "runner-work"])
def test_an_entry_whose_tree_cannot_be_read_is_not_proven_old(tmp_path: Path, capsys,
                                                              monkeypatch, name: str) -> None:
    database(tmp_path, [])
    if name == "qa-scratch":
        old = entry(wsl_prune.TMP / "factory-qa-lane" / "x", 80)
    else:
        old = runners(tmp_path, monkeypatch)[1] / "_work" / "repo"
    hidden = old / "hidden"
    hidden.mkdir()
    (hidden / "new").write_bytes(b"x")
    os.utime(hidden / "new", (NOW, NOW))
    for path in (hidden, old):
        os.utime(path, (NOW - 80 * HOUR, NOW - 80 * HOUR))
    hidden.chmod(0)
    try:
        code, out = prune(tmp_path, capsys, "--only", name, "-v")
    finally:
        if hidden.exists():
            hidden.chmod(0o700)

    assert code == 0, out
    assert (hidden / "new").is_file()
    assert kept_lines(out, name)[str(old)] == "unreadable"


BOTS = {"claude": "claude-bot", "codex": "codex-bot"}


def orch_host_machines(tmp_path: Path):
    config = machines(tmp_path, "pc", "box")
    return replace(config, orch_host="pc", devices=tuple(
        replace(device, harnesses=MappingProxyType(BOTS)) for device in config.devices))


def bot_home(tmp_path: Path, login: str) -> Path:
    return tmp_path / "homes" / login


def as_login(home: Path, argv: list[str], stdin: str = "") -> tuple[int, str]:
    held = os.environ["HOME"], sys.stdin
    os.environ["HOME"] = str(home)
    sys.stdin = StringIO(stdin)
    out = StringIO()
    try:
        with redirect_stdout(out):
            code = wsl_prune.main(argv, clock=lambda: NOW)
    finally:
        os.environ["HOME"], sys.stdin = held
    return code, out.getvalue()


def device_run(home: Path, *args: str) -> tuple[int, dict]:
    code, out = as_login(home, ["device", *args])
    said = wsl_prune._marked(out, wsl_prune.DEVICE_MARK)
    return code, json.loads(said) if said is not None else {}


class BotLogins:
    def __init__(self, tmp_path: Path, unreachable: frozenset[str] = frozenset()):
        self.tmp_path = tmp_path
        self.unreachable = unreachable
        self.calls: list[list[str]] = []
        self.one_login = threading.Lock()

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        with self.one_login:
            return self._call(argv, input)

    def _call(self, argv, input: bytes | None) -> Called:
        script = argv[-1]
        assert "./bin/orch prune device" in script, script
        self.calls.append(argv)
        login = argv[argv.index("-l") + 1]
        if login in self.unreachable:
            return Called(SSH_UNREACHABLE, "", "ssh: connect to host: Connection refused")
        last = shlex.split(script)[-1]
        if "--jobs-root" in script:
            flags = ["--jobs-root", last]
        else:
            flags = [*(["--dry-run"] if "--dry-run" in script else []),
                     *(["--active", last] if "--active" in script else [])]
        code, out = as_login(bot_home(self.tmp_path, login), ["device", *flags],
                             (input or b"").decode())
        return Called(code, out, "")


def run_bot_homes(tmp_path: Path, capsys, monkeypatch, *args: str,
                  logins: BotLogins | None = None, config=None) -> tuple[int, str, BotLogins]:
    config = config or orch_host_machines(tmp_path)
    monkeypatch.setattr(wsl_prune.health, "load_machines", lambda _: config)
    logins = logins or BotLogins(tmp_path)
    code = wsl_prune.main(
        ["run", *args, "--db", str(tmp_path / "orch.db"), "--machines", str(tmp_path / "m.yml")],
        clock=lambda: NOW, transport=logins, statvfs=statvfs(3, 3))
    return code, capsys.readouterr().out, logins


def qa_claude(home: Path) -> Path:
    return home / "factory-work" / "qa-claude"


def test_bot_homes_reach_each_orch_host_login_over_ssh_and_name_no_path(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [("run1", "t1", "running", None), ("q1", "t2", "queued", None),
                        ("done1", "t3", "done", OLD)])
    checkout = entry(qa_claude(bot_home(tmp_path, "codex-bot")) / "checkouts" / "o__a" / "main", 80)

    code, out, logins = run_bot_homes(tmp_path, capsys, monkeypatch, "--only", "bot-homes",
                                      "--dry-run")

    assert code == 0, out
    assert [(argv[argv.index("-l") + 1], argv[argv.index("--") + 1]) for argv in logins.calls] == [
        ("claude-bot", "pc-claude-bot"), ("codex-bot", "pc-codex-bot")]
    for argv in logins.calls:
        assert argv[-1].endswith(" orch-prune " + shlex.quote(str(FACTORY_ROOT)) + " q1,run1")
        assert """./bin/orch prune device --dry-run --active "$2"'""" in argv[-1]
    assert checkout.is_dir()
    assert freed(out, "bot-homes") == job_cleanup.disk_bytes([checkout]) > 0


def test_device_prunes_old_qa_claude_checkouts_then_mirrors_with_no_checkout_left(
        tmp_path: Path) -> None:
    root = qa_claude(tmp_path / "home")
    old = entry(root / "checkouts" / "o__a" / "main", 80)
    young = entry(root / "checkouts" / "o__b" / "main", 10)
    gone_mirror = entry(root / "repos" / "o__a.git", 15 * 24)
    used_mirror = entry(root / "repos" / "o__b.git", 15 * 24)
    young_mirror = entry(root / "repos" / "o__c.git", 13 * 24)
    receipt = entry(root / "launches" / "l1.json", 30 * 24, file=True)

    code, said = device_run(tmp_path / "home")

    assert code == 0
    qa = said["qa-claude"]
    assert qa["error"] is None
    assert set(qa["removed"]) == {str(old), str(gone_mirror)}
    assert qa["kept"] == {str(young): "young", str(used_mirror): "checkouts-left",
                          str(young_mirror): "young"}
    assert not old.exists() and not gone_mirror.exists()
    assert young.is_dir() and used_mirror.is_dir() and young_mirror.is_dir() and receipt.is_file()
    assert (root / "checkouts" / "o__a" / "main.lock").is_file()


def test_device_dry_run_counts_a_mirror_whose_checkouts_it_would_remove(tmp_path: Path) -> None:
    root = qa_claude(tmp_path / "home")
    checkout = entry(root / "checkouts" / "o__a" / "main", 80)
    mirror = entry(root / "repos" / "o__a.git", 15 * 24)

    code, said = device_run(tmp_path / "home", "--dry-run")

    assert code == 0
    assert set(said["qa-claude"]["removed"]) == {str(checkout), str(mirror)}
    assert checkout.is_dir() and mirror.is_dir()
    assert not (root / "checkouts" / "o__a" / "main.lock").exists()


def test_device_keeps_qa_claude_entries_whose_exec_lock_is_held(tmp_path: Path) -> None:
    root = qa_claude(tmp_path / "home")
    checkout = entry(root / "checkouts" / "o__a" / "main", 80)
    mirror = entry(root / "repos" / "o__b.git", 15 * 24)
    locks = [_claude_cloud_exec.checkout_lock_path(checkout),
             _claude_cloud_exec.cache_lock_path(mirror)]
    assert locks == [checkout.with_name("main.lock"), mirror.with_name("o__b.lock")]
    handles = [open(lock, "a") for lock in locks]
    try:
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, said = device_run(tmp_path / "home")
    finally:
        for handle in handles:
            handle.close()

    assert code == 0
    assert said["qa-claude"]["kept"] == {str(checkout): "lock-held", str(mirror): "lock-held"}
    assert checkout.is_dir() and mirror.is_dir()


def test_device_prunes_the_bot_caches_under_the_host_caps(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    npx = entry(home / ".npm" / "_npx" / "old", 8 * 24)
    fresh_npx = entry(home / ".npm" / "_npx" / "new", 24)
    stale = entry(home / ".cache" / "ms-playwright" / "chromium-1000", 8 * 24)
    newest = entry(home / ".cache" / "ms-playwright" / "chromium-1001", 8 * 24)
    deno = entry(home / ".cache" / "deno" / "deps", 1)
    measured_as(monkeypatch, 2 * GIB, deno)

    code, said = device_run(home)

    assert code == 0
    assert list(said) == ["qa-claude", "tmp", "npm", "playwright", "deno"]
    assert set(said["npm"]["removed"]) == {str(npx)}
    assert set(said["playwright"]["removed"]) == {str(stale)}
    assert set(said["deno"]["removed"]) == {str(deno)}
    assert fresh_npx.is_dir() and newest.is_dir()


def test_device_lists_only_its_own_trees_never_home_or_a_credential_dir(
        tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    for secret in (".ssh", ".claude", ".config/gh", ".codex"):
        entry(home / secret / "keys", 80)
    entry(qa_claude(home) / "checkouts" / "o__a" / "main", 80)
    entry(qa_claude(home) / "repos" / "o__a.git", 15 * 24)
    entry(qa_claude(home) / "launches" / "l1.json", 80, file=True)
    entry(home / ".npm" / "_npx" / "old", 8 * 24)
    entry(home / ".cache" / "ms-playwright" / "chromium-1000", 8 * 24)
    entry(home / ".cache" / "deno" / "deps", 1)
    allowed = [qa_claude(home) / "checkouts", qa_claude(home) / "repos", home / ".npm",
               home / ".cache" / "ms-playwright", home / ".cache" / "deno", wsl_prune.TMP,
               job_cleanup.PROC]
    listed: list[str] = []
    real_scandir, real_listdir = os.scandir, os.listdir

    def scandir(path="."):
        if not isinstance(path, int):
            listed.append(os.fspath(path))
        return real_scandir(path)

    def listdir(path="."):
        if not isinstance(path, int):
            listed.append(os.fspath(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)

    code, said = device_run(home)

    assert code == 0 and said["qa-claude"]["removed"]
    assert listed
    strays = [path for path in listed
              if not any(Path(path) == top or Path(path).is_relative_to(top) for top in allowed)]
    assert strays == []


def test_a_failed_bot_login_is_reported_and_the_other_logins_and_classes_go_on(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    checkout = entry(qa_claude(bot_home(tmp_path, "claude-bot")) / "checkouts" / "o__a" / "main", 80)
    logins = BotLogins(tmp_path, unreachable=frozenset({"codex-bot"}))

    code, out, _ = run_bot_homes(tmp_path, capsys, monkeypatch, "-v", logins=logins)

    assert code == 1, out
    assert [line.split()[1] for line in out.splitlines()
            if re.match(r"wsl-prune: \S+ +freed ", line)] == NAMES
    line = class_line(out, "bot-homes")
    assert "1 removed" in line and "failed: codex-bot@pc: ssh failed" in line
    assert not checkout.exists()
    assert f"wsl-prune: bot-homes removed claude-bot@pc qa-claude: {checkout} " in out


@pytest.mark.parametrize("link", ["", "checkouts", "repos"])
def test_device_refuses_a_symlinked_qa_claude_tree_without_listing_it(tmp_path: Path,
                                                                      link: str) -> None:
    root = qa_claude(tmp_path / "home")
    elsewhere = tmp_path / "elsewhere"
    target = entry(elsewhere / "checkouts" / "o__a" / "main", 80)
    entry(elsewhere / "repos" / "o__a.git", 15 * 24)
    if link:
        root.mkdir(parents=True)
        (root / link).symlink_to(elsewhere / link)
    else:
        root.parent.mkdir(parents=True)
        root.symlink_to(elsewhere)

    code, said = device_run(tmp_path / "home")

    assert code == 0
    assert said["qa-claude"]["removed"] == {}
    assert said["qa-claude"]["kept"] == {str(root / link) if link else str(root): "root-symlink"}
    assert target.is_dir()


def test_device_keeps_interrupted_checkout_staging_while_the_producer_holds_its_lock(
        tmp_path: Path) -> None:
    root = qa_claude(tmp_path / "home")
    main = root / "checkouts" / "o__a" / "main"
    staging = entry(main.with_name(".main.init"), 4 * 24)

    with _claude_cloud_exec._file_lock(_claude_cloud_exec.checkout_lock_path(main)):
        code, said = device_run(tmp_path / "home")

    assert code == 0
    assert said["qa-claude"]["kept"] == {str(staging): "lock-held"}
    assert staging.is_dir()


def test_qa_scratch_keeps_interrupted_checkout_staging_while_the_producer_holds_its_lock(
        tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    main = wsl_prune.TMP / "factory-qa-claude" / "checkouts" / "o__a" / "main"
    staging = entry(main.with_name(".main.init"), 4 * 24)

    with _claude_cloud_exec._file_lock(_claude_cloud_exec.checkout_lock_path(main)):
        code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert kept_lines(out, "qa-scratch") == {str(staging): "lock-held"}
    assert staging.is_dir()


def test_device_reclaims_checkouts_and_mirrors_whose_names_end_in_lock(tmp_path: Path) -> None:
    root = qa_claude(tmp_path / "home")
    checkout = entry(root / "checkouts" / "acme__demo.lock" / "main", 16 * 24)
    mirror = entry(root / "repos" / "acme__demo.lock.git", 16 * 24)
    branch = entry(root / "checkouts" / "o__a" / "release.lock", 80)

    code, said = device_run(tmp_path / "home", "--dry-run")

    assert code == 0
    assert set(said["qa-claude"]["removed"]) == {str(checkout), str(mirror), str(branch)}
    assert said["qa-claude"]["kept"] == {}


def test_qa_scratch_reclaims_a_checkout_whose_branch_ends_in_lock(tmp_path: Path,
                                                                 capsys) -> None:
    database(tmp_path, [])
    branch = entry(wsl_prune.TMP / "factory-qa-claude" / "checkouts" / "o__a" / "release.lock", 80)

    code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "-v")

    assert code == 0, out
    assert removed_keys(out, "qa-scratch") == {str(branch)}
    assert not branch.exists()


@pytest.mark.parametrize("link", [".npm", ".npm/_npx", ".cache", ".cache/ms-playwright",
                                  ".cache/deno", "factory-work"])
def test_device_refuses_a_relocated_cache_root_before_listing_it(tmp_path: Path, monkeypatch,
                                                                 link: str) -> None:
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    for path in (".npm/_npx/old", ".cache/ms-playwright/chromium-1000",
                 ".cache/ms-playwright/chromium-1001", ".cache/deno/deps",
                 "factory-work/qa-claude/checkouts/o__a/main"):
        entry(elsewhere / path, 30 * 24)
    entry(elsewhere / ".npm" / "_cacache", 1)
    (home / link).parent.mkdir(parents=True, exist_ok=True)
    (home / link).symlink_to(elsewhere / link)
    listed: list[str] = []
    real_scandir = os.scandir

    def scandir(path="."):
        if not isinstance(path, int):
            listed.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)

    code, said = device_run(home, "--dry-run")

    assert code == 0
    kept = {key: reason for result in said.values() for key, reason in result["kept"].items()}
    assert kept[str(home / link)] == "root-symlink"
    assert all(str(home / link) not in key for result in said.values()
               for key in result["removed"])
    assert [path for path in listed if Path(path).is_relative_to(home / link)
            or Path(path).is_relative_to(elsewhere)] == []


def sticky_tmp() -> Path:
    wsl_prune.TMP.mkdir(parents=True, exist_ok=True)
    wsl_prune.TMP.chmod(0o1777)
    return wsl_prune.TMP


def bound_socket(directory: Path, name: str, hours: float) -> Path:
    held = os.getcwd()
    os.chdir(directory)
    try:
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(name)
    finally:
        os.chdir(held)
    when = NOW - hours * HOUR
    os.utime(directory / name, (when, when))
    os.utime(directory, (when, when))
    return directory / name


def test_tmp_removes_entries_untouched_6h_and_keeps_young_system_socket_and_active_job(
        tmp_path: Path, capsys) -> None:
    database(tmp_path, [("abc123", "t1", "running", None), ("q1", "t2", "queued", None),
                        ("done1", "t3", "done", OLD)])
    tmp = sticky_tmp()
    stale = [entry(tmp / "pytest-of-x", 7), entry(tmp / "old.log", 7, file=True),
             entry(tmp / "orch-done1-x", 7)]
    young = entry(tmp / "fresh", 5)
    system = [entry(tmp / name, 80) for name in
              (".X11-unix", "systemd-private-x", "ssh-x", "tmux-1000", "orch-ssh-x")]
    nested = entry(tmp / "sockets", 80)
    bound_socket(nested, "s", 80)
    top = bound_socket(tmp, "agent.sock", 80)
    active = [entry(tmp / "job-abc123-work", 80), entry(tmp / "q1.tmp", 80, file=True)]
    unlisted = [entry(tmp / "x.lock", 80, file=True, size=0),
                entry(tmp / "factory-qa-lane" / "old", 80),
                entry(tmp / "factory-qa-lanes" / "old", 80)]
    size = job_cleanup.disk_bytes(stale)

    code, out = prune(tmp_path, capsys, "--only", "tmp", "-v")

    assert code == 0, out
    assert [line.split()[1] for line in out.splitlines()
            if re.match(r"wsl-prune: \S+ +freed ", line)] == ["tmp"]
    assert not any(os.path.lexists(path) for path in stale)
    assert all(os.path.lexists(path)
               for path in [young, *system, nested, top, *active, *unlisted])
    assert removed_keys(out, "tmp") == {str(path) for path in stale}
    assert kept_lines(out, "tmp") == {
        str(young): "young", **{str(path): "system" for path in system},
        str(nested): "socket", str(top): "socket",
        **{str(path): "active-job" for path in active}}
    assert freed(out, "tmp") == size > 0


def test_tmp_keeps_an_entry_a_process_holds_open(tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    tmp = sticky_tmp()
    held = entry(tmp / "held", 80)
    other = entry(tmp / "other", 80)
    holding(tmp_path, monkeypatch, open_file=held / "blob")

    code, out = prune(tmp_path, capsys, "--only", "tmp", "-v")

    assert code == 0, out
    assert held.is_dir() and not other.exists()
    assert kept_lines(out, "tmp") == {str(held): "held-open"}


def test_tmp_dry_run_measures_and_changes_no_mode(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    tmp = sticky_tmp()
    stale = entry(tmp / "stale", 80)
    entry(stale / "inner" / "blob", 80, file=True)
    os.utime(stale / "inner", (OLD, OLD))
    read_only(stale)
    before = snapshot(tmp)

    code, out = prune(tmp_path, capsys, "--only", "tmp", "--dry-run", "-v")

    assert code == 0, out
    assert snapshot(tmp) == before
    assert freed(out, "tmp") == job_cleanup.disk_bytes([stale]) > 0
    assert f"wsl-prune: tmp would remove {stale} " in out


def test_tmp_fails_and_deletes_nothing_when_active_jobs_are_unknown(tmp_path: Path, capsys,
                                                                     monkeypatch) -> None:
    database(tmp_path, [])
    stale = entry(sticky_tmp() / "stale", 80)

    def unreadable(db: Path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(job_cleanup, "read_jobs", unreadable)
    code, out = prune(tmp_path, capsys, "--only", "tmp")

    assert code == 1, out
    assert stale.is_dir()
    line = class_line(out, "tmp")
    assert "failed: " in line and "active jobs unknown" in line, line


def test_device_sweeps_its_own_tmp_entries_and_keeps_active_jobs(tmp_path: Path) -> None:
    tmp = sticky_tmp()
    stale = entry(tmp / "stale", 80)
    active = entry(tmp / "orch-abc-x", 80)
    size = job_cleanup.disk_bytes([stale])

    code, said = device_run(tmp_path / "home", "--active", "abc,def")

    assert code == 0
    assert said["tmp"] == {"removed": {str(stale): size}, "kept": {str(active): "active-job"},
                           "error": None}
    assert not stale.exists() and active.is_dir()


def test_device_tmp_fails_and_deletes_nothing_without_active_jobs(tmp_path: Path) -> None:
    stale = entry(sticky_tmp() / "stale", 80)

    code, said = device_run(tmp_path / "home")

    assert code == 0
    assert "active jobs unknown" in said["tmp"]["error"]
    assert stale.is_dir()


def bot_roots(tmp_path: Path) -> dict[str, Path]:
    return {login: tmp_path / "pc" / login / "work" for login in BOTS.values()}


def test_job_checkouts_run_orch_prune_device_over_each_bot_login(tmp_path: Path, capsys,
                                                                 monkeypatch) -> None:
    roots = bot_roots(tmp_path)
    folders = [job_folder(roots["claude-bot"], "done1"), job_folder(roots["codex-bot"], "done2")]
    database(tmp_path, [("done1", "t1", "done", OLD), ("done2", "t2", "done", OLD)])

    code, out, logins = run_bot_homes(tmp_path, capsys, monkeypatch, "--only", "job-checkouts",
                                      "-v")

    assert code == 0, out
    reached = {(argv[argv.index("-l") + 1], argv[argv.index("--") + 1]) for argv in logins.calls}
    assert reached == {(login, f"{device}-{login}") for device in ("pc", "box")
                       for login in BOTS.values()}
    for argv in logins.calls:
        assert """./bin/orch prune device --jobs-root "$2"'""" in argv[-1]
    assert not any(folder.exists() for folder in folders)
    assert "2 removed, 0 kept" in class_line(out, "job-checkouts")
    for login, job_id in (("claude-bot", "done1"), ("codex-bot", "done2")):
        assert re.search(rf"job-checkouts removed pc \S+ {re.escape(str(roots[login]))}: "
                         rf"{job_id} [1-9]\d* bytes", out), out


def test_job_checkouts_dry_run_over_bot_logins_measures_and_changes_nothing(
        tmp_path: Path, capsys, monkeypatch) -> None:
    roots = bot_roots(tmp_path)
    folders = [job_folder(roots["claude-bot"], "done1"), job_folder(roots["codex-bot"], "done2")]
    database(tmp_path, [("done1", "t1", "done", OLD), ("done2", "t2", "done", OLD)])
    before = {root: snapshot(root) for root in roots.values()}

    code, dry, _ = run_bot_homes(tmp_path, capsys, monkeypatch, "--only", "job-checkouts",
                                 "--dry-run")

    assert code == 0, dry
    assert {root: snapshot(root) for root in roots.values()} == before
    code, real, _ = run_bot_homes(tmp_path, capsys, monkeypatch, "--only", "job-checkouts")
    assert code == 0, real
    assert not any(folder.exists() for folder in folders)
    assert freed(dry, "job-checkouts") == freed(real, "job-checkouts") > 0


def test_prune_device_reports_nothing_for_a_root_without_jobs(tmp_path: Path) -> None:
    plan = Plan(frozenset({"done1"}), NOW, False)

    code, out = as_login(tmp_path / "home", ["device", "--jobs-root", str(tmp_path / "none")],
                         plan.to_json())

    assert code == 0
    report = job_cleanup.Report.parse(wsl_prune._marked(out, job_cleanup.MARK))
    assert (report.removed, report.kept, report.pruned) == ({}, {}, {})


def test_prune_device_rejects_a_bad_plan(tmp_path: Path, capsys) -> None:
    code, out = as_login(tmp_path / "home", ["device", "--jobs-root", str(tmp_path)], "{}")

    assert code == 2
    assert job_cleanup.MARK not in out
    assert "bad plan" in capsys.readouterr().err


def test_bot_logins_sharing_a_root_each_prune_their_own_jobs_without_not_owner_noise(
        tmp_path: Path, capsys, monkeypatch) -> None:
    config = orch_host_machines(tmp_path)
    config = replace(config, devices=(replace(config.devices[0],
                                              workdir_root=f"{tmp_path}/pc/shared/work"),))
    root = tmp_path / "pc" / "shared" / "work"
    folders = [job_folder(root, "a1"), job_folder(root, "b1")]
    database(tmp_path, [("a1", "t1", "done", OLD), ("b1", "t2", "done", OLD)])
    owners = {"a1": "claude-bot", "b1": "codex-bot"}
    real = job_cleanup._owner

    def owner(path: Path) -> int:
        login = owners.get(path.name.split(".", 1)[0])
        if login is None:
            return real(path)
        mine = os.environ["HOME"] == str(bot_home(tmp_path, login))
        return os.getuid() if mine else os.getuid() + 1

    monkeypatch.setattr(job_cleanup, "_owner", owner)
    code, out, logins = run_bot_homes(tmp_path, capsys, monkeypatch, "--only", "job-checkouts",
                                      "-v", config=config)

    assert code == 0, out
    assert {argv[argv.index("-l") + 1] for argv in logins.calls} == set(BOTS.values())
    assert not any(folder.exists() for folder in folders)
    assert "not-owner" not in out
    assert "2 removed, 0 kept" in class_line(out, "job-checkouts")


def test_tmp_keeps_an_entry_whose_file_a_process_runs_or_maps(tmp_path: Path, capsys,
                                                               monkeypatch) -> None:
    database(tmp_path, [])
    tmp = sticky_tmp()
    ran = entry(tmp / "ran", 7)
    mapped = entry(tmp / "mapped", 7)
    other = entry(tmp / "other", 7)
    proc = fake_proc(tmp_path / "busy", {"1": ("0", tmp_path / "busy")})
    process = add_process(proc, "2", "1", tmp_path)
    (process / "exe").symlink_to(ran / "blob")
    (process / "maps").write_text(
        "00400000-00452000 r-xp 00000000 08:02 173521 /usr/bin/true\n"
        f"7f00-7f01 r--p 00000000 08:02 173522 {mapped / 'blob'} (deleted)\n"
        "7ffd-7ffe rw-p 00000000 00:00 0 [stack]\n")
    monkeypatch.setattr(job_cleanup, "PROC", proc)

    code, out = prune(tmp_path, capsys, "--only", "tmp", "-v")

    assert code == 0, out
    assert ran.is_dir() and mapped.is_dir() and not other.exists()
    assert kept_lines(out, "tmp") == {str(ran): "held-open", str(mapped): "held-open"}


def test_tmp_leaves_a_docker_scratch_root_nested_under_tmp_to_qa_scratch(
        tmp_path: Path, capsys, monkeypatch) -> None:
    database(tmp_path, [])
    tmp = sticky_tmp()
    monkeypatch.setenv("ORCH_QA_DOCKER_WORK_ROOT", str(tmp / "custom" / "docker"))
    lane = entry(tmp / "custom" / "docker" / "lane", 7)
    os.utime(tmp / "custom" / "docker", (NOW - 7 * HOUR,) * 2)
    os.utime(tmp / "custom", (NOW - 7 * HOUR,) * 2)

    for dry in (["--dry-run"], []):
        code, out = prune(tmp_path, capsys, "--only", "qa-scratch", "--only", "tmp", "-v", *dry)

        assert code == 0, out
        assert (lane / "blob").is_file()
        assert kept_lines(out, "qa-scratch") == {str(lane): "young"}
        assert removed_keys(out, "tmp") == set() and kept_lines(out, "tmp") == {}


def test_tmp_keeps_wsl_system_entries_this_user_owns(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    tmp = sticky_tmp()
    system = [entry(tmp / name, 7) for name in ("snap-private-tmp", "wsl-session", ".wsl-session")]

    code, out = prune(tmp_path, capsys, "--only", "tmp", "-v")

    assert code == 0, out
    assert all(path.is_dir() for path in system)
    assert kept_lines(out, "tmp") == {str(path): "system" for path in system}


def test_prune_device_dry_run_flag_holds_a_live_plan_without_touching_the_checkout(
        tmp_path: Path) -> None:
    root = tmp_path / "work"
    job_folder(root, "demo")
    before = snapshot(root)
    plan = Plan(frozenset({"demo"}), NOW - 6 * HOUR, False, unlink_lock=True)

    code, out = as_login(tmp_path / "home", ["device", "--jobs-root", str(root), "--dry-run"],
                         plan.to_json())

    assert code == 0, out
    report = job_cleanup.Report.parse(wsl_prune._marked(out, job_cleanup.MARK))
    assert report.dry_run and set(report.removed) == {"demo"}
    assert snapshot(root) == before


@pytest.mark.parametrize("flags", [[], ["--dry-run"]], ids=["plan-dry", "plan-and-flag-dry"])
def test_prune_device_rejects_a_dry_run_finish_plan(tmp_path: Path, capsys, flags) -> None:
    root = tmp_path / "work"
    job_folder(root, "demo")
    before = snapshot(root)
    plan = {"finished": ["demo"], "cutoff": NOW - 6 * HOUR, "dry_run": True,
            "step": job_cleanup.FINISH}

    code, out = as_login(tmp_path / "home", ["device", "--jobs-root", str(root), *flags],
                         json.dumps(plan))

    assert code == 2
    assert job_cleanup.MARK not in out and "bad plan" in capsys.readouterr().err
    assert snapshot(root) == before


def test_prune_device_rejects_a_live_finish_plan_under_the_dry_run_flag(tmp_path: Path,
                                                                        capsys) -> None:
    root = tmp_path / "work"
    job_folder(root, "demo")
    before = snapshot(root)
    plan = Plan(frozenset({"demo"}), NOW - 6 * HOUR, False, job_cleanup.FINISH)

    code, out = as_login(tmp_path / "home", ["device", "--jobs-root", str(root), "--dry-run"],
                         plan.to_json())

    assert code == 2
    assert job_cleanup.MARK not in out and "bad plan" in capsys.readouterr().err
    assert snapshot(root) == before


def test_harnesses_sharing_one_login_and_root_count_a_checkout_once(tmp_path: Path, capsys,
                                                                     monkeypatch) -> None:
    config = orch_host_machines(tmp_path)
    config = replace(config, devices=(replace(config.devices[0], ssh_user="shared",
                                              workdir_root=f"{tmp_path}/pc/shared/work"),))
    folder = job_folder(tmp_path / "pc" / "shared" / "work", "done1")
    database(tmp_path, [("done1", "t1", "done", OLD)])

    code, dry, dry_logins = run_bot_homes(tmp_path, capsys, monkeypatch, "--only",
                                          "job-checkouts", "--dry-run", config=config)
    assert code == 0, dry
    assert folder.exists()
    code, real, real_logins = run_bot_homes(tmp_path, capsys, monkeypatch, "--only",
                                            "job-checkouts", config=config)

    assert code == 0, real
    assert not folder.exists()
    assert "1 removed, 0 kept" in class_line(dry, "job-checkouts")
    assert "1 removed, 0 kept" in class_line(real, "job-checkouts")
    assert freed(dry, "job-checkouts") == freed(real, "job-checkouts") > 0
    assert len(dry_logins.calls) == 1 and len(real_logins.calls) == 2
