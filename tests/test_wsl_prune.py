"""`orch prune run` (issue #2284): the WSL prune engine's classes, guards and report."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import job_cleanup, job_leftovers, scratch, state_backup, wsl_prune
from lib.job_cleanup import Plan
from lib.remote import SSH_UNREACHABLE, Called
from tests.test_job_cleanup import (
    HOUR,
    NOW,
    OLD,
    InProcessTransport,
    database,
    fake_proc,
    job_folder,
    machines,
    work_root,
)

pytestmark = pytest.mark.serial

SQLITE = b"SQLite format 3\x00"
GIB = 2**30


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setenv(state_backup.BACKUP_ENV, str(tmp_path / "backup" / "orch.db"))
    monkeypatch.setattr(job_cleanup, "PROC",
                        fake_proc(tmp_path / "fake", {"1": ("0", tmp_path / "fake")}))
    monkeypatch.setattr(wsl_prune.health, "load_machines", lambda _: machines(tmp_path, "pc"))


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


def test_classes_are_job_checkouts_then_db_copies(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    assert [c.name for c in wsl_prune.CLASSES] == ["job-checkouts", "db-copies"]
    code, out = prune(tmp_path, capsys)
    assert code == 0
    assert [line.split()[1] for line in out.splitlines()[1:-1]] == ["job-checkouts", "db-copies"]


def test_only_rejects_an_unknown_class(tmp_path: Path, capsys) -> None:
    database(tmp_path, [])
    code, _ = prune(tmp_path, capsys, "--only", "docker")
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
    assert re.fullmatch(r"wsl-prune: / used after 2\.50 GiB; classes freed \d+\.\d\d GiB", lines[3])
    assert len(lines) == 4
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


def remove(root: Path, relative: str, *, dry_run: bool = False, held: set[str] | None = None):
    return wsl_prune._remove(root, relative, dry_run=dry_run,
                             held=set() if held is None else held)


def test_remove_refuses_a_symlinked_root(tree: Path, tmp_path: Path) -> None:
    (tmp_path / "alias").symlink_to(tree)
    assert remove(tmp_path / "alias", "entry") == "root-symlink"
    assert (tree / "entry" / "deep" / "blob").is_file()


def test_remove_refuses_a_root_another_user_owns(tree: Path, monkeypatch) -> None:
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    assert remove(tree, "entry") == "not-owner"
    assert (tree / "entry" / "deep" / "blob").is_file()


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


def test_remove_keeps_everything_when_the_hold_scan_failed(tree: Path) -> None:
    assert wsl_prune._remove(tree, "entry", dry_run=False, held=None) == "held-scan-failed"
    assert (tree / "entry" / "deep" / "blob").is_file()


def test_remove_keeps_an_entry_a_process_works_in(tree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(job_cleanup, "PROC",
                        fake_proc(tmp_path / "busy", {"1": ("0", tree / "entry" / "deep")}))
    held = job_cleanup.jobs_held_open(tree)
    assert held == {"entry"}
    assert remove(tree, "entry", held=held) == "held-open"
    assert (tree / "entry" / "deep" / "blob").is_file()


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
    calls = []

    def read_jobs(db: Path):
        calls.append(db)
        if len(calls) > 1:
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
