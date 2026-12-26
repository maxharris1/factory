"""`orch cleanup` (issue #928): finished job checkouts go, logs and live jobs stay.

The end-to-end tests send the real ssh script through a transport that runs
it locally under `sh -c`, as sshd would on the device, so `orch cleanup
device` runs from this checkout's bin/orch against a fixture work root.
"""

from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType

import pytest

from lib import job_cleanup, job_leftovers, orchestrator_pull, remote, telemetry, waiter, worktrees
from lib.job_cleanup import UNREADABLE, JobRow, Plan, ReplayHome, ReplayReport, ReplayRow
from lib.machines_yml import Device, MachinesConfig
from lib.queue import SQLiteJobQueue
from lib.remote import SSH_UNREACHABLE, Called, RemoteTarget
from tests.conftest import GIT_MAINTENANCE_OFF_ENV
from tests.job_times_support import storing_bad_times

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
OLD = NOW - 3 * 86400
HOUR = 3600.0
DAY = 86400.0

FLOCK = """#!{python}
import fcntl, sys, time
args = sys.argv[1:]
wait = float(args[1]) if args[:1] == ["-w"] else None
fd = int(args[-1])
end = None if wait is None else time.monotonic() + wait
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if end is not None and time.monotonic() > end:
            sys.exit(1)
        time.sleep(0.02)
"""


@pytest.fixture(autouse=True)
def flock_on_path(tmp_path_factory, monkeypatch) -> None:
    """Linux has flock(1); a Mac without it gets this stand-in for `flock [-w s] fd`."""
    if shutil.which("flock"):
        return
    shim = tmp_path_factory.mktemp("flock-bin")
    (shim / "flock").write_text(FLOCK.format(python=sys.executable))
    (shim / "flock").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def no_ambient_replay_env(monkeypatch) -> None:
    monkeypatch.delenv("ORCH_REPLAY_ROOT", raising=False)
    monkeypatch.delenv("ORCH_REPLAY_RETENTION_DAYS", raising=False)


@pytest.fixture(autouse=True)
def no_ambient_git_identity(tmp_path_factory, monkeypatch) -> None:
    config = tmp_path_factory.mktemp("gitconfig") / "config"
    config.write_text("[user]\n\tuseConfigOnly = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                 "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)


def _this_test_and_its_descendants() -> set[str]:
    parent_of = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            parent_of[stat.parent.name] = stat.read_text().rsplit(")", 1)[1].split()[1]
        except OSError:
            continue
    family = {str(os.getpid())}
    for pid in parent_of:
        chain = []
        while pid in parent_of and pid not in family:
            chain.append(pid)
            pid = parent_of[pid]
        if pid in family:
            family.update(chain)
    return family


@pytest.fixture(autouse=True)
def _only_this_tests_processes(monkeypatch) -> None:
    real_mine = job_cleanup._mine

    def mine(process: Path) -> bool | None:
        found = real_mine(process)
        if job_cleanup.PROC != Path("/proc") or process.name in _this_test_and_its_descendants():
            return found
        return None if found is None else False

    monkeypatch.setattr(job_cleanup, "_mine", mine)


def device_path() -> str:
    return (f"{Path(sys.executable).parent}:{Path(shutil.which('flock')).parent}"
            ":/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")


DEVICE_ORCH = """import os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
from lib import job_cleanup
from lib.cli import main
job_cleanup.PROC = Path(os.environ["FAKE_PROC"])
sys.exit(main())
"""


class ShellTransport:
    def __init__(self, home: Path):
        self.home = home
        self.offline: set[str] = set()
        device = home / "shell-device"
        self.proc = fake_proc(device, {"1": ("0", device)})
        self.orch = device / "orch.py"
        self.orch.write_text(DEVICE_ORCH)

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        alias, script = argv[-2], argv[-1]
        if alias in self.offline:
            return Called(SSH_UNREACHABLE, "", "")
        assert script.count("./bin/orch") == 1, script
        done = subprocess.run(
            ["sh", "-c", script.replace("./bin/orch", str(self.orch))], input=input or b"",
            capture_output=True, timeout=timeout,
            env={"HOME": str(self.home), "PATH": device_path(), "FAKE_PROC": str(self.proc)},
        )
        return Called(done.returncode, done.stdout.decode(), done.stderr.decode())


class InProcessTransport:
    def __init__(self, root: Path, scan=job_cleanup.jobs_held_open):
        self.root = root
        self.scan = scan

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        report = job_cleanup.device_step(self.root, Plan.parse(input.decode()), scan=self.scan)
        return Called(0, f"{job_cleanup.MARK} {report.to_json()}\n", "")


def device_pass(root: Path, plan: Plan, scan=job_cleanup.jobs_held_open) -> job_cleanup.Report:
    hold = job_cleanup.device_step(root, plan, scan=scan)
    done = job_cleanup.device_step(
        root, Plan(frozenset(hold.held), plan.cutoff, False, job_cleanup.FINISH), scan=scan)
    return job_cleanup.Report(done.removed, {**hold.kept, **done.kept}, False)


def machines(tmp_path: Path, *names: str) -> MachinesConfig:
    return MachinesConfig(devices=tuple(
        Device(
            name=name,
            slot_max=2,
            harnesses=MappingProxyType({"claude": "claude-bot"}),
            tailscale_name=f"{name}.example.ts.net",
            local=False,
            enabled=True,
            workdir_root=f"{tmp_path}/{name}/{{bot}}/work",
            ssh_alias=f"{name}-{{bot}}",
            factory_root=str(ROOT),
        )
        for name in names
    ))


def work_root(tmp_path: Path, name: str = "pc") -> Path:
    return tmp_path / name / "claude-bot" / "work"


def database(tmp_path: Path, rows: list[tuple[str, str, str, float | str | bytes | None]],
             unhandled: frozenset[str] = frozenset(),
             recipients: dict[str, str] | None = None) -> Path:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: NOW)
    with storing_bad_times(SQLiteJobQueue(db, clock=lambda: NOW).connect()) as connection:
        for job_id, ticket, state, finished_at in rows:
            connection.execute(
                """
                INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient,
                    source_comment_id, timeout_seconds, generation, attempt, state,
                    created_at, last_activity_at, finished_at, failure_handled)
                VALUES (?, ?, 'Owner/Repo', ?, 'build', ?, 'c1', 60, 1, 1, ?, ?, ?, ?, ?)
                """,
                (job_id, job_id, ticket, (recipients or {}).get(job_id, "claude"), state, OLD,
                 OLD, finished_at,
                 0 if job_id in unhandled else 1),
            )
    return db


def age(path: Path, when: float) -> None:
    for root, directories, files in os.walk(path):
        for name in (*directories, *files):
            os.utime(os.path.join(root, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when), follow_symlinks=False)


def job_folder(root: Path, job_id: str, *, size: int = 64 * 1024, when: float = OLD) -> Path:
    jobs = root / "jobs"
    (root.parent / "outside").mkdir(parents=True, exist_ok=True)
    (root.parent / "outside" / "keep").write_text("outside the work root\n")
    folder = jobs / job_id
    (folder / "repo" / ".git").mkdir(parents=True)
    (folder / "repo" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (folder / "repo" / "node_modules" / "pkg").mkdir(parents=True)
    (folder / "repo" / "node_modules" / "pkg" / "blob").write_bytes(os.urandom(size))
    (folder / "repo" / "README").write_text("checkout\n")
    (folder / "repo" / "link").symlink_to(root.parent / "outside")
    readonly = folder / "repo" / "readonly"
    readonly.mkdir()
    (readonly / "f").write_text("x")
    readonly.chmod(0o500)
    (folder / "top-file").write_text("loose file\n")
    (folder / "top-link").symlink_to(root.parent / "outside")
    (folder / ".orch-worker.pid").write_text("123\n")
    (folder / ".orch-worker-abc.tree.pid").write_text("123 124\n")
    run = jobs / f"{job_id}.run" / "tag"
    run.mkdir(parents=True)
    (run / "log").write_text(f"log of {job_id}\n")
    (run / "handoff").write_text("ORCH-HANDOFF: 42\n")
    (run / "exit").write_text("0\n")
    (jobs / f"{job_id}.launched").write_text("launched\n")
    (jobs / f"{job_id}.brief.md").write_text("# brief\n")
    for path in (folder, jobs / f"{job_id}.run", jobs / f"{job_id}.launched",
                 jobs / f"{job_id}.brief.md"):
        age(path, when)
    return folder


def kept_files(root: Path, job_id: str) -> dict[str, bytes]:
    jobs = root / "jobs"
    paths = [jobs / f"{job_id}.launched", jobs / f"{job_id}.brief.md",
             *sorted((jobs / f"{job_id}.run").rglob("*"))]
    return {str(path): path.read_bytes() for path in paths if path.is_file()}


def du(path: Path) -> int:
    return int(subprocess.run(["du", "-s", "-B1", str(path)], capture_output=True, text=True,
                              check=True).stdout.split()[0])


def cleanup(argv: list[str], transport, capsys) -> tuple[int, str]:
    code = job_cleanup.main(argv, clock=lambda: NOW, transport=transport)
    return code, capsys.readouterr().out


def test_finished_checkout_goes_and_its_logs_and_records_stay(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "done1")
    jobs = root / "jobs"
    before = kept_files(root, "done1")
    records = {path.name: path.read_bytes() for path in folder.glob(".orch-worker*")}
    db = database(tmp_path, [("done1", "t1", "done", OLD)])
    outcomes = job_cleanup.run(db, machines(tmp_path, "pc"), ShellTransport(tmp_path),
                               now=NOW, grace_hours=6, dry_run=False)

    [(_, report)] = outcomes
    assert not isinstance(report, str), report
    assert set(report.removed) == {"done1"} and report.kept == {}
    assert not folder.exists()
    kept = root / "jobs-kept" / "done1"
    assert {path: (kept / Path(path).relative_to(jobs)).read_bytes() for path in before} == before
    assert {name: (kept / "done1" / name).read_bytes() for name in records} == records
    assert len(before) == 5 and len(records) == 2
    assert (root.parent / "outside" / "keep").exists()


def test_cli_backlog_pass_prints_a_summary_and_one_line_per_id(tmp_path: Path, capsys, monkeypatch) -> None:
    root = work_root(tmp_path)
    job_folder(root, "done1")
    db = database(tmp_path, [("done1", "t1", "done", OLD)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))

    code, out = cleanup(["run", "--backlog", "--db", str(db)], ShellTransport(tmp_path), capsys)

    assert code == 0
    summary, removed, replay = out.splitlines()
    assert summary.startswith(f"pc claude-bot {root}: removed 1 checkouts (")
    assert summary.endswith("kept 0")
    assert re.fullmatch(rf"pc claude-bot {root}: removed done1 \d+ bytes", removed), removed
    assert replay == "replay: removed 0 (0.00 GiB), kept 0"


def test_run_without_backlog_is_refused(tmp_path: Path, capsys) -> None:
    db = database(tmp_path, [])
    code = job_cleanup.main(["run", "--db", str(db)], clock=lambda: NOW)
    assert code == 2
    assert "--backlog" in capsys.readouterr().err


def test_device_refuses_a_plan_that_names_a_path(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(
        '{"finished": ["../../etc"], "cutoff": 0, "dry_run": false}'))
    assert job_cleanup.main(["device", "--root", str(tmp_path)]) == 2
    assert "bad plan" in capsys.readouterr().err


LIVE_CASES = {
    "queued": ([("j", "t1", "queued", None)], "live"),
    "claimed": ([("j", "t1", "running", None)], "live"),
    "running": ([("j", "t1", "running", None)], "live"),
    "retry-held by a queued retry": (
        [("j", "t1", "failed", OLD), ("retry", "t1", "queued", None)], "retry-held"),
    "retry-held by a running retry": (
        [("j", "t1", "failed", OLD), ("retry", "t1", "running", None)], "retry-held"),
    "cancelled then requeued": ([("j", "t1", "queued", None)], "live"),
    "failed, not yet handled by T6": ([("j", "t1", "failed", OLD)], "retry-held"),
}


@pytest.mark.parametrize("case", LIVE_CASES, ids=list(LIVE_CASES))
def test_live_or_retry_held_folder_is_never_removed(tmp_path: Path, case: str) -> None:
    rows, reason = LIVE_CASES[case]
    unhandled = frozenset({"j"}) if case.startswith("failed, not yet") else frozenset()
    root = work_root(tmp_path)
    folder = job_folder(root, "j")
    if case == "claimed":
        for record in folder.glob(".orch-worker*"):
            record.unlink()
        age(folder, OLD)
    contents = sorted(path.relative_to(folder) for path in folder.rglob("*"))
    db = database(tmp_path, rows, unhandled)

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert report.removed == {}
    assert report.kept == {"j": reason}
    assert sorted(path.relative_to(folder) for path in folder.rglob("*")) == contents


def test_failed_job_is_released_once_its_ticket_has_no_live_job(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    job_folder(root, "j")
    db = database(tmp_path, [("j", "t1", "failed", OLD), ("retry", "t1", "done", OLD),
                             ("other", "t2", "queued", None)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert set(report.removed) == {"j"}


def test_device_guards_keep_recent_held_and_unscannable_folders(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    for job_id in ("launched", "held", "free"):
        job_folder(root, job_id)
    jobs = root / "jobs"
    os.utime(jobs / "launched.launched", (NOW, NOW))
    plan = Plan(frozenset({"launched", "held", "free"}), NOW - 6 * HOUR, False)
    sleeper = subprocess.Popen(["sleep", "60"], cwd=jobs / "held" / "repo")
    try:
        report = device_pass(root, plan)
        assert (jobs / "held" / "repo" / "README").exists()
    finally:
        sleeper.kill()
        sleeper.wait()

    assert report.kept == {"launched": "claimed-since", "held": "held-open"}
    assert set(report.removed) == {"free"}
    job_folder(root, "free2")
    blind = device_pass(root, Plan(frozenset({"free2"}), NOW - 6 * HOUR, False),
                        scan=lambda _: None)
    assert blind.kept["free2"] == "cannot-scan" and blind.removed == {}
    assert (jobs / "free2" / "repo" / "README").exists()


def test_held_open_scan_sees_through_a_symlinked_work_root(tmp_path: Path) -> None:
    real = work_root(tmp_path)
    job_folder(real, "held")
    linked = tmp_path / "linked-work"
    linked.symlink_to(real)
    sleeper = subprocess.Popen(["sleep", "60"], cwd=real / "jobs" / "held" / "repo")
    try:
        report = device_pass(linked, Plan(frozenset({"held"}), NOW - 6 * HOUR, False))
    finally:
        sleeper.kill()
        sleeper.wait()

    assert report.kept == {"held": "held-open"} and report.removed == {}


def test_backlog_sweep_of_mixed_folders_removes_only_finished_checkouts(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    finished = {"done1": 300_000, "failed1": 200_000, "cancelled1": 100_000}
    for job_id, size in finished.items():
        job_folder(root, job_id, size=size)
    for job_id in ("running1", "held1", "stray1", "wt1", "recent1"):
        job_folder(root, job_id)
    (jobs / "wt1.json").write_text("not json")
    (jobs / "notes.txt").write_text("not a job folder")
    db = database(tmp_path, [
        ("done1", "t1", "done", OLD),
        ("failed1", "t2", "failed", OLD),
        ("cancelled1", "t3", "cancelled", OLD),
        ("running1", "t4", "running", None),
        ("held1", "t5", "failed", OLD),
        ("held1-retry", "t5", "queued", None),
        ("wt1", "t6", "done", OLD),
        ("recent1", "t7", "done", NOW - HOUR),
    ])
    snapshot = sorted(str(path.relative_to(jobs)) for path in jobs.rglob("*"))
    sizes = {job_id: du(jobs / job_id) for job_id in finished}
    config = machines(tmp_path, "pc")
    transport = ShellTransport(tmp_path)

    [(_, dry)] = job_cleanup.run(db, config, transport, now=NOW, grace_hours=6, dry_run=True)
    assert sorted(str(path.relative_to(jobs)) for path in jobs.rglob("*")) == snapshot

    [(target, report)] = job_cleanup.run(db, config, transport, now=NOW, grace_hours=6,
                                         dry_run=False)

    assert set(report.removed) == set(finished) == set(dry.removed)
    assert report.kept == dry.kept == {
        "running1": "live", "held1": "retry-held", "stray1": "unknown",
        "wt1": "worktree-record", "recent1": "recent",
    }
    assert not any((jobs / job_id).exists() for job_id in finished)
    freed = {job_id: sizes[job_id] - sum(
        path.lstat().st_blocks * 512 for path in (root / "jobs-kept" / job_id / job_id).rglob("*")
        if path.is_file()) for job_id in finished}
    assert report.removed == freed == dry.removed
    assert report.bytes_freed == sum(freed.values()) > sum(finished.values())
    for job_id in ("running1", "held1", "stray1", "wt1", "recent1"):
        assert (jobs / job_id / "repo" / "README").exists()
    assert (jobs / "notes.txt").exists()
    line = job_cleanup.summary(target, report)
    assert line.startswith(f"pc claude-bot {root}: removed 3 checkouts (")
    assert line.endswith("kept 5 (live 1, recent 1, retry-held 1, unknown 1, worktree-record 1)")
    assert "would remove 3" in job_cleanup.summary(target, dry)


def test_a_failing_target_does_not_stop_the_others(tmp_path: Path, capsys, monkeypatch) -> None:
    for name in ("pc", "mac"):
        job_folder(work_root(tmp_path, name), "done1")
    db = database(tmp_path, [("done1", "t1", "done", OLD)])
    monkeypatch.setattr(job_cleanup.health, "load_machines",
                        lambda _: machines(tmp_path, "pc", "mac"))
    transport = ShellTransport(tmp_path)
    transport.offline.add("pc-claude-bot")

    code, out = cleanup(["run", "--backlog", "--db", str(db)], transport, capsys)

    assert code == 1
    lines = out.splitlines()
    assert f"pc claude-bot {work_root(tmp_path, 'pc')}: failed: ssh failed" in lines
    assert any(line.startswith("mac claude-bot") and "removed 1" in line for line in lines)
    assert lines[-1] == (
        f"orch cleanup run: failed: pc claude-bot {work_root(tmp_path, 'pc')}: ssh failed")
    assert (work_root(tmp_path, "pc") / "jobs" / "done1" / "repo").exists()
    assert not (work_root(tmp_path, "mac") / "jobs" / "done1" / "repo").exists()


def test_a_crashed_pass_ends_with_the_exception_after_its_traceback(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    db = database(tmp_path, [("done1", "t1", "done", OLD)])

    def broken(_):
        raise RuntimeError("machines.yml\nis unreadable")

    monkeypatch.setattr(job_cleanup.health, "load_machines", broken)

    code = job_cleanup.main(["run", "--bot", "claude-bot", "--db", str(db)], clock=lambda: NOW)

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("Traceback (most recent call last):\n")
    assert captured.err.endswith(
        "orch cleanup run: failed: RuntimeError: machines.yml is unreadable\n")


class RequeueAndClaim:
    def __init__(self, root: Path, db: Path, job_id: str, *, when: str):
        self.device = InProcessTransport(root)
        self.queue = SQLiteJobQueue(db, clock=lambda: NOW)
        self.job_id = job_id
        self.when = when
        with self.queue.connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS job_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "job_id TEXT NOT NULL, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, "
                "action TEXT NOT NULL, recipient TEXT NOT NULL, event TEXT NOT NULL, "
                "detail TEXT NOT NULL, recorded_at REAL NOT NULL)")

    def claim(self) -> None:
        with self.queue.connect() as connection:
            assert self.queue.requeue(self.job_id, "answer-rejected:c1", connection=connection)
        claimed = self.queue.claim("claude")
        assert (claimed.id, claimed.state) == (self.job_id, "running")

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        hold = Plan.parse(input.decode()).step == job_cleanup.HOLD
        if hold and self.when == "before the hold":
            self.claim()
        said = self.device.call(argv, timeout=timeout, input=input)
        if hold and self.when == "after the hold":
            self.claim()
        return said


@pytest.mark.parametrize("when", ["before the hold", "after the hold"])
def test_a_job_claimed_after_the_host_read_keeps_its_folder(tmp_path: Path, when: str) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "j")
    contents = sorted(path.relative_to(folder) for path in folder.rglob("*"))
    db = database(tmp_path, [("j", "t1", "cancelled", OLD)])
    transport = RequeueAndClaim(root, db, "j", when=when)

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), transport,
                                    now=NOW, grace_hours=6, dry_run=False)

    assert job_cleanup.read_jobs(db)[0].state == "running"
    assert report.removed == {} and report.kept == {"j": "live"}
    assert sorted(path.relative_to(folder) for path in folder.rglob("*")) == contents
    assert not (root / "jobs" / "j.cleanup").exists()


def test_a_launch_after_the_confirming_read_gets_a_fresh_folder_the_finish_leaves(
    tmp_path: Path,
) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "j")
    jobs = root / "jobs"
    contents = sorted(path.relative_to(folder) for path in folder.rglob("*"))
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False)
    hold = job_cleanup.device_step(root, plan)
    assert hold.held == ("j",) and not (jobs / "j").exists()
    (jobs / "j").mkdir()
    (jobs / "j" / "new-run").write_text("work of the next run\n")

    done = job_cleanup.device_step(
        root, Plan(frozenset({"j"}), plan.cutoff, False, job_cleanup.FINISH))

    assert (jobs / "j" / "new-run").read_text() == "work of the next run\n"
    assert done.removed == {} and done.kept["j"].startswith("error: j was made again")
    aside = jobs / "j.cleanup"
    assert sorted(path.relative_to(aside) for path in aside.rglob("*")) == contents
    assert not (jobs / "j.gone").exists() and not (root / "jobs-kept").exists()


def test_a_folder_left_aside_by_an_interrupted_pass_is_settled_by_the_next(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    job_folder(root, "gone")
    job_folder(root, "back")
    jobs = root / "jobs"
    job_cleanup.device_step(root, Plan(frozenset({"gone", "back"}), NOW - 6 * HOUR, False))
    assert sorted(path.name for path in jobs.glob("*.cleanup")) == ["back.cleanup", "gone.cleanup"]
    db = database(tmp_path, [("gone", "t1", "done", OLD), ("back", "t2", "queued", None)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert set(report.removed) == {"gone"} and report.kept == {"back": "live"}
    assert (jobs / "back" / "repo" / "README").exists()
    assert not (jobs / "gone" / "repo").exists() and not list(jobs.glob("*.cleanup"))


NON_DUMPABLE = (
    "import ctypes, sys, time; "
    "assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0; "
    "print('ready', flush=True); time.sleep(60)"
)


def add_process(proc: Path, pid: str, parent: str, cwd: Path | None, *, name: str = "p",
                uid: int | None = None) -> Path:
    uid = os.getuid() if uid is None else uid
    process = proc / pid
    (process / "fd").mkdir(parents=True)
    (process / "cwd").symlink_to(cwd or proc)
    (process / "status").write_text(f"Name:\t{name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nVmSize:\t1 kB\n")
    (process / "stat").write_text(f"{pid} ({name}) S {parent} 1 1 0\n")
    if cwd is None:
        (process / "fd").chmod(0)
    return process


def fake_proc(tmp_path: Path, processes: dict[str, tuple[str, Path | None]]) -> Path:
    proc = tmp_path / "proc"
    for pid, (parent, cwd) in processes.items():
        add_process(proc, pid, parent, cwd)
    (proc / "self").symlink_to(proc / "1")
    return proc


ROOT_UID = 0 if os.getuid() else 1


def roots_init(tmp_path: Path) -> Path:
    proc = tmp_path / "proc"
    add_process(proc, "1", "0", tmp_path, name="systemd", uid=ROOT_UID)
    (proc / "self").symlink_to(proc / "1")
    return proc


def hidden_cwd(monkeypatch: pytest.MonkeyPatch, proc: Path) -> None:
    real_readlink = os.readlink

    def readlink(path, *args, **kwargs):
        link = Path(path)
        if link.name == "cwd" and not os.access(link.parent / "fd", os.R_OK):
            raise PermissionError("non-dumpable")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(job_cleanup, "PROC", proc)
    monkeypatch.setattr(job_cleanup, "runner_locks", lambda: True)


def unhide(proc: Path) -> None:
    for fd in proc.glob("*/fd"):
        fd.chmod(0o700)


def test_a_hidden_orphan_of_roots_init_keeps_every_folder_through_hold_and_finish(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = work_root(tmp_path)
    for job_id in ("held", "free"):
        job_folder(root, job_id)
    jobs = root / "jobs"
    proc = roots_init(tmp_path)
    hidden_cwd(monkeypatch, proc)
    named = frozenset({"held", "free"})
    try:
        add_process(proc, "11", "1", jobs / "held" / "repo")
        (proc / "11" / "fd").chmod(0)
        if os.access(proc / "11" / "fd", os.R_OK):
            pytest.skip("this user can read a directory with no permissions (root)")
        hold = job_cleanup.device_step(root, Plan(named, NOW - 6 * HOUR, False))
        assert hold.held == () and hold.kept == {"held": "held-open", "free": "held-open"}

        unhide(proc)
        shutil.rmtree(proc / "11")
        hold = job_cleanup.device_step(root, Plan(named, NOW - 6 * HOUR, False))
        assert hold.held == ("free", "held")
        add_process(proc, "11", "1", jobs / "held.cleanup" / "repo")
        (proc / "11" / "fd").chmod(0)
        done = job_cleanup.device_step(
            root, Plan(frozenset(hold.held), NOW - 6 * HOUR, False, job_cleanup.FINISH))
    finally:
        unhide(proc)

    assert done.removed == {} and done.kept == {"held": "held-open", "free": "held-open"}
    assert (jobs / "held" / "repo" / "README").exists()
    assert (jobs / "free" / "repo" / "README").exists()


@pytest.mark.parametrize("session", ["sshd", "sshd-session"])
def test_the_ssh_session_running_cleanup_does_not_hold_every_folder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str) -> None:
    root = work_root(tmp_path)
    for job_id in ("held", "free"):
        job_folder(root, job_id)
    jobs = root / "jobs"
    proc = roots_init(tmp_path)
    add_process(proc, "5", "1", tmp_path, name="sshd", uid=ROOT_UID)
    add_process(proc, "20", "5", None, name=session)
    add_process(proc, "21", "20", tmp_path, name="sh")
    add_process(proc, "22", "21", jobs / "held" / "repo", name="python3")
    add_process(proc, "30", "1", None, name="systemd")
    add_process(proc, "31", "30", None, name="(sd-pam)")
    hidden_cwd(monkeypatch, proc)
    try:
        if os.access(proc / "20" / "fd", os.R_OK):
            pytest.skip("this user can read a directory with no permissions (root)")
        assert job_cleanup.jobs_held_open(jobs) == {"held"}
        report = device_pass(root, Plan(frozenset({"held", "free"}), NOW - 6 * HOUR, False))
    finally:
        unhide(proc)

    assert set(report.removed) == {"free"} and report.kept == {"held": "held-open"}
    assert (jobs / "held" / "repo" / "README").exists()


def test_a_hidden_process_keeps_every_folder_and_does_not_stop_the_scan(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = work_root(tmp_path)
    for job_id in ("held", "free"):
        job_folder(root, job_id)
    jobs = root / "jobs"
    proc = fake_proc(tmp_path, {
        "1": ("0", tmp_path),
        "10": ("1", jobs / "held" / "repo"),
        "11": ("10", None),
        "12": ("1", None),
    })
    if os.access(proc / "11" / "fd", os.R_OK):
        pytest.skip("this user can read a directory with no permissions (root)")
    monkeypatch.setattr(job_cleanup, "PROC", proc)
    try:
        assert job_cleanup.jobs_held_open(jobs) == set(os.listdir(jobs))
        report = device_pass(root, Plan(frozenset({"held", "free"}), NOW - 6 * HOUR, False))
    finally:
        for pid in ("11", "12"):
            (proc / pid / "fd").chmod(0o700)

    assert report.removed == {} and report.kept == {"held": "held-open", "free": "held-open"}
    assert (jobs / "held" / "repo" / "README").exists()


@pytest.mark.parametrize("parents", [
    pytest.param({"1": "0", "10": "1", "11": "10"}, id="parent-outside-the-jobs-root"),
    pytest.param({"1": "0", "11": "1"}, id="parent-exited"),
])
def test_a_hidden_process_keeps_the_folder_no_readable_process_holds(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parents: dict[str, str]) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "held")
    proc = fake_proc(tmp_path, {
        pid: (parent, folder / "repo" if pid == "11" else tmp_path) for pid, parent in parents.items()
    })
    fd = proc / "11" / "fd"
    fd.chmod(0)
    real_readlink = os.readlink

    def readlink(path, *args, **kwargs):
        if Path(path) == proc / "11" / "cwd":
            raise PermissionError("non-dumpable")
        return real_readlink(path, *args, **kwargs)

    try:
        if os.access(fd, os.R_OK):
            pytest.skip("this user can read a directory with no permissions (root)")
        monkeypatch.setattr(job_cleanup, "PROC", proc)
        monkeypatch.setattr(job_cleanup, "runner_locks", lambda: True)
        monkeypatch.setattr(os, "readlink", readlink)
        report = device_pass(root, Plan(frozenset({"held"}), NOW - 6 * HOUR, False))
    finally:
        fd.chmod(0o700)

    assert report.removed == {} and report.kept == {"held": "held-open"}
    assert (folder / "repo" / "README").exists()


@pytest.mark.skipif(not Path("/proc/self/cwd").exists(), reason="needs Linux /proc")
def test_a_live_hidden_process_keeps_every_folder(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    for job_id in ("held", "free"):
        job_folder(root, job_id)
    jobs = root / "jobs"
    hidden = subprocess.Popen([sys.executable, "-c", NON_DUMPABLE], cwd=tmp_path,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert hidden.stdout.readline().strip() == "ready"
        try:
            os.readlink(f"/proc/{hidden.pid}/cwd")
            pytest.skip("this user can read a non-dumpable process's cwd (root or CAP_SYS_PTRACE)")
        except PermissionError:
            pass
        assert job_cleanup.jobs_held_open(jobs) == set(os.listdir(jobs))
        report = device_pass(root, Plan(frozenset({"held", "free"}), NOW - 6 * HOUR, False))
        assert hidden.poll() is None
    finally:
        hidden.kill()
        hidden.wait()

    assert report.removed == {} and report.kept == {"held": "held-open", "free": "held-open"}
    assert (jobs / "held" / "repo" / "README").exists()
    assert job_cleanup.jobs_held_open(jobs) == set()


@pytest.mark.parametrize("name, exits_in, reads_first", [
    ("python3", "_status", 1),
    ("sshd-session", "_parent", 0),
])
def test_a_process_that_exits_mid_scan_does_not_hold_every_folder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, exits_in: str,
        reads_first: int) -> None:
    root = work_root(tmp_path)
    job_folder(root, "free")
    proc = roots_init(tmp_path)
    add_process(proc, "21", "1", tmp_path, name="sh")
    add_process(proc, "22", "21", None, name=name)
    hidden_cwd(monkeypatch, proc)
    if os.access(proc / "22" / "fd", os.R_OK):
        pytest.skip("this user can read a directory with no permissions (root)")
    gone = proc / "22"
    step = getattr(job_cleanup, exits_in)
    reads = 0

    def exits_before(process: Path):
        nonlocal reads
        if process == gone and gone.exists():
            reads += 1
            if reads > reads_first:
                unhide(proc)
                shutil.rmtree(gone)
        return step(process)

    monkeypatch.setattr(job_cleanup, exits_in, exits_before)
    assert job_cleanup.jobs_held_open(root / "jobs") == set()
    assert not gone.exists()


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    **GIT_MAINTENANCE_OFF_ENV,
}
TAG = f"0123456789abcdef{os.getpid():016x}"


def wall_clock_days_ago(days: float = 3) -> float:
    return time.time() - days * 86400
WORKER = (
    'printf "%s %s\\n" "$(test -d .git && echo True || echo False)" '
    '"$(test -f README && echo True || echo False)" > "$1"'
)


class Runner:
    def __init__(self, tmp_path: Path, root: Path, job_id: str):
        self.tmp = tmp_path
        self.target = RemoteTarget("pc", "pc-claude-bot", "claude-bot", str(root), job_id, TAG)
        self.report = tmp_path / "worker-saw"
        origin = tmp_path / "origin.git"
        seed = tmp_path / "seed"
        for argv in (["init", "-q", "--bare", "-b", "main", str(origin)],
                     ["init", "-q", "-b", "main", str(seed)]):
            self.git(*argv)
        (seed / "README").write_text("checkout\n")
        self.git("-C", str(seed), "add", "README")
        self.git("-C", str(seed), "commit", "-q", "-m", "one")
        self.git("-C", str(seed), "push", "-q", str(origin), "HEAD:main")
        self.url = f"file://{origin}"

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], env={**os.environ, **GIT_ENV}, check=True,
                       capture_output=True)

    def sh(self, script: str, **options) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, timeout=60,
            env={"HOME": str(self.tmp), "PATH": device_path(), **GIT_ENV}, **options)

    def checkout_script(self) -> str:
        return remote.checkout_script(self.target, url=self.url, head=None, base_branch="main",
                                      branch=None, brief=False)

    def checkout(self) -> str:
        done = self.sh(self.checkout_script())
        assert done.returncode == 0, done.stderr
        return done.stdout

    def start(self) -> str:
        script = remote.start_script(self.target, ["/bin/sh", "-c", WORKER, "worker",
                                                   str(self.report)], {})
        done = self.sh(script, start_new_session=True)
        assert done.returncode == 0, done.stderr
        return self.report.read_text().strip()


def checkout_folder(tmp_path: Path, root: Path, job_id: str) -> Runner:
    runner = Runner(tmp_path, root, job_id)
    assert "new" in runner.checkout()
    jobs = root / "jobs"
    (jobs / f"{job_id}.launched").write_text("launched\n")
    for path in jobs.iterdir():
        age(path, wall_clock_days_ago())
    return runner


CLAIM_POINTS = ("before the hold", "between the hold and the reread", "after the reread")


class ClaimAndStart:
    def __init__(self, root: Path, db: Path, runner: Runner, *, when: str):
        self.device = InProcessTransport(root)
        self.claimer = RequeueAndClaim(root, db, runner.target.job_id, when=when)
        self.runner = runner
        self.when = when
        self.saw: str | None = None

    def claim_and_check_out(self) -> None:
        self.claimer.claim()
        assert "reused" in self.runner.checkout()

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        step = Plan.parse(input.decode()).step
        if (self.when, step) in (("before the hold", job_cleanup.HOLD),
                                 ("after the reread", job_cleanup.FINISH)):
            self.claim_and_check_out()
        said = self.device.call(argv, timeout=timeout, input=input)
        if self.when == "between the hold and the reread" and step == job_cleanup.HOLD:
            self.claim_and_check_out()
        if self.saw is None and (step == job_cleanup.HOLD) == (self.when != "after the reread"):
            self.saw = self.runner.start()
        return said


@pytest.mark.parametrize("when", CLAIM_POINTS)
def test_a_job_claimed_during_the_pass_keeps_its_checkout_and_its_worker_sees_it(
    tmp_path: Path, when: str
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    db = database(tmp_path, [("j", "t1", "cancelled", wall_clock_days_ago())])
    transport = ClaimAndStart(root, db, runner, when=when)

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), transport,
                                    now=time.time(), grace_hours=6, dry_run=False)

    assert transport.saw == "True True"
    assert (jobs / "j" / "README").read_text() == "checkout\n"
    assert not (jobs / "j.cleanup").exists()
    assert job_cleanup.read_jobs(db)[0].state == "running"
    assert report.removed == {} and report.kept["j"] in ("live", "recent", "claimed-since")


def hold_lock(path: Path, seconds: float, then_touch: Path | None = None) -> subprocess.Popen:
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, pathlib, sys, time\n"
         "lock = open(sys.argv[1], 'a'); fcntl.flock(lock, fcntl.LOCK_EX)\n"
         "print('locked', flush=True); time.sleep(float(sys.argv[2]))\n"
         "sys.argv[3] and pathlib.Path(sys.argv[3]).touch()\n",
         str(path), str(seconds), str(then_touch or "")],
        stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "locked"
    return holder


def test_device_shell_git_runs_without_auto_maintenance(tmp_path: Path) -> None:
    done = subprocess.run(["sh", "-c", "git config --get gc.auto"], capture_output=True, text=True,
                          env={"HOME": str(tmp_path), "PATH": device_path(), **GIT_ENV})
    assert done.stdout.strip() == "0"


def test_a_checkout_waits_while_cleanup_holds_the_job_lock(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    (jobs / "j").rename(jobs / "j.cleanup")

    with open(jobs / "j.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        checkout = subprocess.Popen(
            ["sh", "-c", runner.checkout_script()], stdout=subprocess.PIPE, text=True,
            env={"HOME": str(tmp_path), "PATH": device_path(), **GIT_ENV})
        time.sleep(0.5)
        assert checkout.poll() is None
        assert (jobs / "j.claimed").stat().st_mtime < wall_clock_days_ago(1) and not (jobs / "j").exists()
    out, _ = checkout.communicate(timeout=60)

    assert checkout.returncode == 0 and "reused" in out
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()
    assert (jobs / "j.claimed").stat().st_mtime > wall_clock_days_ago(1 / 24)


LOGGED_FLOCK = '#!/bin/sh\necho "$*" >> "$FLOCK_LOG"\nexec {flock} "$@"\n'


def wait_for(done: Callable[[], bool], what: str, seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, what
        time.sleep(0.01)


def lines(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.exists() else 0


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_a_claim_waiting_on_the_old_lock_relocks_the_new_one(tmp_path: Path, shell: str) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    log = tmp_path / "flock.log"
    logged = tmp_path / "flock"
    logged.write_text(LOGGED_FLOCK.format(flock=shutil.which("flock")))
    logged.chmod(0o755)
    path = jobs / "j.lock"

    with open(path, "a") as old:
        fcntl.flock(old, fcntl.LOCK_EX)
        claim = subprocess.Popen(
            [shell, "-c", f'd=$1; lk={logged}; {remote._CLAIM}', "claim", str(jobs / "j")],
            env={**os.environ, "FLOCK_LOG": str(log)})
        wait_for(lambda: lines(log) == 1, "the claim never waited on the old lock")
        path.unlink()
        with open(path, "a") as new:
            fcntl.flock(new, fcntl.LOCK_EX)
            old.close()
            wait_for(lambda: lines(log) == 2 or claim.poll() is not None,
                     "the claim neither relocked nor finished")
            assert not (jobs / "j.claimed").exists(), "claimed on the old inode"
            assert claim.poll() is None
        assert claim.wait(timeout=30) == 0

    assert (jobs / "j.claimed").exists() and path.exists()


def test_cleanup_relocks_when_the_lock_was_replaced(tmp_path: Path, monkeypatch) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    path = jobs / "j.lock"
    real_flock = fcntl.flock
    waits: list[int] = []
    entered: list[int] = []

    def flock(fd, operation):
        if threading.current_thread() is waiter:
            waits.append(os.fstat(fd.fileno()).st_ino)
        real_flock(fd, operation)

    def wait_then_enter() -> None:
        with job_cleanup._claim_lock(jobs, "j") as locked:
            assert locked
            entered.append(path.stat().st_ino)

    monkeypatch.setattr(job_cleanup.fcntl, "flock", flock)
    waiter = threading.Thread(target=wait_then_enter)
    with job_cleanup._claim_lock(jobs, "j"):
        old = path.stat().st_ino
        waiter.start()
        wait_for(lambda: len(waits) == 1, "the second holder never waited")
        path.unlink()
        new = open(path, "a")
        real_flock(new, fcntl.LOCK_EX)
    try:
        wait_for(lambda: len(waits) == 2 or bool(entered), "the second holder never woke")
        assert entered == [] and waits == [old, path.stat().st_ino]
    finally:
        new.close()
    waiter.join(timeout=30)

    assert entered == [waits[1]]


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_device_without_flock_keeps_every_named_folder(
    tmp_path: Path, monkeypatch, dry_run: bool
) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "j")
    monkeypatch.setattr(job_cleanup.shutil, "which", lambda name: None)

    hold = job_cleanup.device_step(root, Plan(frozenset({"j"}), NOW - 6 * HOUR, dry_run))

    assert hold.removed == {} and hold.kept == {"j": "cannot-lock"} and hold.held == ()
    assert (folder / "repo" / "README").exists() and not (root / "jobs" / "j.cleanup").exists()


def path_without_flock(tmp_path: Path, *, include_python: bool = True) -> str:
    name = "no-flock-bin" if include_python else "no-lock-bin"
    bin_dir = tmp_path / name
    bin_dir.mkdir(exist_ok=True)
    for tool in (
        "sh", "bash", "git", "cat", "mkdir", "grep", "touch", "mv", "rm",
        "ls", "sed", "tail", "lsof", "ps", "sleep", "env", "xargs", "tr", "cut",
        "sort", "find", "chmod", "rmdir", "awk", "id", "sysctl", "pgrep",
        "uname", "nproc", "taskset", "kill", "wc", "od", "pwd",
    ):
        found = shutil.which(tool)
        if found and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(found)
    if include_python and not (bin_dir / "python3").exists():
        (bin_dir / "python3").symlink_to(sys.executable)
    assert shutil.which("flock", path=str(bin_dir)) is None
    (tmp_path / ".bash_profile").write_text(f"export PATH={shlex.quote(str(bin_dir))}\n")
    return str(bin_dir)


def run_device_cli(tmp_path: Path, root: Path, plan: Plan, path: str) -> job_cleanup.Report:
    device = tmp_path / "cli-device"
    proc = device / "proc"
    orch = device / "orch.py"
    if not orch.exists():
        proc = fake_proc(device, {"1": ("0", device)})
        orch.write_text(DEVICE_ORCH)
    done = subprocess.run(
        [sys.executable, str(orch), "cleanup", "device", "--root", str(root)],
        input=plan.to_json(),
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
        env={"HOME": str(tmp_path), "PATH": path, "FAKE_PROC": str(proc)},
    )
    assert done.returncode == 0, done.stderr
    said = remote._marked(done.stdout, job_cleanup.MARK)
    assert said is not None, done.stdout
    return job_cleanup.Report.parse(said)


def test_cleanup_prunes_finished_jobs_without_the_flock_binary(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = job_folder(root, "done1")
    no_flock = path_without_flock(tmp_path)

    hold = run_device_cli(tmp_path, root, Plan(frozenset({"done1"}), NOW - 6 * HOUR, False), no_flock)
    assert hold.held == ("done1",) and hold.kept == {}
    finish = run_device_cli(
        tmp_path, root, Plan(frozenset(hold.held), NOW - 6 * HOUR, False, job_cleanup.FINISH), no_flock
    )

    assert set(finish.removed) == {"done1"} and finish.kept == {}
    assert not folder.exists()
    assert (root / "jobs-kept" / "done1" / job_leftovers.KEPT_JSON).exists()

    kept = job_folder(root, "kept1")
    no_lock = path_without_flock(tmp_path, include_python=False)
    blocked = run_device_cli(tmp_path, root, Plan(frozenset({"kept1"}), NOW - 6 * HOUR, False), no_lock)
    assert blocked.removed == {} and blocked.held == () and blocked.kept == {"kept1": "cannot-lock"}
    assert (kept / "repo" / "README").exists()


def test_cleanup_without_flock_keeps_held_and_reclaimed_jobs(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    finished = wall_clock_days_ago()
    held_folder = job_folder(root, "held", when=finished)
    reclaimed_folder = job_folder(root, "reclaimed", when=finished)
    no_flock = path_without_flock(tmp_path)

    hold_bin = tmp_path / "hold-touch-bin"
    hold_bin.mkdir()
    real_touch = shutil.which("touch")
    assert real_touch is not None
    (hold_bin / "touch").write_text(
        f'#!/bin/sh\necho holding\nIFS= read -r _\nexec {shlex.quote(real_touch)} "$@"\n'
    )
    (hold_bin / "touch").chmod(0o755)

    claim_cmd = f"d=$1; lk=$(command -v flock 2>/dev/null); {remote._CLAIM}"
    holder = subprocess.Popen(
        ["sh", "-c", claim_cmd, "claim", str(jobs / "held")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"HOME": str(tmp_path), "PATH": f"{hold_bin}:{no_flock}"},
    )
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline().strip() == "holding", holder.stderr.read()

        reclaim = subprocess.run(
            ["sh", "-c", claim_cmd, "claim", str(jobs / "reclaimed")],
            capture_output=True,
            text=True,
            timeout=60,
            env={"HOME": str(tmp_path), "PATH": no_flock},
        )
        assert reclaim.returncode == 0, reclaim.stderr

        plan = Plan(
            frozenset({"held", "reclaimed"}),
            time.time() - 6 * HOUR,
            False,
            finished_at={"held": finished, "reclaimed": finished},
        )
        report = run_device_cli(tmp_path, root, plan, no_flock)
    finally:
        if holder.stdin is not None and not holder.stdin.closed:
            holder.stdin.close()
        holder.wait(timeout=10)

    assert holder.returncode == 0
    assert report.removed == {} and report.held == ()
    assert report.kept == {"held": "lock-held", "reclaimed": "claimed-since"}
    assert (held_folder / "repo" / "README").exists()
    assert (reclaimed_folder / "repo" / "README").exists()


def test_claim_without_flock_waits_for_the_cleanup_lock(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    no_flock = path_without_flock(tmp_path)
    (jobs / "j").rename(jobs / "j.cleanup")

    with job_cleanup._claim_lock(jobs, "j") as locked:
        assert locked
        checkout = subprocess.Popen(
            ["sh", "-c", runner.checkout_script()],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={"HOME": str(tmp_path), "PATH": no_flock, **GIT_ENV},
        )
        time.sleep(0.5)
        assert checkout.poll() is None
        assert (jobs / "j.claimed").stat().st_mtime < wall_clock_days_ago(1)
        assert not (jobs / "j").exists() and (jobs / "j.cleanup").exists()
    out, err = checkout.communicate(timeout=60)

    assert checkout.returncode == 0, err
    assert "reused" in out
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()
    assert (jobs / "j.claimed").stat().st_mtime > wall_clock_days_ago(1 / 24)

    (jobs / "j").rename(jobs / "j.cleanup")
    age(jobs / "j.claimed", wall_clock_days_ago())
    start_cmd = remote.start_script(
        runner.target, ["/bin/sh", "-c", WORKER, "worker", str(runner.report)], {}
    )
    with job_cleanup._claim_lock(jobs, "j") as locked:
        assert locked
        start = subprocess.Popen(
            ["sh", "-c", start_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={"HOME": str(tmp_path), "PATH": no_flock, **GIT_ENV},
        )
        time.sleep(0.5)
        assert start.poll() is None
        assert (jobs / "j.claimed").stat().st_mtime < wall_clock_days_ago(1)
        assert not (jobs / "j").exists() and (jobs / "j.cleanup").exists()
    _, err = start.communicate(timeout=60)

    assert start.returncode == 0, err
    assert runner.report.read_text().strip() == "True True"
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()
    assert (jobs / "j.claimed").stat().st_mtime > wall_clock_days_ago(1 / 24)

    lock_path = jobs / "j.lock"
    (jobs / "j.claimed").unlink()
    with open(lock_path, "a") as old:
        fcntl.flock(old, fcntl.LOCK_EX)
        claim = subprocess.Popen(
            ["sh", "-c", f"d=$1; lk=$(command -v flock 2>/dev/null); {remote._CLAIM}",
             "claim", str(jobs / "j")],
            env={"HOME": str(tmp_path), "PATH": no_flock},
        )
        time.sleep(0.3)
        assert claim.poll() is None
        lock_path.unlink()
        with open(lock_path, "a") as new:
            fcntl.flock(new, fcntl.LOCK_EX)
            old.close()
            time.sleep(0.3)
            assert not (jobs / "j.claimed").exists(), "claimed on the unlinked lock inode"
            assert claim.poll() is None
        assert claim.wait(timeout=30) == 0
    assert (jobs / "j.claimed").exists() and lock_path.exists()


def test_cleanup_and_claim_ignore_relative_path_entries_for_locking(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    factory = tmp_path / "factory"
    (factory / ".venv" / "bin").mkdir(parents=True)
    (factory / ".venv" / "bin" / "python3").symlink_to(sys.executable)
    no_lock = path_without_flock(tmp_path, include_python=False)
    rel_only_path = f".venv/bin:{no_lock}"
    (tmp_path / ".bash_profile").write_text(f"export PATH={shlex.quote(rel_only_path)}\n")

    def scan_during_cleanup(scan_jobs: Path) -> set[str] | None:
        subprocess.run(
            ["sh", "-c", runner.checkout_script()],
            cwd=tmp_path,
            timeout=15,
            check=True,
            env={"HOME": str(tmp_path), "PATH": rel_only_path, **GIT_ENV},
        )
        return job_cleanup.jobs_held_open(scan_jobs)

    monkeypatch.chdir(factory)
    monkeypatch.setenv("PATH", rel_only_path)
    report = job_cleanup.device_step(
        root, Plan(frozenset({"j"}), time.time() - DAY, False), scan=scan_during_cleanup
    )
    assert report.removed == {} and report.held == () and report.kept == {"j": "cannot-lock"}
    assert (jobs / "j" / "README").exists()

    (factory / ".venv" / "bin" / "python3").unlink()
    rel_flock = factory / ".venv" / "bin" / "flock"
    rel_flock.write_text(FLOCK.format(python=sys.executable))
    rel_flock.chmod(0o755)
    (factory / "python3").symlink_to(sys.executable)
    for relative_path in (rel_only_path, f".:{no_lock}", f":{no_lock}"):
        monkeypatch.setenv("PATH", relative_path)
        assert not job_cleanup.runner_locks()

    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    for broken_py in (tmp_path / ".venv" / "bin" / "python3", factory / ".venv" / "bin" / "python3"):
        broken_py.write_text("#!/bin/sh\nexit 1\n")
        broken_py.chmod(0o755)
    rel_flock.unlink()
    no_flock = path_without_flock(tmp_path)
    shadowed_path = f".venv/bin:{no_flock}"
    (tmp_path / ".bash_profile").write_text(f"export PATH={shlex.quote(shadowed_path)}\n")

    monkeypatch.setenv("PATH", shadowed_path)
    assert job_cleanup.runner_locks()

    (jobs / "j").rename(jobs / "j.cleanup")
    age(jobs / "j.claimed", wall_clock_days_ago())
    with job_cleanup._claim_lock(jobs, "j") as locked:
        assert locked
        checkout = subprocess.Popen(
            ["sh", "-c", runner.checkout_script()],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={"HOME": str(tmp_path), "PATH": shadowed_path, **GIT_ENV},
        )
        time.sleep(0.5)
        assert checkout.poll() is None
        assert not (jobs / "j").exists() and (jobs / "j.cleanup").exists()
    out, err = checkout.communicate(timeout=60)
    assert checkout.returncode == 0 and "reused" in out, err
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()

    (jobs / "j").rename(jobs / "j.cleanup")
    age(jobs / "j.claimed", wall_clock_days_ago())
    start_cmd = remote.start_script(
        runner.target, ["/bin/sh", "-c", WORKER, "worker", str(runner.report)], {}
    )
    with job_cleanup._claim_lock(jobs, "j") as locked:
        assert locked
        start = subprocess.Popen(
            ["sh", "-c", start_cmd],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={"HOME": str(tmp_path), "PATH": shadowed_path, **GIT_ENV},
        )
        time.sleep(0.5)
        assert start.poll() is None
        assert not (jobs / "j").exists() and (jobs / "j.cleanup").exists()
    _, err = start.communicate(timeout=60)
    assert start.returncode == 0, err
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()


def test_a_claim_moves_a_set_aside_checkout_back_and_leaves_one_beside_a_present_folder(
    tmp_path: Path,
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    (jobs / "j").rename(jobs / "j.cleanup")

    assert "reused" in runner.checkout()
    assert (jobs / "j" / "README").exists() and not (jobs / "j.cleanup").exists()

    (jobs / "j.cleanup").mkdir()
    (jobs / "j.cleanup" / "stale").write_text("x")
    assert "reused" in runner.checkout()
    assert (jobs / "j.cleanup" / "stale").exists() and (jobs / "j" / "README").exists()


DEAD_BOOT = "00000000-0000-0000-0000-000000000000"
TAG = f"0123456789abcdef{os.getpid():016x}"


def snapshot(jobs: Path, job_id: str) -> dict[str, bytes | None]:
    paths = [jobs / job_id, *(jobs / job_id).rglob("*"),
             *(path for path in jobs.iterdir() if path.name.startswith(f"{job_id}."))]
    return {str(path.relative_to(jobs)): None if path.is_dir() or path.is_symlink()
            else path.read_bytes() for path in paths if ".tree.pid" not in path.name}


def finished_with_leftovers(root: Path, job_id: str, *, tag: str = TAG) -> Path:
    folder = job_folder(root, job_id)
    jobs = root / "jobs"
    (folder / ".orch-worker.pid").write_text(f"99999 {DEAD_BOOT}\n")
    (folder / f".orch-worker-{tag}.pid").write_text(
        f"99999 {DEAD_BOOT} {tag} Mon Jan  1 00:00:00 2024\n")
    (jobs / f"{job_id}.run" / tag).mkdir()
    (jobs / f"{job_id}.claimed").touch()
    (jobs / f"{job_id}.lock").touch()
    for path in (folder, *jobs.glob(f"{job_id}.*")):
        age(path, OLD - HOUR)
    return folder


def live_cases_unchanged(root: Path, job_id: str, reason: str,
                         rows: list[tuple[str, str, str, float | None]], tmp_path: Path,
                         scan=job_cleanup.jobs_held_open) -> None:
    jobs = root / "jobs"
    before = snapshot(jobs, job_id)
    db = database(tmp_path, rows)

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root, scan),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert report.removed == {} and report.kept == {job_id: reason}
    assert snapshot(jobs, job_id) == before
    assert not (root / "jobs-kept").exists()


def test_leftover_claimed_and_lock_from_the_jobs_own_run_do_not_block(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = finished_with_leftovers(root, "j")
    db = database(tmp_path, [("j", "t1", "done", OLD)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    jobs = root / "jobs"
    assert set(report.removed) == {"j"} and report.kept == {}
    assert not folder.exists()
    assert not (jobs / "j.claimed").exists() and not (jobs / "j.launched").exists()
    assert not (jobs / "j.lock").exists()


def test_a_collected_job_leaves_nothing_under_jobs(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    db = database(tmp_path, [("j", "t1", "done", OLD)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert set(report.removed) == {"j"}
    assert list((root / "jobs").iterdir()) == []


class PlanFromAnOlderHost(InProcessTransport):
    def __init__(self, root: Path):
        super().__init__(root)
        self.sent: list[dict] = []

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        sent = json.loads(input.decode())
        self.sent.append(sent)
        older = {key: value for key, value in sent.items() if key != "unlink_lock"}
        return super().call(argv, timeout=timeout, input=json.dumps(older).encode())


def test_a_plan_from_an_older_host_leaves_the_lock(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = finished_with_leftovers(root, "j")
    transport = PlanFromAnOlderHost(root)

    [(_, report)] = job_cleanup.run(database(tmp_path, DONE), machines(tmp_path, "pc"),
                                    transport, now=NOW, grace_hours=6, dry_run=False)

    assert set(report.removed) == {"j"} and not folder.exists()
    assert [path.name for path in (root / "jobs").iterdir()] == ["j.lock"]
    assert [(plan["step"], plan["unlink_lock"]) for plan in transport.sent] == [
        (job_cleanup.HOLD, True), (job_cleanup.FINISH, True)]


def no_process_holds(jobs: Path) -> set[str]:
    return set()


def test_a_finish_that_waited_out_another_finish_leaves_nothing_under_jobs(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    job_folder(root, "j")
    cutoff = NOW - 6 * HOUR
    hold = Plan(frozenset({"j"}), cutoff, False, unlink_lock=True)
    finish = Plan(frozenset({"j"}), cutoff, False, job_cleanup.FINISH, unlink_lock=True)
    assert job_cleanup.device_step(root, hold, scan=no_process_holds).held == ("j",)
    waiting = threading.Event()
    reports: dict[str, job_cleanup.Report] = {}
    real_flock, real_save = fcntl.flock, job_leftovers.save_work
    second = threading.Thread(target=lambda: reports.__setitem__(
        "second", job_cleanup.device_step(root, finish, scan=no_process_holds)))

    def flock(fd, operation):
        if threading.current_thread() is second:
            waiting.set()
        return real_flock(fd, operation)

    def save_while_the_second_waits(*args):
        second.start()
        assert waiting.wait(30), "the second finish never waited on the lock"
        return real_save(*args)

    monkeypatch.setattr(job_cleanup.fcntl, "flock", flock)
    monkeypatch.setattr(job_leftovers, "save_work", save_while_the_second_waits)
    reports["first"] = job_cleanup.device_step(root, finish, scan=no_process_holds)
    second.join(30)

    assert not second.is_alive() and set(reports["first"].removed) == {"j"}
    assert [path.name for path in jobs.iterdir()] == []


def test_a_lock_left_by_a_pass_that_stopped_after_retiring_goes_with_the_next_pass(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    finished_with_leftovers(root, "j")
    real_commit = job_leftovers.commit_record

    def commit_then_stop(*args) -> None:
        real_commit(*args)
        raise SystemExit(1)

    with monkeypatch.context() as stopping:
        stopping.setattr(job_leftovers, "commit_record", commit_then_stop)
        with pytest.raises(SystemExit):
            device_pass(root, Plan(frozenset({"j"}), NOW - 6 * HOUR, False, unlink_lock=True),
                        scan=no_process_holds)
    assert [path.name for path in jobs.iterdir()] == ["j.lock"]
    assert (root / "jobs-kept" / "j" / "kept.json").exists()

    [(_, report)] = job_cleanup.run(database(tmp_path, DONE), machines(tmp_path, "pc"),
                                    InProcessTransport(root, no_process_holds),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert report.kept == {}
    assert [path.name for path in jobs.iterdir()] == []


def test_a_lone_lock_another_pass_retired_first_is_not_unlinked_from_its_next_holder(
    tmp_path: Path, monkeypatch
) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    path = jobs / "j.lock"
    path.touch()
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False, unlink_lock=True)
    enumerated, retired, looked = threading.Event(), threading.Event(), threading.Event()
    claimant_holds = threading.Event()
    real_iterdir = Path.iterdir
    errors: list[BaseException] = []

    def open_after_retired(file, mode="r", *args, **kwargs):
        if threading.current_thread() is cleaner and Path(file) == path:
            enumerated.set()
            assert retired.wait(30), "the other pass never retired the lock"
            try:
                return open(file, mode, *args, **kwargs)
            finally:
                looked.set()
        return open(file, mode, *args, **kwargs)

    def iterdir_once_claimed(self):
        if threading.current_thread() is cleaner and self == jobs and retired.is_set():
            assert claimant_holds.wait(30), "the claimant never took the replacement"
        return real_iterdir(self)

    def first_pass() -> None:
        try:
            job_cleanup.device_step(tmp_path, plan, scan=no_process_holds)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(job_cleanup, "open", open_after_retired, raising=False)
    monkeypatch.setattr(Path, "iterdir", iterdir_once_claimed)
    cleaner = threading.Thread(target=first_pass)
    cleaner.start()
    assert enumerated.wait(30), "the first pass never reached the lone lock"
    job_cleanup.device_step(tmp_path, plan, scan=no_process_holds)
    assert not path.exists(), "the second pass did not retire the lone lock"
    retired.set()
    assert looked.wait(30), "the first pass never looked for the retired lock"
    with job_cleanup._claim_lock(jobs, "j") as first:
        assert first
        claimant_holds.set()
        cleaner.join(30)
        assert not cleaner.is_alive() and errors == []
        assert path.exists(), "the first pass unlinked a lock it never held"
        with job_cleanup._claim_lock(jobs, "j", wait=False) as second:
            assert not second, "a second holder entered on a different inode"


@pytest.mark.parametrize("case", ["held", "claimed", "not-named", "older-host", "dry-run"])
def test_a_lone_lock_stays_while_claimed_or_not_retired_by_the_plan(
    tmp_path: Path, case: str
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    jobs.mkdir(parents=True)
    (jobs / "j.lock").touch()
    if case == "claimed":
        (jobs / "j.claimed").touch()
    plan = Plan(frozenset() if case == "not-named" else frozenset({"j"}), NOW - 6 * HOUR,
                case == "dry-run", unlink_lock=case != "older-host")
    holder = hold_lock(jobs / "j.lock", 60) if case == "held" else None
    try:
        report = job_cleanup.device_step(root, plan, scan=no_process_holds)
    finally:
        if holder is not None:
            holder.kill()
            holder.wait()

    assert report.removed == {}
    assert "j.lock" in [path.name for path in jobs.iterdir()]


def stale_worktree(tmp_path: Path, root: Path, job_id: str = "j") -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (origin / "tracked.txt").write_text("original\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "initial"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    checkout = worktrees.prepare(root, job_id, "acme/widgets", head,
                                 url_template=str(origin), pid=dead_pid())
    jobs = root / "jobs"
    (jobs / f"{job_id}.claimed").touch()
    (jobs / f"{job_id}.lock").touch()
    return checkout.path


def make_work(folder: Path, work: str) -> None:
    if work == "uncommitted-edit":
        (folder / "tracked.txt").write_text("valuable uncommitted edit\n")
    elif work == "untracked-file":
        (folder / "notes.md").write_text("valuable new file\n")
    else:
        (folder / "tracked.txt").write_text("committed, never pushed\n")
        subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c",
                        "user.email=t@example.invalid", "commit", "-qam", "work"], check=True)


def age_job(root: Path, job_id: str) -> None:
    for path in (root / "jobs").glob(f"{job_id}*"):
        age(path, OLD - HOUR)


CLONE = Path("clones") / "acme" / "widgets.git"


def git_out(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def registered(root: Path) -> list[str]:
    return [line.removeprefix("worktree ") for line in
            git_out(root / CLONE, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ") and "/jobs/" in line]


def pinned(root: Path, ref: str = "refs/orch-kept/j") -> str:
    return git_out(root / CLONE, "rev-parse", "--verify", ref)


def collect_stale(tmp_path: Path, root: Path) -> job_cleanup.Report:
    age_job(root, "j")
    db = tmp_path / "orch.db"
    [(_, report)] = job_cleanup.run(db if db.exists() else database(tmp_path, DONE),
                                    machines(tmp_path, "pc"),
                                    InProcessTransport(root), now=NOW, grace_hours=6,
                                    dry_run=False)
    return report


def assert_retired(root: Path, report: job_cleanup.Report) -> None:
    jobs = root / "jobs"
    assert set(report.removed) == {"j"} and report.kept == {}
    assert not (jobs / "j").exists() and not (jobs / "j.json").exists()
    assert registered(root) == []


def test_a_dead_owners_worktree_with_an_unpushed_commit_is_retired_and_pinned(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    make_work(folder, "unpushed-commit")
    commit = git_out(folder, "rev-parse", "HEAD")

    assert_retired(root, collect_stale(tmp_path, root))

    assert pinned(root) == commit
    assert git_out(root / CLONE, "show", f"{commit}:tracked.txt") == "committed, never pushed"
    assert not (root / "jobs-kept" / "j" / "worktree.patch").exists()


def apply_to_a_fresh_worktree(tmp_path: Path, root: Path, start: str, patch: Path) -> Path:
    fresh = tmp_path / "fresh"
    git_out(root / CLONE, "worktree", "add", "-q", "--detach", str(fresh), start)
    git_out(fresh, "apply", "--check", str(patch))
    git_out(fresh, "apply", str(patch))
    return fresh


UNCOMMITTED = {
    "tracked-edit": ("tracked.txt", b"valuable uncommitted edit\n"),
    "untracked-file": ("notes.md", b"valuable new file\n"),
    "new-file-one-level-down": ("docs/plan.md", b"\x00binary\xffplan\n"),
}


@pytest.mark.parametrize("work", UNCOMMITTED)
def test_a_dead_owners_uncommitted_work_is_saved_as_a_patch_that_applies(
    tmp_path: Path, work: str
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    name, content = UNCOMMITTED[work]
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(content)

    assert_retired(root, collect_stale(tmp_path, root))

    patch = root / "jobs-kept" / "j" / "worktree.patch"
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start, patch)
    assert (fresh / name).read_bytes() == content
    assert git_out(root / CLONE, "for-each-ref", "refs/orch-kept/") == ""


def test_work_made_in_a_dead_owners_worktree_after_hold_is_saved_at_finish(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    age_job(root, "j")
    jobs = root / "jobs"
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False, finished_at={"j": OLD})
    assert job_cleanup.device_step(root, plan).held == ("j",)
    make_work(jobs / "j.cleanup", "uncommitted-edit")

    done = job_cleanup.device_step(
        root, Plan(frozenset({"j"}), plan.cutoff, False, job_cleanup.FINISH, {"j": OLD}))

    assert set(done.removed) == {"j"} and done.kept == {}
    assert not (jobs / "j.json").exists() and registered(root) == []
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start,
                                      root / "jobs-kept" / "j" / "worktree.patch")
    assert (fresh / "tracked.txt").read_text() == "valuable uncommitted edit\n"


def test_a_dead_owners_clean_worktree_is_retired_with_its_record(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    stale_worktree(tmp_path, root)

    assert_retired(root, collect_stale(tmp_path, root))

    jobs = root / "jobs"
    assert not (jobs / "j.claimed").exists()
    assert not (root / "jobs-kept" / "j" / "worktree.patch").exists()
    assert git_out(root / CLONE, "for-each-ref", "refs/orch-kept/") == ""


def stale_standalone(tmp_path: Path, root: Path, monkeypatch) -> Path:
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)
    (root / CLONE).parent.mkdir(parents=True)
    holder = hold_lock(root / CLONE.with_name("widgets.git.lock"), 60)
    try:
        folder = stale_worktree(tmp_path, root)
    finally:
        holder.kill()
        holder.wait()
    assert json.loads((root / "jobs" / "j.json").read_text())["standalone"] is True
    assert (folder / ".git").is_dir()
    return folder


def assert_standalone_retired(root: Path, report: job_cleanup.Report) -> None:
    jobs = root / "jobs"
    assert set(report.removed) == {"j"} and report.kept == {}
    assert not (jobs / "j").exists() and not (jobs / "j.json").exists()
    assert not (jobs / "j.git.lock").exists()
    assert not (root / CLONE).exists()


def test_a_dead_owners_standalone_checkout_with_an_unpushed_commit_is_retired_and_bundled(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    folder = stale_standalone(tmp_path, root, monkeypatch)
    make_work(folder, "unpushed-commit")
    commit = git_out(folder, "rev-parse", "HEAD")

    assert_standalone_retired(root, collect_stale(tmp_path, root))

    bundle = root / "jobs-kept" / "j" / worktrees.BUNDLE
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin"), str(fresh)], check=True)
    git_out(fresh, "bundle", "verify", str(bundle))
    git_out(fresh, "fetch", "-q", str(bundle), "HEAD")
    assert git_out(fresh, "rev-parse", "FETCH_HEAD") == commit
    assert git_out(fresh, "show", f"{commit}:tracked.txt") == "committed, never pushed"


def test_a_dead_owners_standalone_with_commits_only_on_a_local_branch_is_bundled(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    folder = stale_standalone(tmp_path, root, monkeypatch)
    start = git_out(folder, "rev-parse", "HEAD")
    git_out(folder, "switch", "-q", "-c", "wip")
    make_work(folder, "unpushed-commit")
    commit = git_out(folder, "rev-parse", "HEAD")
    git_out(folder, "checkout", "-q", "--detach", start)

    assert_standalone_retired(root, collect_stale(tmp_path, root))

    bundle = root / "jobs-kept" / "j" / worktrees.BUNDLE
    assert bundle.is_file(), "the commit on branch wip was deleted unsaved"
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin"), str(fresh)], check=True)
    git_out(fresh, "fetch", "-q", str(bundle), "refs/heads/wip")
    assert git_out(fresh, "rev-parse", "FETCH_HEAD") == commit


def test_a_dead_owners_clean_standalone_checkout_is_retired_with_its_record(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    stale_standalone(tmp_path, root, monkeypatch)

    assert_standalone_retired(root, collect_stale(tmp_path, root))

    assert not (root / "jobs-kept" / "j" / worktrees.BUNDLE).exists()
    assert not (root / "jobs-kept" / "j" / "worktree.patch").exists()


def test_a_requeued_job_retired_twice_keeps_both_pins_and_both_patches(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    make_work(folder, "unpushed-commit")
    (folder / "first.txt").write_text("first run\n")
    first = git_out(folder, "rev-parse", "HEAD")
    assert_retired(root, collect_stale(tmp_path, root))
    again = worktrees.prepare(root, "j", "acme/widgets", git_out(tmp_path / "origin", "rev-parse",
                              "HEAD"), url_template=str(tmp_path / "origin"), pid=dead_pid())
    (again.path / "tracked.txt").write_text("second run\n")
    subprocess.run(["git", "-C", str(again.path), "-c", "user.name=t", "-c",
                    "user.email=t@example.invalid", "commit", "-qam", "second"], check=True)
    (again.path / "second.txt").write_text("second run\n")
    second = git_out(again.path, "rev-parse", "HEAD")

    assert_retired(root, collect_stale(tmp_path, root))

    assert {pinned(root), pinned(root, "refs/orch-kept/j.1")} == {first, second}
    kept = root / "jobs-kept" / "j"
    patches = sorted(path.read_text() for path in kept.glob("worktree.patch*"))
    assert len(patches) == 2
    assert any("first run" in text for text in patches)
    assert any("second run" in text for text in patches)


def test_a_dead_owners_record_over_a_folder_that_is_not_its_worktree_keeps_it(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    stale_worktree(tmp_path, root, "other")
    finished_with_leftovers(root, "j")
    record = json.loads((root / "jobs" / "other.json").read_text())
    shutil.rmtree(root / "jobs" / "other")
    (root / "jobs" / "j.json").write_text(json.dumps({**record, "job_id": "j"}))
    age(root / "jobs" / "j.json", OLD - HOUR)

    live_cases_unchanged(root, "j", "worktree-record", DONE, tmp_path)


def orphan_record(tmp_path: Path, root: Path, owner: int) -> str:
    folder = stale_worktree(tmp_path, root)
    make_work(folder, "unpushed-commit")
    commit = git_out(folder, "rev-parse", "HEAD")
    shutil.rmtree(folder)
    record = root / "jobs" / "j.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "pid": owner}))
    (root / "jobs" / "j.claimed").unlink()
    return commit


def test_an_orphan_record_with_a_dead_owner_is_unlinked_and_its_commit_pinned(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    commit = orphan_record(tmp_path, root, dead_pid())

    report = collect_stale(tmp_path, root)

    assert report.removed == {"j": 0} and report.kept == {}
    assert list((root / "jobs").iterdir()) == []
    assert registered(root) == []
    assert pinned(root) == commit


def test_an_orphan_record_with_a_live_owner_is_kept(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    orphan_record(tmp_path, root, os.getpid())
    before = (root / "jobs" / "j.json").read_bytes()

    report = collect_stale(tmp_path, root)

    assert report.removed == {} and report.kept == {"j": "worktree-owner-live"}
    assert (root / "jobs" / "j.json").read_bytes() == before
    assert len(registered(root)) == 1


def test_an_orphan_record_the_plan_does_not_name_is_untouched(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    orphan_record(tmp_path, root, dead_pid())
    before = (root / "jobs" / "j.json").read_bytes()
    age_job(root, "j")

    [(_, report)] = job_cleanup.run(database(tmp_path, [("j", "t1", "running", None)]),
                                    machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert report.removed == {} and "j" not in report.kept
    assert (root / "jobs" / "j.json").read_bytes() == before
    assert len(registered(root)) == 1


def commit_in(folder: Path, text: str) -> str:
    (folder / "tracked.txt").write_text(text)
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c",
                    "user.email=t@example.invalid", "commit", "-qam", text], check=True)
    return git_out(folder, "rev-parse", "HEAD")


def survives_gc(root: Path, commit: str) -> bool:
    clone = root / CLONE
    git_out(clone, "reflog", "expire", "--expire=now", "--all")
    git_out(clone, "gc", "-q", "--prune=now")
    return subprocess.run(["git", "-C", str(clone), "cat-file", "-e", commit]).returncode == 0


def test_every_orphan_in_one_clone_keeps_its_commit_when_one_is_retired(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    commits = {"j": commit_in(stale_worktree(tmp_path, root), "j never pushed\n")}
    k = worktrees.prepare(root, "k", "acme/widgets", None,
                          url_template=str(tmp_path / "origin"), pid=dead_pid())
    commits["k"] = commit_in(k.path, "k never pushed\n")
    for job_id in commits:
        shutil.rmtree(root / "jobs" / job_id)
        age_job(root, job_id)
    database(tmp_path, [*DONE, ("k", "t2", "done", OLD)])

    report = collect_stale(tmp_path, root)

    assert set(report.removed) == {"j", "k"} and report.kept == {}
    assert {job_id: pinned(root, f"refs/orch-kept/{job_id}") for job_id in commits} == commits
    assert all(survives_gc(root, commit) for commit in commits.values())


def test_finishing_another_job_pins_a_missing_worktrees_unpushed_commit(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    commit = commit_in(stale_worktree(tmp_path, root), "never pushed\n")
    shutil.rmtree(root / "jobs" / "j")
    other = worktrees.prepare(root, "k", "acme/widgets", None,
                              url_template=str(tmp_path / "origin"), pid=dead_pid())

    assert worktrees.finish(other, lambda _: None)

    assert pinned(root) == commit and survives_gc(root, commit)


def test_staged_work_that_differs_from_the_working_file_is_saved(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    (folder / "tracked.txt").write_text("unique staged work\n")
    git_out(folder, "add", "tracked.txt")
    (folder / "tracked.txt").write_text("different working edit\n")

    assert_retired(root, collect_stale(tmp_path, root))

    kept = root / "jobs-kept" / "j"
    staged = apply_to_a_fresh_worktree(tmp_path, root, start, kept / "index.patch")
    assert (staged / "tracked.txt").read_text() == "unique staged work\n"
    shutil.rmtree(staged)
    git_out(root / CLONE, "worktree", "prune")
    working = apply_to_a_fresh_worktree(tmp_path, root, start, kept / "worktree.patch")
    assert (working / "tracked.txt").read_text() == "different working edit\n"


def hold_then_finish(root: Path, between: Callable[[], None]) -> job_cleanup.Report:
    age_job(root, "j")
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False, finished_at={"j": OLD})
    assert job_cleanup.device_step(root, plan, scan=lambda _: set()).held == ("j",)
    between()
    return job_cleanup.device_step(
        root, Plan(frozenset({"j"}), plan.cutoff, False, job_cleanup.FINISH, {"j": OLD}),
        scan=lambda _: set())


def test_gc_between_hold_and_finish_leaves_the_work_to_be_saved(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    commit = commit_in(folder, "never pushed\n")
    (folder / "notes.md").write_text("valuable uncommitted note\n")

    done = hold_then_finish(root, lambda: worktrees.gc(root, older_than_hours=0,
                                                         log=lambda _: None, now=NOW))

    assert set(done.removed) == {"j"} and done.kept == {}
    assert pinned(root) == commit
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start,
                                      root / "jobs-kept" / "j" / "worktree.patch")
    assert (fresh / "notes.md").read_text() == "valuable uncommitted note\n"


def test_a_set_aside_worktree_whose_record_vanished_is_kept(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    (folder / "notes.md").write_text("valuable uncommitted note\n")

    done = hold_then_finish(root, (root / "jobs" / "j.json").unlink)

    assert done.removed == {} and done.kept["j"].startswith("error:")
    assert (root / "jobs" / "j" / "notes.md").read_text() == "valuable uncommitted note\n"


def test_a_nested_repository_with_its_own_work_keeps_the_folder(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    nested = stale_worktree(tmp_path, root) / "nested"
    nested.mkdir()
    git_out(nested, "init", "-q")
    (nested / "work.txt").write_text("unique nested work\n")
    git_out(nested, "add", ".")
    git_out(nested, "-c", "user.name=t",
            "-c", "user.email=t@example.invalid", "commit", "-qm", "nested")

    report = collect_stale(tmp_path, root)

    assert report.removed == {} and report.kept["j"].startswith("error:")
    assert (root / "jobs" / "j" / "nested" / "work.txt").read_text() == "unique nested work\n"
    assert git_out(root / "jobs" / "j" / "nested", "log", "--format=%s") == "nested"
    assert (root / "jobs" / "j.json").exists()


def detour(folder: Path, text: str) -> str:
    start = git_out(folder, "rev-parse", "HEAD")
    commit = commit_in(folder, text)
    git_out(folder, "reset", "-q", "--hard", start)
    return commit


def stop_on_merge_conflict(folder: Path) -> str:
    incoming = detour(folder, "unique incoming merge work\n")
    commit_in(folder, "ours\n")
    merge = subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c",
                            "user.email=t@example.invalid", "merge", "--no-edit", incoming],
                           capture_output=True, text=True)
    assert merge.returncode == 1 and "CONFLICT" in merge.stdout, merge.stderr
    assert git_out(folder, "rev-parse", "MERGE_HEAD") == incoming
    return incoming


def conflicted_merge(folder: Path) -> str:
    stop_on_merge_conflict(folder)
    (folder / "tracked.txt").write_text("ours\n")
    return git_out(folder, "rev-parse", ":3:tracked.txt")


def resolved_merge(folder: Path) -> str:
    incoming = stop_on_merge_conflict(folder)
    git_out(folder, "add", "tracked.txt")
    assert git_out(folder, "ls-files", "--unmerged") == ""
    return incoming


def stopped_rebase(folder: Path) -> str:
    first = commit_in(folder, "first\n")
    later = commit_in(folder, "unique later work\n")
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t",
                    "-c", "user.email=t@example.invalid", "rebase", "-q",
                    "--exec", "false", "--force-rebase", f"{first}~1"], capture_output=True)
    assert (folder / "tracked.txt").read_text() == "first\n"
    return later


@pytest.mark.parametrize("state", [conflicted_merge, resolved_merge, stopped_rebase])
def test_index_or_operation_state_no_patch_holds_keeps_the_folder(
        tmp_path: Path, state) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    work = state(folder)

    report = collect_stale(tmp_path, root)

    assert report.removed == {} and report.kept["j"].startswith("error:")
    assert (root / "jobs" / "j.json").exists()
    assert git_out(root / "jobs" / "j", "cat-file", "-t", work) in ("blob", "commit")


def test_gc_keeps_a_clean_worktree_whose_rebase_holds_the_only_copy(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = git_out(folder, "rev-parse", "HEAD")
    later = commit_in(folder, "unique later work\n")
    git_out(folder, "-c", "sequence.editor=printf 'break\\n' >", "rebase", "-q", "-i", start)
    assert git_out(folder, "rev-parse", "HEAD") == start
    assert git_out(folder, "status", "--porcelain", "--untracked-files=all") == ""
    logged: list[str] = []

    worktrees.gc(root, older_than_hours=0, log=logged.append, now=NOW)

    assert folder.exists(), logged
    assert git_out(folder, "cat-file", "-t", later) == "commit"


def test_a_held_lock_keeps_the_folder_without_waiting(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    holder = hold_lock(root / "jobs" / "j.lock", 60)
    began = time.monotonic()
    try:
        live_cases_unchanged(root, "j", "lock-held", [("j", "t1", "done", OLD)], tmp_path)
    finally:
        holder.kill()
        holder.wait()
    assert time.monotonic() - began < 30


def test_an_unsure_worker_check_keeps_the_folder(tmp_path: Path, monkeypatch) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    seen = []
    monkeypatch.setattr(job_cleanup.remote, "worker_check_script",
                        lambda job_dir, tag: seen.append((job_dir, tag)) or "exit 3")
    live_cases_unchanged(root, "j", "worker-unsure", [("j", "t1", "done", OLD)], tmp_path)
    assert seen == [(str(root / "jobs" / "j"), TAG)]


@pytest.mark.skipif(sys.platform != "linux", reason="the Linux check reads /proc environments")
def test_a_live_tagged_worker_keeps_the_folder_on_linux(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    worker = subprocess.Popen(["sleep", "60"], cwd=tmp_path,
                              env={**os.environ, remote.TAG_ENV: TAG})
    try:
        live_cases_unchanged(root, "j", "worker-live", [("j", "t1", "done", OLD)], tmp_path)
    finally:
        worker.kill()
        worker.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="the Darwin check reads the start's record")
def test_a_live_recorded_worker_keeps_the_folder_on_darwin(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = finished_with_leftovers(root, "j")
    worker = subprocess.Popen(["sleep", "60"], cwd=tmp_path, start_new_session=True)
    try:
        boot = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True,
                              text=True, check=True).stdout.strip()
        started = " ".join(subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(worker.pid)], capture_output=True, text=True,
            check=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}).stdout.split())
        record = folder / f".orch-worker-{TAG}.pid"
        record.write_text(f"{worker.pid} {boot} {TAG} {started}\n")
        age(record, OLD - HOUR)
        live_cases_unchanged(root, "j", "worker-live", [("j", "t1", "done", OLD)], tmp_path)
    finally:
        worker.kill()
        worker.wait()


def test_a_worker_that_starts_between_hold_and_finish_keeps_the_folder(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False, finished_at={"j": OLD})
    hold = job_cleanup.device_step(root, plan)
    assert hold.held == ("j",)
    monkeypatch.setattr(job_cleanup.remote, "worker_check_script", lambda job_dir, tag: "exit 1")

    done = job_cleanup.device_step(
        root, Plan(frozenset({"j"}), plan.cutoff, False, job_cleanup.FINISH, {"j": OLD}))

    assert done.removed == {} and done.kept == {"j": "worker-live"}
    assert (jobs / "j" / "repo" / "README").exists() and not (jobs / "j.cleanup").exists()


def test_the_plan_carries_each_jobs_finish_time_to_the_device(tmp_path: Path) -> None:
    plan = Plan(frozenset({"a", "b"}), NOW, True, finished_at={"a": OLD, "b": OLD + 1},
                unlink_lock=True)
    assert Plan.parse(plan.to_json()) == plan
    legacy = Plan.parse(json.dumps({"finished": ["a"], "cutoff": NOW, "dry_run": False}))
    assert legacy.own_finish("a") == NOW and not legacy.unlink_lock
    with pytest.raises(ValueError):
        Plan.parse(json.dumps({"finished": ["a"], "cutoff": NOW, "dry_run": False,
                               "finished_at": {"../x": 1.0}}))


def dead_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


def test_a_dry_run_reports_a_held_lock_and_writes_nothing(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "held")
    job_folder(root, "free")
    jobs = root / "jobs"
    holder = hold_lock(jobs / "held.lock", 60)
    try:
        before = sorted(path.name for path in jobs.iterdir())
        dry = job_cleanup.device_step(
            root, Plan(frozenset({"held", "free"}), NOW - 6 * HOUR, True))
    finally:
        holder.kill()
        holder.wait()

    assert dry.kept == {"held": "lock-held"} and set(dry.removed) == {"free"}
    assert sorted(path.name for path in jobs.iterdir()) == before


def files_under(top: Path) -> list[str]:
    return sorted(Path(base, name).relative_to(top).as_posix()
                  for base, _, names in os.walk(top) for name in names)


def git_checkout(path: Path) -> None:
    (path / "src").mkdir(parents=True)
    (path / "README.md").write_bytes(os.urandom(64))
    (path / "src" / "x.py").write_bytes(os.urandom(64))
    for args in (["init", "-q", "-b", "main"], ["add", "README.md", "src/x.py"],
                 ["commit", "-qm", "one"]):
        subprocess.run(["git", "-C", str(path), *args], env={**os.environ, **GIT_ENV},
                       check=True, capture_output=True)


def write_random(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(256))
    return path.read_bytes()


@pytest.mark.parametrize("layout", ["remote", "local"])
def test_archive_mirrors_jobs_and_drops_the_trees(tmp_path: Path, layout: str) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    folder = jobs / "j"
    git_checkout(folder if layout == "remote" else folder / "repo")
    untracked = (["handoff.md", "gate.log", "prbody.md"] if layout == "remote"
                 else ["repo/handoff.md", "handoff.md"])
    originals = {f"j/{name}": write_random(folder / name) for name in untracked}
    record = folder / f".orch-worker-{TAG}.pid"
    record.write_text(f"99999 {DEAD_BOOT} {TAG} Mon Jan  1 00:00:00 2024\n")
    originals[f"j/{record.name}"] = record.read_bytes()
    for name in ("venv/bin/python", "interrogate-a/f"):
        write_random(folder / name)
    for name in (f"j.run/{TAG}/log", f"j.run/{TAG}/handoff", f"j.run/{TAG}/exit",
                 "j.brief.md", "j.launched"):
        originals[name] = write_random(jobs / name)
    for name in ("j.claimed", "j.lock"):
        (jobs / name).touch()
    for path in jobs.iterdir():
        age(path, OLD - HOUR)
    db = database(tmp_path, [("j", "t1", "done", OLD)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    assert set(report.removed) == {"j"} and report.kept == {}
    kept = root / "jobs-kept" / "j"
    check_lock = [f"j/.orch-worker-{TAG}.tree.pid.lock"] if sys.platform == "linux" else []
    archived = sorted([*originals, *check_lock])
    assert files_under(kept) == sorted([*archived, "kept.json"])
    assert {name: (kept / name).read_bytes() for name in originals} == originals
    assert not [path for path in (root / "jobs-kept").rglob("*")
                if path.name in ("README.md", "src", ".git", "venv")
                or path.name.startswith("interrogate-")]
    written = json.loads((kept / "kept.json").read_text())
    assert written["archived"] == archived
    assert (written["id"], written["finished_at"]) == ("j", OLD)
    assert written["removed_bytes"] == report.removed["j"]
    for name in ("j", "j.claimed", "j.launched", "j.gone", "j.cleanup", "j.lock"):
        assert not os.path.lexists(jobs / name), name


@pytest.mark.parametrize("layout", ["remote", "local"])
def test_scratch_trees_with_their_own_git_are_not_archived(tmp_path: Path, layout: str) -> None:
    root = work_root(tmp_path)
    folder = root / "jobs" / "j"
    checkout = folder if layout == "remote" else folder / "repo"
    git_checkout(checkout)
    subprocess.run(["git", "-C", str(checkout), "worktree", "add", "-q", "--detach",
                    str(folder / "interrogate-a"), "HEAD"],
                   env={**os.environ, **GIT_ENV}, check=True, capture_output=True)
    git_checkout(folder / "venv")
    for tree in ("interrogate-a", "venv"):
        write_random(folder / tree / "review.log")
    handoff = write_random(folder / "handoff.md")
    gone = folder.with_name("j.gone")
    folder.rename(gone)

    job_leftovers.retire(root, "j", gone, siblings=True, finished_at=OLD, removed_bytes=0)

    kept = root / "jobs-kept" / "j"
    assert files_under(kept) == ["j/handoff.md", "kept.json"]
    assert (kept / "j" / "handoff.md").read_bytes() == handoff
    assert json.loads((kept / "kept.json").read_text())["archived"] == ["j/handoff.md"]


def test_kept_json_is_written_last(tmp_path: Path, monkeypatch) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    monkeypatch.setattr(job_leftovers.scratch, "remove",
                        lambda path: f"could not remove {path}: refused")
    db = database(tmp_path, [("j", "t1", "done", OLD)])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False)

    kept = root / "jobs-kept" / "j"
    assert report.removed == {} and report.kept["j"].startswith("error:")
    assert (kept / "j" / "top-file").exists() and (kept / "j.run" / "tag" / "log").exists()
    assert not (kept / "kept.json").exists()
    assert (jobs / "j.gone").is_dir() and not (jobs / "j").exists()


def test_archiving_the_same_id_twice_keeps_both_copies(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    gone = jobs / "j.gone"
    written = {}
    for suffix in ("", ".1"):
        gone.mkdir(parents=True)
        written[f"j/handoff.md{suffix}"] = write_random(gone / "handoff.md")
        written[f"j.run{suffix}/tag/log"] = write_random(jobs / "j.run" / "tag" / "log")
        written[f"j.brief.md{suffix}"] = write_random(jobs / "j.brief.md")
        job_leftovers.archive(root, "j", gone, siblings=True)
        gone.rmdir()

    kept = root / "jobs-kept" / "j"
    assert files_under(kept) == sorted(written)
    assert {name: (kept / name).read_bytes() for name in written} == written


def test_a_cross_device_jobs_kept_keeps_the_folder_with_an_error(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    assert job_leftovers.cross_device(root) is None
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        found = real_stat(path, *args, **kwargs)
        if Path(path) != jobs:
            return found
        return os.stat_result((*found[:2], found.st_dev + 1, *found[3:]))

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", stat)
        away = job_leftovers.cross_device(root)
    assert away == f"error: {root} is on another device than {jobs}"

    monkeypatch.setattr(job_leftovers, "cross_device", lambda _: away)
    live_cases_unchanged(root, "j", away, [("j", "t1", "done", OLD)], tmp_path)
    assert not (jobs / "j.cleanup").exists() and not (jobs / "j.gone").exists()


def test_finish_refuses_to_commit_onto_an_existing_gone(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    before = snapshot(jobs, "j")
    plan = Plan(frozenset({"j"}), NOW - 6 * HOUR, False, finished_at={"j": OLD})
    assert job_cleanup.device_step(root, plan).held == ("j",)
    (jobs / "j.gone").mkdir()

    done = job_cleanup.device_step(
        root, Plan(frozenset({"j"}), plan.cutoff, False, job_cleanup.FINISH, {"j": OLD}))

    assert done.removed == {} and done.kept == {"j": "error: j.gone is still there"}
    assert snapshot(jobs, "j") == {**before, "j.gone": None}
    assert not (root / "jobs-kept").exists()


def test_an_open_file_under_run_keeps_the_folder(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    sleeper = subprocess.Popen(["sleep", "60"], cwd=jobs / "j.run" / TAG)
    try:
        report = device_pass(root, Plan(frozenset({"j"}), NOW - 6 * HOUR, False))
    finally:
        sleeper.kill()
        sleeper.wait()

    assert report.removed == {} and report.kept == {"j": "held-open"}
    assert (jobs / "j" / "repo" / "README").exists() and not (root / "jobs-kept").exists()


DONE = [("j", "t1", "done", OLD)]


def hold_for_the_test(stack: ExitStack, argv: list[str], **options) -> None:
    process = subprocess.Popen(argv, **options)
    stack.callback(process.wait)
    stack.callback(process.kill)


def no_flock(root, monkeypatch, stack):
    monkeypatch.setattr(job_cleanup.shutil, "which", lambda name: None)
    return DONE, job_cleanup.jobs_held_open


def lock_held(root, monkeypatch, stack):
    holder = hold_lock(root / "jobs" / "j.lock", 60)
    stack.callback(holder.wait)
    stack.callback(holder.kill)
    return DONE, job_cleanup.jobs_held_open


def claimed_since(root, monkeypatch, stack):
    os.utime(root / "jobs" / "j.claimed", (OLD + HOUR, OLD + HOUR))
    return DONE, job_cleanup.jobs_held_open


def worktree_record(root, monkeypatch, stack):
    (root / "jobs" / "j.json").write_text("{not json")
    return DONE, job_cleanup.jobs_held_open


def worktree_owner_live(root, monkeypatch, stack):
    (root / "jobs" / "j.json").write_text(json.dumps({"job_id": "j", "pid": os.getpid()}))
    age(root / "jobs" / "j.json", OLD)
    return DONE, job_cleanup.jobs_held_open


def worker_exits(code: int):
    def arrange(root, monkeypatch, stack):
        monkeypatch.setattr(job_cleanup.remote, "worker_check_script",
                            lambda job_dir, tag: f"exit {code}")
        return DONE, job_cleanup.jobs_held_open
    return arrange


def held_open(root, monkeypatch, stack):
    hold_for_the_test(stack, ["sleep", "60"], cwd=root / "jobs" / "j" / "repo")
    return DONE, job_cleanup.jobs_held_open


def cannot_scan(root, monkeypatch, stack):
    return DONE, lambda _: None


def rows(*given):
    return lambda root, monkeypatch, stack: (list(given), job_cleanup.jobs_held_open)


PART_1_GUARDS = {
    "cannot-lock": no_flock,
    "lock-held": lock_held,
    "claimed-since": claimed_since,
    "worktree-record": worktree_record,
    "worktree-owner-live": worktree_owner_live,
    "worker-live": worker_exits(1),
    "worker-unsure": worker_exits(3),
    "held-open": held_open,
    "cannot-scan": cannot_scan,
    "live": rows(("j", "t1", "running", None)),
    "recent": rows(("j", "t1", "done", NOW - HOUR)),
    "retry-held": rows(("j", "t1", "failed", OLD), ("retry", "t1", "queued", None)),
    "unknown": rows(),
}


@pytest.mark.parametrize("guard", PART_1_GUARDS, ids=list(PART_1_GUARDS))
def test_every_part_1_guard_keeps_its_folder_and_archives_nothing(
    tmp_path: Path, monkeypatch, guard: str
) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    with ExitStack() as stack:
        given, scan = PART_1_GUARDS[guard](root, monkeypatch, stack)
        live_cases_unchanged(root, "j", guard, given, tmp_path, scan)


def old_gone_beside(root: Path) -> Path:
    gone = root / "jobs" / "j.gone"
    (gone / "handoff.md").parent.mkdir(parents=True)
    (gone / "handoff.md").write_text("old handoff\n")
    return gone


def current_run(jobs: Path) -> dict[str, bytes | None]:
    return {name: content for name, content in snapshot(jobs, "j").items()
            if not name.startswith("j.gone")}


@pytest.mark.parametrize("guard", PART_1_GUARDS, ids=list(PART_1_GUARDS))
def test_every_part_1_guard_keeps_a_later_checkout_beside_an_old_gone(
    tmp_path: Path, monkeypatch, guard: str
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    finished_with_leftovers(root, "j")
    old_gone_beside(root)
    with ExitStack() as stack:
        given, scan = PART_1_GUARDS[guard](root, monkeypatch, stack)
        before = current_run(jobs)

        [(_, report)] = job_cleanup.run(database(tmp_path, given), machines(tmp_path, "pc"),
                                        InProcessTransport(root, scan), now=NOW,
                                        grace_hours=6, dry_run=False)

    assert report.kept == {"j": guard}
    assert current_run(jobs) == before
    kept = root / "jobs-kept" / "j"
    assert not kept.exists() or not any(path.name.startswith("j.") for path in kept.iterdir())


def test_finishing_an_old_gone_leaves_a_later_run_held_open_by_a_process(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    old_gone_beside(root)
    current = jobs / "j"
    subprocess.run(["sh", "-c", "d=$1; lk=$(command -v flock); " + remote._CLAIM,
                    "claim", str(current)], check=True)
    (current / "repo").mkdir(parents=True)
    (current / "repo" / "source").write_text("new checkout\n")
    reader = jobs / "j.run" / "log-reader"
    reader.mkdir(parents=True)
    with ExitStack() as stack:
        hold_for_the_test(stack, ["sleep", "60"], cwd=reader)
        finished = time.time()
        [(_, report)] = job_cleanup.run(database(tmp_path, [("j", "t1", "done", finished)]),
                                        machines(tmp_path, "pc"), InProcessTransport(root),
                                        now=finished + 1, grace_hours=0, dry_run=False)

        assert report.kept == {"j": "held-open"}
        assert (current / "repo" / "source").read_text() == "new checkout\n"
        assert reader.is_dir() and (jobs / "j.claimed").exists()
        assert not (jobs / "j.gone").exists()
        assert (root / "jobs-kept" / "j" / job_leftovers.KEPT_JSON).exists()


class Crash(BaseException):
    pass


def crash_at(point: str) -> tuple[object, str, Callable]:
    real_archive, real_remove, real_rename = (
        job_leftovers.archive, job_leftovers.scratch.remove, os.rename)
    renames = []

    def at_once(*args, **kwargs):
        raise Crash

    def after(real):
        def call(*args, **kwargs):
            real(*args, **kwargs)
            raise Crash
        return call

    def on_the_gone_folder(crash):
        def call(path, *args, **kwargs):
            if path.name.endswith(job_leftovers.GONE):
                return crash(path, *args, **kwargs)
            return real_remove(path, *args, **kwargs)
        return call

    def on_the_third_rename(source, target):
        renames.append(source)
        if len(renames) == 3:
            raise Crash
        real_rename(source, target)

    return {
        "after the rename": (job_leftovers, "archive", at_once),
        "partway through the archive": (job_leftovers.os, "rename", on_the_third_rename),
        "after the archive": (job_leftovers, "archive", after(real_archive)),
        "after .claimed is deleted": (job_leftovers.scratch, "remove",
                                      on_the_gone_folder(at_once)),
        "after the folder is deleted": (job_leftovers.scratch, "remove",
                                        on_the_gone_folder(after(real_remove))),
    }[point]


CRASH_POINTS = ("after the rename", "partway through the archive", "after the archive",
                "after .claimed is deleted", "after the folder is deleted")


def collect(root: Path, rows) -> job_cleanup.Report:
    [(_, report)] = job_cleanup.run(database(root.parent, rows), machines(root.parent.parent, "pc"),
                                    InProcessTransport(root), now=NOW, grace_hours=6,
                                    dry_run=False)
    return report


def crash_while_finishing(root: Path, point: str, monkeypatch,
                          finished_at: float = OLD, cutoff: float = NOW - 6 * HOUR) -> None:
    plan = Plan(frozenset({"j"}), cutoff, False, finished_at={"j": finished_at})
    assert job_cleanup.device_step(root, plan).held == ("j",)
    with monkeypatch.context() as patched:
        patched.setattr(*crash_at(point))
        with pytest.raises(Crash):
            job_cleanup.device_step(root, Plan(frozenset({"j"}), cutoff, False,
                                               job_cleanup.FINISH, {"j": finished_at}))


def archived(root: Path) -> dict[str, bytes]:
    kept = root / "jobs-kept" / "j"
    return {name: (kept / name).read_bytes() for name in files_under(kept)
            if name != job_leftovers.KEPT_JSON}


@pytest.mark.parametrize("point", CRASH_POINTS)
def test_a_crash_after_the_commit_point_is_finished_by_the_next_pass(
    tmp_path: Path, monkeypatch, point: str
) -> None:
    reference = work_root(tmp_path / "reference")
    finished_with_leftovers(reference, "j")
    assert set(collect(reference, DONE).removed) == {"j"}
    root = work_root(tmp_path / "crashed")
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    crash_while_finishing(root, point, monkeypatch)
    assert not (jobs / "j").exists() and not (jobs / "j.cleanup").exists()
    assert not (root / "jobs-kept" / "j" / job_leftovers.KEPT_JSON).exists()

    report = collect(root, DONE)

    assert set(report.removed) == {"j"} and report.kept == {}
    assert list(jobs.iterdir()) == []
    assert archived(root) == archived(reference)
    record = json.loads((root / "jobs-kept" / "j" / job_leftovers.KEPT_JSON).read_text())
    assert record["archived"] == sorted(archived(reference))
    assert record["id"] == "j" and record["finished_at"] == OLD


@pytest.mark.parametrize("point", ("after the rename", "after the archive",
                                   "after the folder is deleted"))
def test_a_crash_after_the_commit_point_with_a_record_is_finished_by_the_next_pass(
    tmp_path: Path, monkeypatch, point: str
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    make_work(folder, "unpushed-commit")
    commit = git_out(folder, "rev-parse", "HEAD")
    (folder / "tracked.txt").write_text("uncommitted on top\n")
    age_job(root, "j")
    jobs = root / "jobs"
    crash_while_finishing(root, point, monkeypatch)
    assert (jobs / "j.json").exists()

    report = collect(root, DONE)

    assert set(report.removed) == {"j"} and report.kept == {}
    assert list(jobs.iterdir()) == []
    assert registered(root) == [] and pinned(root) == commit
    fresh = apply_to_a_fresh_worktree(tmp_path, root, commit,
                                      root / "jobs-kept" / "j" / "worktree.patch")
    assert (fresh / "tracked.txt").read_text() == "uncommitted on top\n"


@pytest.mark.parametrize("since", ["requeued", "claimed after the host read"])
def test_a_claim_beside_a_gone_folder_leaves_it_and_the_next_pass_finishes_only_it(
    tmp_path: Path, monkeypatch, since: str
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    runner = checkout_folder(tmp_path, root, "j")
    (jobs / "j" / "handoff.md").write_text("old handoff\n")
    (jobs / "j.run" / "old").mkdir(parents=True)
    (jobs / "j.run" / "old" / "log").write_text("old log\n")
    for path in jobs.iterdir():
        age(path, wall_clock_days_ago(3))
    finished_at = wall_clock_days_ago(2)
    crash_while_finishing(root, "after the rename", monkeypatch, finished_at,
                          time.time() - 6 * HOUR)
    gone = sorted(path.relative_to(jobs) for path in (jobs / "j.gone").rglob("*"))

    assert "new" in runner.checkout()

    assert sorted(path.relative_to(jobs) for path in (jobs / "j.gone").rglob("*")) == gone
    assert (jobs / "j" / "README").read_text() == "checkout\n"
    (jobs / "j.run" / "new").mkdir()
    (jobs / "j.run" / "new" / "log").write_text("new log\n")
    beside = {str(path.relative_to(jobs)): None if path.is_dir() else path.read_bytes()
              for path in jobs.rglob("*") if not path.is_relative_to(jobs / "j.gone")}
    rows = ([("j", "t1", "running", None)] if since == "requeued"
            else [("j", "t1", "done", finished_at)])
    [(_, report)] = job_cleanup.run(database(tmp_path, rows), machines(tmp_path, "pc"),
                                    InProcessTransport(root), now=time.time(), grace_hours=6,
                                    dry_run=False)

    assert set(report.removed) == {"j"}
    assert report.kept == {"j": "live" if since == "requeued" else "claimed-since"}
    assert not (jobs / "j.gone").exists()
    assert {str(path.relative_to(jobs)): None if path.is_dir() else path.read_bytes()
            for path in jobs.rglob("*")} == beside
    kept = root / "jobs-kept" / "j"
    assert (kept / "j" / "handoff.md").read_text() == "old handoff\n"
    assert (kept / job_leftovers.KEPT_JSON).exists() and not (kept / "j.run").exists()


def test_a_dry_run_lists_a_gone_folder_and_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    root = work_root(tmp_path)
    finished_with_leftovers(root, "j")
    jobs = root / "jobs"
    crash_while_finishing(root, "after the rename", monkeypatch)
    before = {str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
              for path in root.rglob("*") if not path.is_symlink()}

    [(_, report)] = job_cleanup.run(database(tmp_path, DONE), machines(tmp_path, "pc"),
                                    InProcessTransport(root), now=NOW, grace_hours=6,
                                    dry_run=True)

    assert report.dry_run and report.kept == {}
    assert report.removed["j"] > 0 and set(report.removed) == {"j"}
    assert {str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
            for path in root.rglob("*") if not path.is_symlink()} == before
    assert (jobs / "j.gone").is_dir()


BOTS = {"claude": "claude-bot", "codex": "codex-bot"}


def fleet(tmp_path: Path) -> MachinesConfig:
    def device(name: str, workdir_root: str) -> Device:
        return Device(
            name=name, slot_max=2, harnesses=MappingProxyType(BOTS),
            tailscale_name=f"{name}.example.ts.net", local=False, enabled=True,
            workdir_root=workdir_root, ssh_alias=f"{name}-{{bot}}", factory_root=str(ROOT),
        )

    return MachinesConfig(devices=(device("pc", f"{tmp_path}/pc/{{bot}}/work"),
                                   device("box", f"{tmp_path}/box/work")))


class FleetTransport:
    def __init__(self, tmp_path: Path):
        self.roots = {f"pc-{bot}": tmp_path / "pc" / bot / "work" for bot in BOTS.values()}
        self.roots |= {f"box-{bot}": tmp_path / "box" / "work" for bot in BOTS.values()}
        self.sent: list[tuple[str, dict, job_cleanup.Report]] = []

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        alias = argv[-2]
        report = job_cleanup.device_step(self.roots[alias], Plan.parse(input.decode()))
        self.sent.append((alias, json.loads(input.decode()), report))
        return Called(0, f"{job_cleanup.MARK} {report.to_json()}\n", "")


def gone_folder(root: Path, job_id: str) -> Path:
    folder = job_folder(root, job_id)
    return folder.rename(folder.with_name(f"{job_id}{job_leftovers.GONE}"))


def pending_record(root: Path, job_id: str) -> Path:
    record = root / "jobs-kept" / job_id / job_leftovers.PENDING
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"id": job_id, "removed_bytes": 7}))
    return record


def tree(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): None if path.is_dir() or path.is_symlink()
            else path.read_bytes() for path in sorted(root.rglob("*"))}


SHARED_ROWS = [("c1", "t1", "done", OLD), ("c3", "t3", "done", OLD),
               ("x1", "t11", "done", OLD), ("x2", "t12", "done", OLD),
               ("x3", "t13", "done", OLD), ("x4", "t14", "done", OLD)]
CODEX_IDS = {"x1": "codex", "x2": "codex", "x3": "codex", "x4": "codex"}


def shared_root(tmp_path: Path) -> tuple[Path, dict[str, bytes | None]]:
    root = tmp_path / "box" / "work"
    job_folder(root, "c1")
    gone_folder(root, "c3")
    job_folder(root, "x1")
    aside = job_folder(root, "x2")
    aside.rename(aside.with_name("x2.cleanup"))
    gone_folder(root, "x3")
    pending_record(root, "x4")
    codex = {name: value for name, value in tree(root).items()
             if name.startswith(("jobs/x", "jobs-kept/x"))}
    return root, codex


def test_bot_passes_on_a_shared_root_touch_only_their_own_jobs(tmp_path: Path) -> None:
    root, codex = shared_root(tmp_path)
    db = database(tmp_path, SHARED_ROWS, recipients=CODEX_IDS)
    transport = FleetTransport(tmp_path)

    outcomes = job_cleanup.run(db, fleet(tmp_path), transport, now=NOW, grace_hours=6,
                               dry_run=False, bot="claude-bot")

    box = [report for target, report in outcomes if target.device == "box"]
    assert len(box) == 1 and not isinstance(box[0], str), box
    assert set(box[0].removed) == {"c1", "c3"} and box[0].kept == {}
    for alias, plan, report in transport.sent:
        if alias.startswith("box-"):
            assert set(report.held) <= {"c1", "c3"}, (plan["step"], report.held)
            assert set(report.removed) | set(report.kept) <= {"c1", "c3"}, report
    jobs = root / "jobs"
    assert not (jobs / "c1").exists() and not (jobs / "c3.gone").exists()
    assert (root / "jobs-kept" / "c1" / job_leftovers.KEPT_JSON).exists()
    assert {name: value for name, value in tree(root).items()
            if name.startswith(("jobs/x", "jobs-kept/x"))} == codex
    assert not (jobs / "x2").exists()


def test_bot_pass_reaches_only_targets_of_that_bot(tmp_path: Path) -> None:
    db = database(tmp_path, [("c1", "t1", "done", OLD), ("x1", "t11", "done", OLD),
                             ("x5", "t15", "running", None)],
                  recipients={"x1": "codex", "x5": "codex"})
    transport = FleetTransport(tmp_path)

    outcomes = job_cleanup.run(db, fleet(tmp_path), transport, now=NOW, grace_hours=6,
                               dry_run=True, bot="codex-bot")

    assert sorted(target.label for target, _ in outcomes) == ["box codex-bot", "pc codex-bot"]
    assert sorted(alias for alias, _, _ in transport.sent) == ["box-codex-bot", "pc-codex-bot"]
    assert all(plan["owned"] == ["x1", "x5"] and plan["finished"] == ["x1"]
               for _, plan, _ in transport.sent)


def test_report_prints_one_line_per_removed_and_kept_id(tmp_path: Path) -> None:
    [target, *_] = job_cleanup.targets(fleet(tmp_path))
    label = f"{target.label} {target.remote.workdir_root}"
    live = job_cleanup.Report({"b": 20, "a": 10}, {"d": "live", "c": "error: x"}, False)

    assert job_cleanup.report_lines(target, live) == [
        job_cleanup.summary(target, live),
        f"{label}: removed a 10 bytes",
        f"{label}: removed b 20 bytes",
        f"{label}: kept c error: x",
        f"{label}: kept d live",
    ]
    dry = job_cleanup.Report({"a": 10}, {}, True)
    assert job_cleanup.report_lines(target, dry) == [
        job_cleanup.summary(target, dry), f"{label}: would remove a 10 bytes"]
    assert job_cleanup.report_lines(target, "ssh failed") == [f"{label}: failed: ssh failed"]


def test_cli_bot_pass_keeps_jobs_inside_its_ten_minute_grace(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    root = work_root(tmp_path)
    job_folder(root, "old")
    job_folder(root, "fresh")
    db = database(tmp_path, [("old", "t1", "done", NOW - 11 * 60),
                             ("fresh", "t2", "done", NOW - 9 * 60)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))

    code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)],
                        InProcessTransport(root), capsys)

    assert code == 0, out
    label = f"pc claude-bot {root}"
    summary, removed, kept, replay = out.splitlines()
    assert summary.startswith(f"{label}: removed 1 checkouts (")
    assert re.fullmatch(rf"{label}: removed old \d+ bytes", removed), removed
    assert kept == f"{label}: kept fresh recent"
    assert replay == "replay: removed 0 (0.00 GiB), kept 0"
    assert (root / "jobs" / "fresh" / "repo" / "README").exists()


BAD_FINISHED_AT = {
    "iso text": ("2026-11-20T10:00:00Z", "text"),
    "garbage text": ("soon", "text"),
    "infinity": (float("inf"), "real"),
    "blob": (b"\x00\x01", "blob"),
}


def raw_finished_at(db: Path, job_id: str) -> tuple[object, str]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(
            "SELECT finished_at, typeof(finished_at) FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        connection.close()


class PlanRecorder(InProcessTransport):
    def __init__(self, root: Path):
        super().__init__(root)
        self.plans: list[dict] = []

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        self.plans.append(json.loads(input.decode()))
        return super().call(argv, timeout=timeout, input=input)


@pytest.mark.parametrize("sweep", [["--backlog"], ["--bot", "claude-bot"]], ids=["backlog", "bot"])
@pytest.mark.parametrize("bad", BAD_FINISHED_AT, ids=list(BAD_FINISHED_AT))
def test_cli_keeps_a_bad_finished_at_job_and_cleans_the_rest(
    tmp_path: Path, capsys, monkeypatch, bad: str, sweep: list[str]
) -> None:
    value, kind = BAD_FINISHED_AT[bad]
    root = work_root(tmp_path)
    folder = job_folder(root, "bad")
    old = job_folder(root, "old")
    db = database(tmp_path, [("bad", "t1", "done", value), ("old", "t2", "done", OLD)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    transport = PlanRecorder(root)

    code, out = cleanup(["run", *sweep, "--db", str(db)], transport, capsys)

    assert code == 0, out
    assert not old.exists()
    assert (folder / "repo" / "README").exists()
    assert transport.plans
    assert all("bad" not in plan["finished"] and "bad" not in plan["finished_at"]
               for plan in transport.plans), transport.plans
    assert raw_finished_at(db, "bad") == (value, kind)


KEEP_REASON_CASES = {
    "done without a finish time": ([("j", "t1", "done", None)], frozenset(), "recent"),
    "queued with garbage text": ([("j", "t1", "queued", "soon")], frozenset(), "live"),
    "running with infinity": ([("j", "t1", "running", float("inf"))], frozenset(), "live"),
    "done with iso text": ([("j", "t1", "done", "2026-11-20T10:00:00Z")], frozenset(),
                           "bad-finished-at"),
    "failed with garbage text while its ticket is active": (
        [("j", "t1", "failed", "soon"), ("retry", "t1", "queued", None)], frozenset(),
        "bad-finished-at"),
    "failed unhandled with infinity": ([("j", "t1", "failed", float("inf"))], frozenset({"j"}),
                                       "bad-finished-at"),
}


@pytest.mark.parametrize("case", KEEP_REASON_CASES, ids=list(KEEP_REASON_CASES))
def test_keep_reason_of_a_job_read_from_orch_db(tmp_path: Path, case: str) -> None:
    rows, unhandled, reason = KEEP_REASON_CASES[case]
    db = database(tmp_path, rows, unhandled)

    reasons = job_cleanup.keep_reasons(job_cleanup.read_jobs(db), NOW - 6 * HOUR)

    assert reasons["j"] == reason


@pytest.mark.parametrize("devices", [("pc",), ()], ids=["a device", "no devices"])
def test_cli_bot_pass_prints_its_own_bad_finished_at_job_without_a_folder(
    tmp_path: Path, capsys, monkeypatch, devices: tuple[str, ...]
) -> None:
    root = work_root(tmp_path)
    db = database(tmp_path, [("bad", "t1", "done", "soon"), ("xbad", "t2", "done", "soon")],
                  recipients={"xbad": "codex"})
    monkeypatch.setattr(job_cleanup.health, "load_machines",
                        lambda _: machines(tmp_path, *devices))

    code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)],
                        InProcessTransport(root), capsys)

    assert code == 0, out
    assert [line for line in out.splitlines() if "bad-finished-at" in line] == [
        "orch cleanup run: kept bad bad-finished-at"]


def test_cli_reports_a_bad_finished_at_job_from_the_host_and_from_its_folder(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    root = work_root(tmp_path)
    job_folder(root, "bad")
    db = database(tmp_path, [("bad", "t1", "done", "soon")])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))

    code, out = cleanup(["run", "--backlog", "--db", str(db)], InProcessTransport(root), capsys)

    assert code == 0, out
    first, *rest = out.splitlines()
    assert first == "orch cleanup run: kept bad bad-finished-at"
    assert f"pc claude-bot {root}: kept bad bad-finished-at" in rest
    assert (root / "jobs" / "bad" / "repo" / "README").exists()


class NoCalls:
    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        raise AssertionError(f"a pass ran beside another: {argv}")


def test_bot_pass_exits_when_another_pass_of_that_bot_runs(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    root = work_root(tmp_path)
    job_folder(root, "done1")
    db = database(tmp_path, [("done1", "t1", "done", OLD)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))

    with open(db.parent / "cleanup-claude-bot.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)], NoCalls(), capsys)

    assert code == 75
    assert out == "orch cleanup run: cleanup for claude-bot already running\n"
    assert (root / "jobs" / "done1").exists()
    code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)],
                        InProcessTransport(root), capsys)
    assert code == 0 and not (root / "jobs" / "done1").exists(), out


def test_cli_run_takes_backlog_or_bot_but_not_both(tmp_path: Path, capsys) -> None:
    db = database(tmp_path, [])
    both = job_cleanup.main(["run", "--backlog", "--bot", "claude-bot", "--db", str(db)],
                            clock=lambda: NOW)
    unknown = job_cleanup.main(["run", "--bot", "grok-bot", "--db", str(db)], clock=lambda: NOW)
    assert both == 2 and unknown == 2


def test_a_plan_without_owned_owns_every_id(tmp_path: Path) -> None:
    plan = Plan.parse(json.dumps({"finished": ["c1"], "cutoff": NOW, "dry_run": False}))
    assert plan.owned is None and "owned" not in json.loads(plan.to_json())
    owned = Plan(frozenset({"c1"}), NOW, False, owned=frozenset({"c1", "c2"}))
    assert Plan.parse(owned.to_json()) == owned

    root, _ = shared_root(tmp_path)
    jobs = root / "jobs"
    db = database(tmp_path, SHARED_ROWS, recipients=CODEX_IDS)

    outcomes = job_cleanup.run(db, fleet(tmp_path), FleetTransport(tmp_path), now=NOW,
                               grace_hours=6, dry_run=False)

    [box] = [report for target, report in outcomes if target.device == "box"]
    assert set(box.removed) == {"c1", "c3", "x1", "x2", "x3", "x4"} and box.kept == {}
    assert [path.name for path in jobs.iterdir()] == []
    assert (root / "jobs-kept" / "x4" / job_leftovers.KEPT_JSON).exists()


def retired_root(tmp_path: Path) -> Path:
    return tmp_path / "old" / "claude-bot" / "work"


RETIRED_ROWS = [("done1", "t1", "done", OLD), ("gone1", "t2", "done", OLD),
                ("running1", "t3", "running", None)]


def retired_jobs(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    old = retired_root(tmp_path)
    job_folder(old, "done1")
    gone_folder(old, "gone1")
    job_folder(old, "running1")
    job_folder(old, "stray1")
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    return old, database(tmp_path, RETIRED_ROWS)


def test_a_retired_root_sweep_removes_finished_jobs_under_the_old_root(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    old, db = retired_jobs(tmp_path, monkeypatch)
    assert str(old) != machines(tmp_path, "pc").devices[0].workdir_for("claude")

    code, out = cleanup(["run", "--backlog", "--root", f"pc:{old}", "--db", str(db)],
                        ShellTransport(tmp_path), capsys)

    assert code == 0, out
    label = f"pc claude-bot {old}"
    summary, *rest = out.splitlines()
    assert summary.startswith(f"{label}: removed 2 checkouts ("), summary
    assert summary.endswith("kept 2 (live 1, unknown 1)"), summary
    assert {line.rsplit(" ", 2)[0] for line in rest if " removed " in line} == {
        f"{label}: removed done1", f"{label}: removed gone1"}
    assert f"{label}: kept running1 live" in rest and f"{label}: kept stray1 unknown" in rest
    jobs = old / "jobs"
    for job_id in ("done1", "gone1"):
        assert not (jobs / job_id).exists() and not (jobs / f"{job_id}.gone").exists()
        assert (old / "jobs-kept" / job_id / job_leftovers.KEPT_JSON).is_file(), job_id
    for job_id in ("running1", "stray1"):
        assert (jobs / job_id / "repo" / "README").exists(), job_id


def two_login_pc(tmp_path: Path, *, local: bool = False) -> MachinesConfig:
    return MachinesConfig(devices=(
        Device(name="pc", slot_max=2, harnesses=MappingProxyType(BOTS),
               tailscale_name="pc.example.ts.net", local=False, enabled=True,
               workdir_root=f"{tmp_path}/pc/{{bot}}/work", ssh_alias="pc-{bot}",
               factory_root="/srv/{bot}/factory"),
        Device(name="here", slot_max=2, harnesses=MappingProxyType(BOTS),
               tailscale_name="here.example.ts.net", local=True, enabled=True,
               workdir_root=f"{tmp_path}/here/{{bot}}/work", factory_root=str(ROOT)),
    ))


class ScriptRecorder:
    def __init__(self):
        self.argvs: list[list[str]] = []

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        self.argvs.append(argv)
        report = job_cleanup.Report({}, {}, json.loads(input.decode())["dry_run"])
        return Called(0, f"{job_cleanup.MARK} {report.to_json()}\n", "")

    def logins(self) -> set[tuple[str, str, str]]:
        return {(argv[argv.index("-l") + 1], argv[-2], argv[-1].split("orch-cleanup ")[1].split()[0])
                for argv in self.argvs}


ROOT_LOGINS = {
    "every login the device lists": ("", {
        ("claude-bot", "pc-claude-bot", "/srv/claude-bot/factory"),
        ("codex-bot", "pc-codex-bot", "/srv/codex-bot/factory")}),
    "a listed login": ("codex-bot@", {
        ("codex-bot", "pc-codex-bot", "/srv/codex-bot/factory")}),
    "an unlisted login": ("ops@", {("ops", "pc-claude-bot", "/srv/claude-bot/factory")}),
}


@pytest.mark.parametrize("case", ROOT_LOGINS, ids=list(ROOT_LOGINS))
def test_a_retired_root_sweep_runs_once_per_login_with_its_alias_and_checkout(
    tmp_path: Path, capsys, monkeypatch, case: str
) -> None:
    login, expected = ROOT_LOGINS[case]
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: two_login_pc(tmp_path))
    old = f"{tmp_path}/old/work"
    transport = ScriptRecorder()

    code, out = cleanup(["run", "--backlog", "--root", f"{login}pc:{old}/", "--dry-run",
                         "--db", str(database(tmp_path, []))], transport, capsys)

    assert code == 0, out
    assert transport.logins() == expected
    assert sorted(line.split(":")[0] for line in out.splitlines()) == sorted(
        f"pc {user} {old}" for user, _, _ in expected)
    assert all("--owner-guard" in argv[-1] for argv in transport.argvs), (
        "a retired-root sweep asks for the owner guard")


def test_a_pass_without_root_does_not_send_the_owner_guard(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: two_login_pc(tmp_path))
    transport = ScriptRecorder()

    code, out = cleanup(["run", "--backlog", "--dry-run", "--db", str(database(tmp_path, []))],
                        transport, capsys)

    assert code == 0, out
    assert transport.argvs and not any("--owner-guard" in argv[-1] for argv in transport.argvs)
    assert job_cleanup.device_script("/c", "/w") == job_cleanup.device_script(
        "/c", "/w", owner_guard=False)


ROOT_REFUSALS = {
    "alone": (["--root", "pc:/old/work"], "one of the arguments --backlog --bot is required"),
    "beside --bot": (["--bot", "claude-bot", "--root", "pc:/old/work"],
                     "orch cleanup run: --root needs --backlog"),
    "no device": (["--backlog", "--root", "/old/work"],
                  "orch cleanup run: --root: '/old/work' is not [LOGIN@]DEVICE:PATH"),
    "empty login": (["--backlog", "--root", "@pc:/old/work"],
                    "orch cleanup run: --root: '@pc:/old/work' is not [LOGIN@]DEVICE:PATH"),
    "unknown device": (["--backlog", "--root", "mac:/old/work"],
                       "orch cleanup run: --root: no device 'mac' in machines.yml"),
    "local device": (["--backlog", "--root", "here:/old/work"],
                     "orch cleanup run: --root: here is the local device"),
    "relative path": (["--backlog", "--root", "pc:old/work"],
                      "orch cleanup run: --root: 'old/work' is not an absolute path"),
    "a second @ in the login": (["--backlog", "--root", "a@b@pc:/old/work"],
                                "orch cleanup run: --root: bot user 'a@b' is not a user name"),
    "a space in the login": (["--backlog", "--root", "bad user@pc:/old/work"],
                             "orch cleanup run: --root: bot user 'bad user' is not a user name"),
    "a newline in the login": (["--backlog", "--root", "ops\ninjected@pc:/old/work"],
                               "orch cleanup run: --root: bot user 'ops\\ninjected' is not a user name"),
    "a listed work root after a double slash": (
        ["--backlog", "--root", "pc:/{tmp}/pc/codex-bot/work"],
        "orch cleanup run: --root: {tmp}/pc/codex-bot/work is a work root pc lists today"),
    "a listed work root": (["--backlog", "--root", "pc:{tmp}/pc/codex-bot/work/"],
                           ("orch cleanup run: --root: {tmp}/pc/codex-bot/work"
                            " is a work root pc lists today")),
}


@pytest.mark.parametrize("case", ROOT_REFUSALS, ids=list(ROOT_REFUSALS))
def test_a_root_the_sweep_cannot_take_exits_2(
    tmp_path: Path, capsys, monkeypatch, case: str
) -> None:
    args, message = ROOT_REFUSALS[case]
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: two_login_pc(tmp_path))
    db = database(tmp_path, [("done1", "t1", "done", OLD)])
    job_folder(work_root(tmp_path), "done1")
    before = tree(tmp_path / "pc")

    code = job_cleanup.main(["run", *(arg.format(tmp=tmp_path) for arg in args), "--db", str(db)],
                            clock=lambda: NOW, transport=NoCalls())

    captured = capsys.readouterr()
    assert code == 2, captured
    assert message.format(tmp=tmp_path) in captured.err, captured.err
    assert tree(tmp_path / "pc") == before


def foreign(monkeypatch, *paths: Path) -> None:
    real = job_cleanup._owner

    def owner(path: Path) -> int:
        return os.getuid() + 1 if path in paths else real(path)

    monkeypatch.setattr(job_cleanup, "_owner", owner)


def test_the_owner_guard_keeps_a_job_another_user_owns(tmp_path: Path, monkeypatch) -> None:
    root = work_root(tmp_path)
    job_folder(root, "mine1")
    job_folder(root, "theirs1")
    gone_folder(root, "theirs2")
    theirs = {name: value for name, value in tree(root).items() if "theirs" in name}
    foreign(monkeypatch, root / "jobs" / "theirs1", root / "jobs" / "theirs2.gone")
    plan = Plan(frozenset({"mine1", "theirs1", "theirs2"}), NOW, False, unlink_lock=True)

    hold = job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)
    done = job_cleanup.device_step(
        root, Plan(frozenset(hold.held), NOW, False, job_cleanup.FINISH, unlink_lock=True),
        scan=no_process_holds, owner_guard=True)

    assert hold.kept == {"theirs1": "not-owner", "theirs2": "not-owner"}, hold
    assert hold.held == ("mine1",) and set(done.removed) == {"mine1"}, done
    assert {name: value for name, value in tree(root).items() if "theirs" in name} == theirs
    assert (root / "jobs-kept" / "mine1" / job_leftovers.KEPT_JSON).is_file()


def old_archive(root: Path, job_id: str) -> Path:
    kept = root / "jobs-kept" / job_id
    kept.mkdir(parents=True)
    (kept / job_leftovers.KEPT_JSON).write_text(json.dumps({"id": job_id, "at": 1_000_000_000.0}))
    (root / "jobs").mkdir(exist_ok=True)
    return kept


def test_the_owner_guard_prunes_old_archives_only_in_a_jobs_kept_this_user_owns(
    tmp_path: Path, monkeypatch
) -> None:
    mine, theirs = work_root(tmp_path, "mine"), work_root(tmp_path, "theirs")
    kept_mine, kept_theirs = old_archive(mine, "a1"), old_archive(theirs, "a1")
    foreign(monkeypatch, theirs / "jobs-kept")
    plan = Plan(frozenset(), NOW, False, unlink_lock=True)

    for root in (mine, theirs):
        job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)

    assert not kept_mine.exists(), "an old archive in this user's jobs-kept is pruned"
    assert kept_theirs.is_dir(), "an old archive in another user's jobs-kept stays"


def test_the_owner_guard_does_not_prune_through_a_symlinked_jobs_kept(tmp_path: Path) -> None:
    other, root = work_root(tmp_path, "other"), work_root(tmp_path, "mine")
    kept = old_archive(other, "old1")
    (root / "jobs").mkdir(parents=True)
    (root / "jobs-kept").symlink_to(other / "jobs-kept")

    job_cleanup.device_step(root, Plan(frozenset(), NOW, False), scan=no_process_holds, owner_guard=True)

    assert kept.is_dir()


@pytest.mark.parametrize("step", [job_cleanup.HOLD, job_cleanup.FINISH])
def test_the_owner_guard_names_only_jobs_the_step_would_look_at(
    tmp_path: Path, monkeypatch, step: str
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    for name in ("plain1", "aside1.cleanup", "crashed1.gone", "old backup"):
        (jobs / name).mkdir(parents=True)
    (jobs / ".DS_Store").touch()
    (jobs / "done1.brief.md").touch()
    (jobs / "record1.json").touch()
    (jobs / "sym1").symlink_to(tmp_path)
    foreign(monkeypatch, *jobs.iterdir())
    plan = Plan(frozenset({"done1", "record1"}), NOW, False, step)
    before = tree(root)

    report = job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)

    seen = ({"aside1"} if step == job_cleanup.FINISH
            else {"plain1", "aside1", "crashed1", "record1"})
    assert report.kept == dict.fromkeys(seen, "not-owner"), report
    assert report.removed == {} and tree(root) == before


OLDER_DEVICE_ORCH = """import argparse, sys
parser = argparse.ArgumentParser(prog="orch cleanup")
commands = parser.add_subparsers(dest="command", required=True)
commands.add_parser("device").add_argument("--root", required=True)
parser.parse_args(sys.argv[2:])
sys.exit("an older device read the plan")
"""


class OlderDevice(ShellTransport):
    def __init__(self, home: Path):
        super().__init__(home)
        self.orch.write_text(OLDER_DEVICE_ORCH)


def test_an_older_device_rejects_the_owner_guard_and_nothing_is_touched(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    old, db = retired_jobs(tmp_path, monkeypatch)
    before = tree(old)

    code, out = cleanup(["run", "--backlog", "--root", f"pc:{old}", "--db", str(db)],
                        OlderDevice(tmp_path), capsys)

    assert code == 1, out
    first, last = out.splitlines()
    assert first == (f"pc claude-bot {old}: failed: device step exited 2: "
                     "orch cleanup: error: unrecognized arguments: --owner-guard"), first
    assert last == f"orch cleanup run: failed: {first.replace(': failed', '', 1)}"
    assert tree(old) == before


def test_a_root_with_no_jobs_folder_is_a_failed_target(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    old = retired_root(tmp_path)
    old.mkdir(parents=True)

    code, out = cleanup(["run", "--backlog", "--root", f"pc:{old}",
                         "--db", str(database(tmp_path, RETIRED_ROWS))],
                        ShellTransport(tmp_path), capsys)

    assert code == 1, out
    assert out.splitlines()[0] == (f"pc claude-bot {old}: failed: device step exited 3: "
                                   f"orch cleanup device: no jobs folder under {old}")
    assert list(old.iterdir()) == []


def test_a_retired_root_dry_run_prints_the_same_lines_and_changes_nothing(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    old, db = retired_jobs(tmp_path, monkeypatch)
    before = tree(old)

    code, out = cleanup(["run", "--backlog", "--root", f"pc:{old}", "--dry-run",
                         "--db", str(db)], ShellTransport(tmp_path), capsys)

    assert code == 0, out
    label = f"pc claude-bot {old}"
    summary, *rest = out.splitlines()
    assert summary.startswith(f"{label}: would remove 2 checkouts ("), summary
    assert summary.endswith("kept 2 (live 1, unknown 1)"), summary
    for job_id in ("done1", "gone1"):
        assert any(re.fullmatch(rf"{label}: would remove {job_id} \d+ bytes", line)
                   for line in rest), (job_id, rest)
    assert rest[-2:] == [f"{label}: kept running1 live", f"{label}: kept stray1 unknown"]
    assert tree(old) == before


class SharedRootLogins:
    def __init__(self, root: Path, monkeypatch):
        self.root = root
        self.login = threading.local()
        self.lock = threading.Lock()
        self.active = 0
        self.most = 0
        monkeypatch.setattr(job_cleanup, "_owner", self.owner)

    def owner(self, path: Path) -> int:
        path.lstat()
        mine = path.name == "jobs-kept" or path.name.startswith(self.login.prefix)
        return os.getuid() if mine else os.getuid() + 1

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> Called:
        self.login.prefix = {"pc-claude-bot": "c", "pc-codex-bot": "x"}[argv[-2]]
        with self.lock:
            self.active += 1
            self.most = max(self.most, self.active)
        try:
            time.sleep(0.05)
            report = job_cleanup.device_step(self.root, Plan.parse(input.decode()),
                                             scan=no_process_holds, owner_guard=True)
        finally:
            with self.lock:
                self.active -= 1
        return Called(0, f"{job_cleanup.MARK} {report.to_json()}\n", "")


def test_logins_sweeping_one_retired_root_take_turns(tmp_path: Path, monkeypatch) -> None:
    old = tmp_path / "old" / "work"
    ids = [f"{prefix}{n}" for prefix in "cx" for n in range(1, 4)]
    for job_id in ids:
        job_folder(old, job_id)
    db = database(tmp_path, [(job_id, f"t-{job_id}", "done", OLD) for job_id in ids])
    config = two_login_pc(tmp_path)
    transport = SharedRootLogins(old, monkeypatch)

    outcomes = job_cleanup.run(db, config, transport, now=NOW, grace_hours=6, dry_run=False,
                               sweep=job_cleanup.root_targets(config, f"pc:{old}"))

    assert transport.most == 1, "two logins ran a device step on one root at once"
    removed = {target.bot: set(report.removed) for target, report in outcomes}
    assert removed == {"claude-bot": {"c1", "c2", "c3"}, "codex-bot": {"x1", "x2", "x3"}}, outcomes
    assert sorted(path.name for path in (old / "jobs").iterdir()) == []


def test_the_owner_guard_skips_an_entry_that_vanishes_while_it_looks(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    job_folder(root, "mine1")
    lock = root / "jobs" / "done1.lock"
    lock.touch()
    real = job_cleanup._owner

    def owner(path: Path) -> int:
        if path == lock:
            lock.unlink()
        return real(path)

    monkeypatch.setattr(job_cleanup, "_owner", owner)
    plan = Plan(frozenset({"mine1", "done1"}), NOW, False, unlink_lock=True)

    hold = job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)

    assert hold.held == ("mine1",) and hold.kept == {}, hold


def test_the_owner_guard_leaves_a_finished_id_it_did_not_see(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    job_folder(root, "mine1")
    late = root / "jobs" / "late1"
    real = job_cleanup._owner

    def owner(path: Path) -> int:
        if not late.exists():
            job_folder(root, "late1")
        return os.getuid() + 1 if path.name.startswith("late1") else real(path)

    monkeypatch.setattr(job_cleanup, "_owner", owner)
    plan = Plan(frozenset({"mine1", "late1"}), NOW, False, unlink_lock=True)

    hold = job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)

    assert hold.held == ("mine1",), hold
    assert late.is_dir() and not (root / "jobs" / "late1.cleanup").exists()


def test_the_owner_guard_leaves_a_pending_archive_another_user_owns(
    tmp_path: Path, monkeypatch
) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    record = pending_record(root, "x4")
    foreign(monkeypatch, record.parent)
    plan = Plan(frozenset({"x4"}), NOW, False, unlink_lock=True)

    hold = job_cleanup.device_step(root, plan, scan=no_process_holds, owner_guard=True)

    assert "x4" not in hold.removed, hold
    assert record.is_file() and not (record.parent / job_leftovers.KEPT_JSON).exists()


def edit_committed_build_source(folder: Path) -> None:
    (folder / "build").mkdir()
    (folder / "build" / "gen.py").write_text("original source\n")
    git_out(folder, "add", "build/gen.py")
    git_out(folder, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "-qm", "build source")
    (folder / "build" / "gen.py").write_text("uncommitted source edit\n")
    write_random(folder / "build" / "out" / "blob")


@pytest.mark.parametrize("index", ["as committed", "file dropped from it"])
def test_an_edit_to_a_tracked_file_in_a_build_tree_is_saved_and_its_artifacts_are_not(
    tmp_path: Path, index: str
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    edit_committed_build_source(folder)
    if index == "file dropped from it":
        git_out(folder, "rm", "-q", "--cached", "build/gen.py")

    report = collect_stale(tmp_path, root)

    assert_retired(root, report)
    patch = root / "jobs-kept" / "j" / "worktree.patch"
    assert b"build/out/blob" not in patch.read_bytes()
    fresh = apply_to_a_fresh_worktree(tmp_path, root, pinned(root), patch)
    assert (fresh / "build" / "gen.py").read_text() == "uncommitted source edit\n"


def test_a_new_build_tree_source_staged_then_edited_keeps_its_latest_contents(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    (folder / "build").mkdir()
    (folder / "build" / "gen.py").write_text("staged source\n")
    git_out(folder, "add", "build/gen.py")
    (folder / "build" / "gen.py").write_text("newer working source\n")
    write_random(folder / "build" / "out" / "blob")

    report = collect_stale(tmp_path, root)

    assert_retired(root, report)
    patch = root / "jobs-kept" / "j" / "worktree.patch"
    assert b"build/out/blob" not in patch.read_bytes()
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start, patch)
    assert (fresh / "build" / "gen.py").read_text() == "newer working source\n"


@pytest.mark.parametrize("child", ["tracked.txt/part.py", "tracked.txt/build/gen.py"])
def test_a_tracked_file_staged_as_a_directory_then_edited_is_retired_with_its_latest_contents(
    tmp_path: Path, child: str
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    git_out(folder, "rm", "-q", "tracked.txt")
    (folder / child).parent.mkdir(parents=True)
    (folder / child).write_text("staged source\n")
    git_out(folder, "add", child)
    (folder / child).write_text("newer working source\n")
    write_random(folder / "node_modules" / "pkg" / "blob")

    report = collect_stale(tmp_path, root)

    assert_retired(root, report)
    patch = root / "jobs-kept" / "j" / "worktree.patch"
    assert b"node_modules" not in patch.read_bytes()
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start, patch)
    assert (fresh / child).read_text() == "newer working source\n"


def test_a_refused_save_puts_the_folder_back_with_every_file(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    edit_committed_build_source(folder)
    write_random(folder / "node_modules" / "pkg" / "blob")
    (folder / git_out(folder, "rev-parse", "--git-path", "index")).write_bytes(b"not an index")

    report = collect_stale(tmp_path, root)

    assert report.removed == {} and report.kept["j"].startswith("error:"), report
    assert (folder / "build" / "gen.py").read_text() == "uncommitted source edit\n"
    assert (folder / "build" / "out" / "blob").is_file()
    assert (folder / "node_modules" / "pkg" / "blob").is_file()


def test_a_dead_owners_build_trees_stay_out_of_its_archive_and_count_as_freed(
    tmp_path: Path
) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    start = json.loads((root / "jobs" / "j.json").read_text())["start"]
    (folder / "notes.md").write_text("valuable new file\n")
    (folder / "node_modules" / "pkg").mkdir(parents=True)
    (folder / "node_modules" / "pkg" / "blob").write_bytes(os.urandom(1 << 20))
    git_checkout(folder / "web" / "node_modules" / "dep")
    write_random(folder / ".next" / "cache" / "blob")

    report = collect_stale(tmp_path, root)

    assert_retired(root, report)
    assert report.removed["j"] >= 1 << 20
    kept = root / "jobs-kept" / "j"
    assert not [name for name in files_under(kept) if "node_modules" in name or ".next" in name]
    patch = (kept / "worktree.patch").read_bytes()
    assert b"node_modules" not in patch and b".next" not in patch
    fresh = apply_to_a_fresh_worktree(tmp_path, root, start, kept / "worktree.patch")
    assert (fresh / "notes.md").read_text() == "valuable new file\n"


@pytest.mark.parametrize("siblings", [True, False])
def test_retire_removes_the_jobs_temp_dir_only_with_its_siblings(
    tmp_path: Path, siblings: bool
) -> None:
    root = work_root(tmp_path)
    jobs = root / "jobs"
    gone = jobs / "j.gone"
    gone.mkdir(parents=True)
    write_random(jobs / f"j{remote.JOB_TMP}" / "claude-1" / "blob")

    job_leftovers.retire(root, "j", gone, siblings=siblings, finished_at=OLD, removed_bytes=0)

    assert (jobs / f"j{remote.JOB_TMP}").exists() is not siblings


def kept_archive(root: Path, job_id: str, at: float | None = None) -> Path:
    kept = root / job_leftovers.KEPT_ROOT / job_id
    kept.mkdir(parents=True)
    write_random(kept / job_id / "handoff.md")
    if at is None:
        (kept / job_leftovers.PENDING).write_text("{}")
    else:
        (kept / job_leftovers.KEPT_JSON).write_text(json.dumps({"id": job_id, "at": at}))
    return kept


def kept_ids(root: Path) -> list[str]:
    return sorted(path.name for path in (root / job_leftovers.KEPT_ROOT).iterdir())


def test_prune_kept_keeps_only_the_newest_archives_of_the_bot(tmp_path: Path) -> None:
    mine = [f"m{n:02d}" for n in range(20)]
    for n, job_id in enumerate(mine):
        kept_archive(tmp_path, job_id, NOW - n * 60)
    kept_archive(tmp_path, "theirs", NOW - 30 * 86400)
    kept_archive(tmp_path, "waiting")

    freed, errors = job_leftovers.prune_kept(tmp_path, now=NOW,
                                             owned=frozenset({*mine, "waiting"}),
                                             bots=(frozenset(mine),))

    assert sorted(freed) == mine[15:] and errors == {}
    assert kept_ids(tmp_path) == sorted([*mine[:15], "theirs", "waiting"])


def test_prune_kept_drops_a_day_old_archive_under_the_cap(tmp_path: Path) -> None:
    kept_archive(tmp_path, "fresh", NOW - HOUR)
    kept_archive(tmp_path, "old", NOW - 25 * HOUR)
    unreadable = kept_archive(tmp_path, "unreadable", NOW)
    (unreadable / job_leftovers.KEPT_JSON).write_text("not json")
    os.utime(unreadable / job_leftovers.KEPT_JSON, (NOW - 25 * HOUR, NOW - 25 * HOUR))

    freed, errors = job_leftovers.prune_kept(tmp_path, now=NOW)
    assert sorted(freed) == ["old", "unreadable"] and errors == {}
    assert kept_ids(tmp_path) == ["fresh"]


def test_a_bot_pass_prunes_its_old_archives_and_leaves_another_bots(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    kept_archive(root, "mine1", 1_000_000_000.0)
    kept_archive(root, "theirs1", 1_000_000_000.0)
    plan = Plan(frozenset(), NOW, False, unlink_lock=True, owned=frozenset({"mine1"}))

    job_cleanup.device_step(root, plan, scan=no_process_holds)

    assert kept_ids(root) == ["theirs1"]


def recent_archives(root: Path, ids: list[str]) -> None:
    for n, job_id in enumerate(ids):
        kept_archive(root, job_id, time.time() - (len(ids) - n) * 60)


def test_a_pass_that_archives_a_job_leaves_the_bots_newest_fifteen(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    ids = [f"a{n:02d}" for n in range(16)]
    recent_archives(root, ids[:15])
    folder = job_folder(root, ids[15])
    for new_file in ("top-file", "repo/README"):  # an archive with a job's new files is not one of the 15
        (folder / new_file).unlink()
    db = database(tmp_path, [(job_id, "t1", "done", OLD) for job_id in ids])

    [(_, report)] = job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                                    now=NOW, grace_hours=6, dry_run=False, bot="claude-bot")

    assert set(report.removed) == {"a15"}, report
    assert kept_ids(root) == ids[1:]


def test_a_backlog_pass_caps_each_bots_archives_on_a_shared_root(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    claude = [f"a{n:02d}" for n in range(17)]
    codex = [f"b{n:02d}" for n in range(10)]
    recent_archives(root, claude)
    recent_archives(root, codex)
    db = database(tmp_path, [(job_id, "t1", "done", OLD) for job_id in claude + codex],
                  recipients=dict.fromkeys(codex, "codex"))

    job_cleanup.run(db, machines(tmp_path, "pc"), InProcessTransport(root),
                    now=NOW, grace_hours=6, dry_run=False)

    assert kept_ids(root) == sorted(claude[2:] + codex)


def job_temp_marker(root: Path, job_id: str = "j") -> Path:
    temp = root / "jobs" / f"{job_id}{remote.JOB_TMP}"
    write_random(temp / TAG / "marker")
    return temp


def test_gc_removes_the_temp_dir_of_the_job_worktree_it_removes(tmp_path: Path) -> None:
    root = work_root(tmp_path)
    folder = stale_worktree(tmp_path, root)
    temp = job_temp_marker(root)

    assert worktrees.gc(root, older_than_hours=0, log=print) == 0

    assert not folder.exists() and not temp.exists()


@pytest.mark.parametrize("named", [True, False])
def test_a_pass_removes_a_finished_jobs_temp_dir_left_without_its_folder(
    tmp_path: Path, named: bool
) -> None:
    root = work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    temp = job_temp_marker(root)
    age(temp, OLD)

    job_cleanup.run(database(tmp_path, DONE if named else [("j", "t1", "running", None)]),
                    machines(tmp_path, "pc"), InProcessTransport(root), now=NOW,
                    grace_hours=6, dry_run=False)

    assert temp.exists() is not named


OLD_REPLAY = NOW - 30 * DAY
REPLAY_CUTOFF = NOW - 14 * DAY


def replay_row(job_id: str = "J1", *, finished_at: object = OLD_REPLAY, state: str = "done",
               job_finished_at: object = OLD_REPLAY, job: bool = True, replay_dir: str = "/x",
               bot: str = "claude-bot") -> ReplayRow:
    row = JobRow(job_id, "o/r", "t1", state, job_finished_at, bot) if job else None
    return ReplayRow(job_id, bot, replay_dir, finished_at, row)


@pytest.mark.parametrize(("offset", "reason"), [(-1, None), (0, "recent"), (1, "recent")])
@pytest.mark.parametrize("on_job", [False, True])
def test_replay_cutoff_keeps_the_exact_second(offset: int, reason: str | None, on_job: bool) -> None:
    cutoff = job_cleanup.replay_cutoff(NOW, {})
    at = REPLAY_CUTOFF + offset
    row = replay_row(job_finished_at=at) if on_job else replay_row(finished_at=at)

    assert cutoff == REPLAY_CUTOFF
    assert job_cleanup.replay_keep_reason(row, cutoff) == reason


@pytest.mark.parametrize("days", ["2", "0.5"])
def test_replay_retention_env_moves_the_cutoff(days: str) -> None:
    cutoff = job_cleanup.replay_cutoff(NOW, {"ORCH_REPLAY_RETENTION_DAYS": days})
    expected = NOW - float(days) * DAY

    assert cutoff == expected
    assert job_cleanup.replay_keep_reason(replay_row(finished_at=expected, job_finished_at=expected),
                                          cutoff) == "recent"
    assert job_cleanup.replay_keep_reason(replay_row(finished_at=expected - 1, job_finished_at=expected - 1),
                                          cutoff) is None


def test_empty_replay_retention_uses_fourteen_days() -> None:
    assert job_cleanup.replay_cutoff(NOW, {"ORCH_REPLAY_RETENTION_DAYS": ""}) == REPLAY_CUTOFF


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "abc", " ", "1e400"])
def test_bad_replay_retention_raises(raw: str) -> None:
    with pytest.raises(ValueError, match="ORCH_REPLAY_RETENTION_DAYS"):
        job_cleanup.replay_cutoff(NOW, {"ORCH_REPLAY_RETENTION_DAYS": raw})


@pytest.mark.parametrize("state", ["queued", "running", "held"])
def test_replay_kept_while_the_job_is_not_finished(state: str) -> None:
    assert job_cleanup.replay_keep_reason(replay_row(state=state), REPLAY_CUTOFF) == "live"


BAD_FINISHES = [UNREADABLE, float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize(("row", "reason"), [
    (replay_row(job=False), "unknown"),
    (replay_row(finished_at=None), "recent"),
    *[(replay_row(finished_at=bad), "bad-finished-at") for bad in BAD_FINISHES],
    *[(replay_row(job_finished_at=bad), "bad-finished-at") for bad in BAD_FINISHES],
    (replay_row(finished_at=UNREADABLE, job=False), "bad-finished-at"),
    (replay_row(job_finished_at=None), "recent"),
    (replay_row(), None),
])
def test_replay_kept_for_unknown_recent_or_bad_finish(row: ReplayRow, reason: str | None) -> None:
    assert job_cleanup.replay_keep_reason(row, REPLAY_CUTOFF) == reason


def homes_for(row: ReplayRow, db: Path, environ: dict[str, str],
              state_dirs: list[Path]) -> tuple[ReplayHome, ...]:
    return job_cleanup.replay_homes(row, db, job_cleanup.replay_target(row, db, environ), state_dirs)


@pytest.mark.parametrize("case", ["db-dir", "default-state", "state-dir", "replay-root"])
def test_replay_homes_accept_the_exact_homes(tmp_path: Path, monkeypatch, case: str) -> None:
    home = tmp_path / "home"
    environ = {"HOME": str(home)}
    state_dirs: list[Path] = []
    dedicated = False
    if case == "db-dir":
        replay_dir = f"{tmp_path}/telemetry-claude-bot/J1"
    elif case == "default-state":
        monkeypatch.setenv("HOME", str(home))
        state_dirs = [waiter.default_state_dir("claude-bot")]
        replay_dir = f"{state_dirs[0]}/jobs/J1"
    elif case == "state-dir":
        state_dirs = [tmp_path / "state"]
        replay_dir = f"{tmp_path}/state/jobs/J1"
    else:
        environ["ORCH_REPLAY_ROOT"] = f"{tmp_path}/replay"
        replay_dir = f"{tmp_path}/replay/claude-bot/J1"
        dedicated = True

    homes = homes_for(replay_row(replay_dir=replay_dir), tmp_path / "orch.db", environ, state_dirs)

    assert homes == (ReplayHome(Path(replay_dir), dedicated),)


REFUSED_HOMES = {
    "relative": lambda t: ("telemetry-claude-bot/J1", {}, []),
    "dot-dot": lambda t: (f"{t}/telemetry-claude-bot/../telemetry-claude-bot/J1", {}, []),
    "double-slash": lambda t: (f"/{t}/telemetry-claude-bot/J1", {}, []),
    "trailing-slash": lambda t: (f"{t}/telemetry-claude-bot/J1/", {}, []),
    "double-slash-state": lambda t: ("//srv/state/jobs/J1", {}, [Path("//srv/state")]),
    "other-job": lambda t: (f"{t}/telemetry-claude-bot/J2", {}, []),
    "other-bot": lambda t: (f"{t}/telemetry-codex/J1", {}, []),
    "root-unset": lambda t: (f"{t}/replay/claude-bot/J1", {}, []),
    "root-is-home": lambda t: (f"{t}/home/claude-bot/J1", {"ORCH_REPLAY_ROOT": f"{t}/home"}, []),
    "relative-root": lambda t: ("replay/claude-bot/J1", {"ORCH_REPLAY_ROOT": "replay"}, []),
    "root-holds-db-dir": lambda t: (f"{t}/claude-bot/J1", {"ORCH_REPLAY_ROOT": str(t)}, []),
    "root-is-home-with-slash": lambda t: (f"{t}/home/claude-bot/J1",
                                          {"ORCH_REPLAY_ROOT": f"{t}/home", "HOME": f"{t}/x/../home/"}, []),
    "unnormalized-state": lambda t: (f"{t}/a/../state/jobs/J1", {}, [Path(f"{t}/a/../state")]),
    "state-not-listed": lambda t: (f"{t}/state/jobs/J1", {}, []),
}


@pytest.mark.parametrize("case", sorted(REFUSED_HOMES))
def test_replay_homes_refuse_other_paths(tmp_path: Path, case: str) -> None:
    replay_dir, extra, state_dirs = REFUSED_HOMES[case](tmp_path)
    environ = {"HOME": f"{tmp_path}/home", **extra}

    assert homes_for(replay_row(replay_dir=replay_dir), tmp_path / "orch.db", environ, state_dirs) == ()


def _symlinked_home(t: Path) -> tuple[Path, dict[str, str]]:
    (t / "home").mkdir()
    (t / "home-link").symlink_to(t / "home")
    return t / "orch.db", {"HOME": f"{t}/home-link", "ORCH_REPLAY_ROOT": f"{t}/home"}


def _double_slash_home(t: Path) -> tuple[Path, dict[str, str]]:
    (t / "home").mkdir()
    return t / "orch.db", {"HOME": f"/{t}/home", "ORCH_REPLAY_ROOT": f"{t}/home"}


def _symlinked_db_dir(t: Path) -> tuple[Path, dict[str, str]]:
    (t / "replay" / "db").mkdir(parents=True)
    (t / "db-link").symlink_to(t / "replay" / "db")
    return t / "db-link" / "orch.db", {"HOME": f"{t}/home", "ORCH_REPLAY_ROOT": f"{t}/replay"}


PRODUCER_REFUSED_ROOTS = {
    "home-symlink": _symlinked_home,
    "home-double-slash": _double_slash_home,
    "db-dir-symlink": _symlinked_db_dir,
}


@pytest.mark.parametrize("case", sorted(PRODUCER_REFUSED_ROOTS))
def test_replay_homes_refuse_a_root_the_producer_refuses(tmp_path: Path, case: str) -> None:
    db, environ = PRODUCER_REFUSED_ROOTS[case](tmp_path)
    private = telemetry.state_dir("J1", "claude-bot", db, {})
    produced = telemetry.replay_target("J1", "claude-bot", private, environ)
    row = replay_row(replay_dir=str(produced.directory))

    assert produced.refused is not None
    assert homes_for(row, db, environ, []) == ()


@pytest.mark.parametrize(("job_id", "bot"), [("J.1", "claude-bot"), ("J1", "claude bot")])
def test_replay_homes_refuse_a_job_id_or_bot_that_is_not_plain(tmp_path: Path, job_id: str,
                                                              bot: str) -> None:
    row = replay_row(job_id, bot=bot, replay_dir=f"{tmp_path}/telemetry-{bot}/{job_id}")

    assert homes_for(row, tmp_path / "orch.db", {"HOME": f"{tmp_path}/home"}, []) == ()


def test_replay_homes_accept_homes_under_the_filesystem_root() -> None:
    db_row = replay_row(replay_dir="/telemetry-claude-bot/J1")
    state_row = replay_row(replay_dir="/jobs/J1")
    db = Path("/orch.db")

    assert job_cleanup.replay_homes(db_row, db, telemetry.ReplayTarget(Path("/x")), []) == (
        ReplayHome(telemetry.state_dir("J1", "claude-bot", db, {}), False),)
    assert job_cleanup.replay_homes(state_row, db, telemetry.ReplayTarget(Path("/x")), [Path("/")]) == (
        ReplayHome(Path("/jobs/J1"), False),)


ACCEPTED_ROOT = telemetry.ReplayTarget(Path("/srv/replay/claude-bot/J1"), "/srv/replay")
SYNTHETIC_HOMES = {
    "db-dir": ("/srv/orch/telemetry-claude-bot/J1", ACCEPTED_ROOT, False),
    "state-dir": ("/srv/state/jobs/J1", ACCEPTED_ROOT, False),
    "replay-root": ("/srv/replay/claude-bot/J1", ACCEPTED_ROOT, True),
    "other-job": ("/srv/replay/claude-bot/J2", ACCEPTED_ROOT, None),
    "refused-root": ("/srv/replay/claude-bot/J1", ACCEPTED_ROOT._replace(refused="replay root is $HOME or above it"),
                     None),
    "other-job-target": ("/srv/replay/claude-bot/J2",
                         ACCEPTED_ROOT._replace(directory=Path("/srv/replay/claude-bot/J2")), None),
    "no-root": ("/srv/replay/claude-bot/J1", telemetry.ReplayTarget(Path("/srv/replay/claude-bot/J1")), None),
}


@pytest.mark.parametrize("case", sorted(SYNTHETIC_HOMES))
def test_replay_homes_touch_no_filesystem(monkeypatch, case: str) -> None:
    replay_dir, shared, dedicated = SYNTHETIC_HOMES[case]
    calls: list[str] = []

    def record(name: str) -> Callable[..., object]:
        real = getattr(pwd if name == "getpwuid" else os, name)
        return lambda *args, **kwargs: calls.append(name) or real(*args, **kwargs)

    with monkeypatch.context() as patched:
        for name in ("lstat", "stat", "readlink", "getcwd", "listdir", "scandir"):
            patched.setattr(os, name, record(name))
        patched.setattr(pwd, "getpwuid", record("getpwuid"))
        homes = job_cleanup.replay_homes(replay_row(replay_dir=replay_dir), Path("/srv/orch/orch.db"),
                                         shared, [Path("/srv/state")])

    assert calls == []
    assert homes == (() if dedicated is None else (ReplayHome(Path(replay_dir), dedicated),))


@pytest.mark.parametrize(("value", "name"), [
    (replay_row(), "bot"),
    (ReplayHome(Path("/x"), False), "dedicated"),
    (ReplayReport(), "failed"),
])
def test_replay_types_are_frozen(value: object, name: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(value, name, None)


def replay_telemetry(db: Path, job_id: str, bot: str, replay_dir: Path | str, *,
                     finished_at: float | None = OLD_REPLAY, parent: str | None = None) -> None:
    with sqlite3.connect(db) as connection:
        telemetry.ensure_table(connection)
        connection.execute(
            "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, finished_at,"
            " elapsed_seconds, events, turns, tool_calls, files_touched, commands, test_runs, tokens_in,"
            " tokens_cached, tokens_out, steps, replay_dir, parent_job_id)"
            " VALUES (?, ?, 'claude', 'o/r', 0, 0, ?, 0, 0, 0, '{}', 0, 0, 0, 0, 0, 0, '[]', ?, ?)",
            (job_id, bot, finished_at, str(replay_dir), parent),
        )
    connection.close()


def replay_files(home: Path, *, when: float = OLD_REPLAY, sizes: tuple[int, ...] = (100, 50)) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    for name, size in zip(job_cleanup.GENERATIONS, sizes):
        (home / name).write_bytes(b"x" * size)
    age(home, when)
    return home


def replay_home(tmp_path: Path, job_id: str = "J1", bot: str = "claude-bot") -> Path:
    return tmp_path / f"telemetry-{bot}" / job_id


def expire(tmp_path: Path, *, bot: str | None = "claude-bot", environ: dict[str, str] | None = None,
           state_dirs: dict[str, list[Path]] | None = None, dry_run: bool = True) -> ReplayReport:
    return job_cleanup.expire_replays(tmp_path / "orch.db", now=NOW,
                                      environ=environ or {"HOME": str(tmp_path / "home")},
                                      bot=bot, state_dirs=state_dirs or {}, dry_run=dry_run)


def replay_dirs(db: Path) -> dict[str, str | None]:
    with sqlite3.connect(db) as connection:
        rows = dict(connection.execute("SELECT job_id, replay_dir FROM job_telemetry"))
    connection.close()
    return rows


def one_replay(tmp_path: Path, home: Path | None = None) -> Path:
    home = home or replay_home(tmp_path)
    replay_telemetry(database(tmp_path, [("J1", "t1", "done", OLD_REPLAY)]), "J1", "claude-bot", home)
    return home


def test_old_generations_are_reported_with_their_bytes(tmp_path: Path) -> None:
    replay_files(one_replay(tmp_path))

    assert expire(tmp_path) == ReplayReport(removed={"J1": 150})


def test_old_generations_under_a_state_dir_home_are_reported(tmp_path: Path) -> None:
    state = tmp_path / "state"
    replay_files(one_replay(tmp_path, state / "jobs" / "J1"))

    assert expire(tmp_path, state_dirs={"claude-bot": [state]}) == ReplayReport(removed={"J1": 150})


def _symlinked_bot_dir(tmp_path: Path) -> None:
    replay_files(tmp_path / "elsewhere" / "J1")
    (tmp_path / "telemetry-claude-bot").symlink_to(tmp_path / "elsewhere")


def _symlinked_job_dir(tmp_path: Path) -> None:
    replay_files(tmp_path / "elsewhere")
    (tmp_path / "telemetry-claude-bot").mkdir()
    replay_home(tmp_path).symlink_to(tmp_path / "elsewhere")


def _file_as_job_dir(tmp_path: Path) -> None:
    (tmp_path / "telemetry-claude-bot").mkdir()
    replay_home(tmp_path).write_bytes(b"x" * 100)


@pytest.mark.parametrize("make", [_symlinked_bot_dir, _symlinked_job_dir, _file_as_job_dir])
def test_symlinked_or_non_directory_replay_component_is_unsafe(tmp_path: Path, make) -> None:
    one_replay(tmp_path)
    make(tmp_path)

    assert expire(tmp_path) == ReplayReport(kept={"J1": "unsafe-path"})


def _symlinked_generation(home: Path) -> None:
    replay_files(home, sizes=(0, 50))
    (home / "stream.jsonl").unlink()
    replay_files(home.parent / "target", sizes=(4096,))
    (home / "stream.jsonl").symlink_to(home.parent / "target" / "stream.jsonl")


def _hard_linked_generation(home: Path) -> None:
    replay_files(home)
    os.link(home / "stream.jsonl.1", home / "other")


def _fifo_generation(home: Path) -> None:
    home.mkdir(parents=True)
    os.mkfifo(home / "stream.jsonl")
    age(home, OLD_REPLAY)


def test_fifo_generation_is_unsafe(tmp_path: Path) -> None:
    _fifo_generation(one_replay(tmp_path))

    assert expire(tmp_path) == ReplayReport(kept={"J1": "unsafe-path"})


@pytest.mark.parametrize(("make", "report"), [
    (_symlinked_generation, ReplayReport(removed={"J1": 50})),
    (_hard_linked_generation, ReplayReport(removed={"J1": 100})),
])
def test_old_generation_beside_a_symlinked_or_hard_linked_one_is_counted(tmp_path: Path, make,
                                                                         report: ReplayReport) -> None:
    make(one_replay(tmp_path))

    assert expire(tmp_path) == report


def test_foreign_euid_keeps_the_replay_not_owner(tmp_path: Path, monkeypatch) -> None:
    replay_files(one_replay(tmp_path))
    euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: euid + 1)

    assert expire(tmp_path) == ReplayReport(kept={"J1": "not-owner"})


def stat_of(*, mode: int = stat.S_IFREG | 0o600, nlink: int = 1, uid: int = 1000,
            mtime: float = REPLAY_CUTOFF - 1) -> os.stat_result:
    return os.stat_result((mode, 0, 0, nlink, uid, 0, 10, mtime, mtime, mtime))


@pytest.mark.parametrize(("info", "reason"), [
    (stat_of(mode=stat.S_IFLNK | 0o777), "unsafe-path"),
    (stat_of(mode=stat.S_IFIFO | 0o600), "unsafe-path"),
    (stat_of(mode=stat.S_IFDIR | 0o700), "unsafe-path"),
    (stat_of(nlink=2), "unsafe-path"),
    (stat_of(nlink=2, uid=1001), "unsafe-path"),
    (stat_of(uid=1001), "not-owner"),
    (stat_of(mtime=REPLAY_CUTOFF), "young"),
    (stat_of(mtime=REPLAY_CUTOFF - 1), None),
])
def test_generation_reason_classifies_each_stat(info: os.stat_result, reason: str | None) -> None:
    assert job_cleanup.generation_reason(info, 1000, REPLAY_CUTOFF) == reason


def refuse_stat(monkeypatch, *names: str) -> None:
    real = os.stat

    def refuse(path, *args, **kwargs):
        if path in names:
            raise OSError(errno.EIO, "io error", path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refuse)


@pytest.mark.parametrize("dry_run", [True, False])
def test_unstatable_generations_cannot_be_scanned(tmp_path: Path, monkeypatch, dry_run: bool) -> None:
    home = replay_files(one_replay(tmp_path))
    refuse_stat(monkeypatch, *job_cleanup.GENERATIONS)

    assert expire(tmp_path, dry_run=dry_run) == ReplayReport(kept={"J1": "cannot-scan"})
    assert sorted(os.listdir(home)) == ["stream.jsonl", "stream.jsonl.1"]
    assert replay_dirs(tmp_path / "orch.db") == {"J1": str(home)}


@pytest.mark.parametrize(("unstatable", "left", "removed"), [
    ("stream.jsonl.1", "stream.jsonl.1", 100),
    ("stream.jsonl", "stream.jsonl", 50),
])
@pytest.mark.parametrize("dry_run", [True, False])
def test_old_generation_expires_beside_an_unstatable_one(tmp_path: Path, monkeypatch, unstatable: str,
                                                         left: str, removed: int, dry_run: bool) -> None:
    home = replay_files(one_replay(tmp_path))
    refuse_stat(monkeypatch, unstatable)

    assert expire(tmp_path, dry_run=dry_run) == ReplayReport(removed={"J1": removed})
    assert sorted(os.listdir(home)) == (["stream.jsonl", "stream.jsonl.1"] if dry_run else [left])
    assert replay_dirs(tmp_path / "orch.db") == {"J1": str(home)}


def test_young_generation_keeps_the_row(tmp_path: Path) -> None:
    replay_files(one_replay(tmp_path), when=REPLAY_CUTOFF, sizes=(100,))

    assert expire(tmp_path) == ReplayReport(kept={"J1": "young-generation"})


def test_only_old_generation_bytes_are_counted(tmp_path: Path) -> None:
    home = replay_files(one_replay(tmp_path))
    os.utime(home / "stream.jsonl", (REPLAY_CUTOFF, REPLAY_CUTOFF))

    assert expire(tmp_path) == ReplayReport(removed={"J1": 50})


@pytest.mark.parametrize("created", [False, True])
def test_missing_replay_home_counts_zero_bytes(tmp_path: Path, created: bool) -> None:
    home = one_replay(tmp_path)
    if created:
        home.mkdir(parents=True)

    assert expire(tmp_path) == ReplayReport(removed={"J1": 0})


@pytest.mark.parametrize("ddl", [
    None,
    "CREATE TABLE job_telemetry (job_id TEXT, bot TEXT, finished_at REAL, parent_job_id TEXT)",
    "CREATE TABLE job_telemetry (job_id TEXT, bot TEXT, finished_at REAL, replay_dir TEXT)",
])
def test_older_schema_gives_an_empty_replay_report(tmp_path: Path, ddl: str | None) -> None:
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY)])
    if ddl:
        with sqlite3.connect(db) as connection:
            connection.execute(ddl)
            connection.execute("INSERT INTO job_telemetry (job_id, bot) VALUES ('J1', 'claude-bot')")
        connection.close()
    replay_files(replay_home(tmp_path))

    assert expire(tmp_path) == ReplayReport()


def scoped_replays(tmp_path: Path) -> Path:
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY), ("J2", "t2", "done", OLD_REPLAY),
                             ("W1", "t1", "done", OLD_REPLAY), ("J3", "t3", "running", None),
                             ("J4", "t4", "done", NOW - DAY)])
    for job_id, bot, parent in [("J1", "claude-bot", None), ("J2", "codex-bot", None),
                                ("W1", "claude-bot", "J1"), ("J3", "claude-bot", None),
                                ("J4", "claude-bot", None)]:
        home = replay_home(tmp_path, job_id, bot)
        replay_telemetry(db, job_id, bot, home, parent=parent)
        replay_files(home)
    return db


def test_replay_sweep_reads_only_bot_rows_in_scope(tmp_path: Path) -> None:
    scoped_replays(tmp_path)

    assert expire(tmp_path) == ReplayReport(removed={"J1": 150}, kept={"J3": "live"})
    assert expire(tmp_path, bot=None) == ReplayReport(removed={"J1": 150, "J2": 150, "W1": 150},
                                                      kept={"J3": "live"})
    assert expire(tmp_path, bot="codex-bot") == ReplayReport(removed={"J2": 150})


@pytest.mark.parametrize("name", ["with space", "with#hash", "with?query", "with%20escape"])
def test_orch_db_under_any_directory_name_is_read(tmp_path: Path, name: str) -> None:
    folder = tmp_path / name
    folder.mkdir()
    scoped_replays(folder)

    assert expire(folder) == ReplayReport(removed={"J1": 150}, kept={"J3": "live"})
    assert {row.id for row in job_cleanup.read_jobs(folder / "orch.db")} == {"J1", "J2", "J3", "J4", "W1"}


def test_replay_sweep_reads_an_idle_wal_db_in_a_read_only_directory(tmp_path: Path) -> None:
    folder = tmp_path / "ro"
    folder.mkdir()
    scoped_replays(folder)
    folder.chmod(0o555)
    try:
        report = expire(folder)
        jobs = {row.id for row in job_cleanup.read_jobs(folder / "orch.db")}
        listing = sorted(os.listdir(folder))
    finally:
        folder.chmod(0o755)

    assert report == ReplayReport(removed={"J1": 150}, kept={"J3": "live"})
    assert jobs == {"J1", "J2", "J3", "J4", "W1"}
    assert listing == ["orch.db", "telemetry-claude-bot", "telemetry-codex-bot"]


def test_replay_sweep_beside_an_open_writer_changes_no_db_or_wal_byte(tmp_path: Path) -> None:
    db = scoped_replays(tmp_path)
    writer = sqlite3.connect(db)
    try:
        writer.execute("UPDATE jobs SET ticket_id = ticket_id WHERE id = 'J1'")
        writer.commit()
        before = {name: Path(f"{db}{name}").read_bytes() for name in ("", "-wal")}

        report = expire(tmp_path)

        after = {name: Path(f"{db}{name}").read_bytes() for name in ("", "-wal")}
    finally:
        writer.close()

    assert report == ReplayReport(removed={"J1": 150}, kept={"J3": "live"})
    assert after == before


def test_bad_replay_retention_fails_the_sweep(tmp_path: Path) -> None:
    replay_files(one_replay(tmp_path))
    environ = {"HOME": str(tmp_path / "home"), "ORCH_REPLAY_RETENTION_DAYS": "abc"}

    report = expire(tmp_path, environ=environ)

    assert (report.removed, report.kept) == ({}, {})
    assert "ORCH_REPLAY_RETENTION_DAYS" in report.failed


def tree_snapshot(top: Path) -> dict[str, tuple]:
    snapshot = {}
    for root, directories, files in os.walk(top):
        for name in (*directories, *files):
            path = os.path.join(root, name)
            info = os.lstat(path)
            body = Path(path).read_bytes() if stat.S_ISREG(info.st_mode) else None
            snapshot[path] = (info.st_size, info.st_mtime_ns, info.st_mode, info.st_nlink, body)
    return snapshot


def rows_snapshot(db: Path) -> tuple[list, list]:
    with sqlite3.connect(db) as connection:
        rows = (connection.execute("SELECT * FROM jobs ORDER BY id").fetchall(),
                connection.execute("SELECT * FROM job_telemetry ORDER BY job_id").fetchall())
    connection.close()
    return rows


def test_replay_dry_run_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    db = scoped_replays(tmp_path)
    for job_id, make in [("S1", _symlinked_generation), ("H1", _hard_linked_generation),
                         ("F1", _fifo_generation)]:
        database(tmp_path, [(job_id, "t9", "done", OLD_REPLAY)])
        replay_telemetry(db, job_id, "claude-bot", replay_home(tmp_path, job_id))
        make(replay_home(tmp_path, job_id))
    replay_telemetry(db, "Y1", "claude-bot", replay_home(tmp_path, "Y1"))
    database(tmp_path, [("Y1", "t9", "done", OLD_REPLAY)])
    replay_files(replay_home(tmp_path, "Y1"), when=NOW)
    rows = rows_snapshot(db)
    files = tree_snapshot(tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError("the sweep wrote")

    with monkeypatch.context() as patched:
        for name in ("unlink", "rename", "replace", "utime", "chmod", "mkdir", "rmdir"):
            patched.setattr(os, name, refuse)
        patched.setattr(shutil, "rmtree", refuse)
        first = expire(tmp_path, bot=None, dry_run=True)
        after_first = tree_snapshot(tmp_path)
        reports = [expire(tmp_path, bot=None, dry_run=True), expire(tmp_path, dry_run=True)]
        after_rest = tree_snapshot(tmp_path)

    assert first.kept == {"J3": "live", "F1": "unsafe-path", "Y1": "young-generation"}
    assert first.removed == {"J1": 150, "J2": 150, "W1": 150, "S1": 50, "H1": 100}
    assert reports == [first, ReplayReport(removed={"J1": 150, "S1": 50, "H1": 100}, kept=first.kept)]
    assert after_first == files
    assert after_rest == files
    assert rows_snapshot(db) == rows
    assert job_cleanup.read_jobs(db) and tree_snapshot(tmp_path) == files


def homes_snapshot(tmp_path: Path) -> dict[str, tuple]:
    return {path: entry for path, entry in tree_snapshot(tmp_path).items()
            if not Path(path).name.startswith("orch.db")}


def telemetry_columns(db: Path) -> list[str]:
    with sqlite3.connect(db) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(job_telemetry)")]
    connection.close()
    return columns


def _old_rotated_young_current(home: Path) -> None:
    replay_files(home)
    os.utime(home / "stream.jsonl", (NOW, NOW))


@pytest.mark.parametrize(("make", "report", "left", "cleared"), [
    (_old_rotated_young_current, ReplayReport(removed={"J1": 50}), ["stream.jsonl"], False),
    (replay_files, ReplayReport(removed={"J1": 150}), [], True),
    (lambda home: None, ReplayReport(removed={"J1": 0}), None, True),
    (lambda home: replay_files(home, when=NOW), ReplayReport(kept={"J1": "young-generation"}),
     ["stream.jsonl", "stream.jsonl.1"], False),
], ids=["old-rotated-young-current", "both-old", "missing-dir", "both-young"])
def test_replay_generation_ages_decide_what_goes(tmp_path: Path, make, report: ReplayReport,
                                                 left: list[str] | None, cleared: bool) -> None:
    home = one_replay(tmp_path)
    make(home)

    assert expire(tmp_path, dry_run=True) == report
    assert expire(tmp_path, dry_run=False) == report
    assert (sorted(os.listdir(home)) if home.exists() else None) == left
    assert replay_dirs(tmp_path / "orch.db") == {"J1": None if cleared else str(home)}


def test_replay_raw_log_and_summary_row_stay(tmp_path: Path) -> None:
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY)])
    home = replay_home(tmp_path)
    replay_telemetry(db, "J1", "claude-bot", home)
    replay_files(home)
    for name in ("events.jsonl", "events.jsonl.1", "run.log", "brief.md"):
        (home / name).write_bytes(name.encode() * 3)
    age(home, OLD_REPLAY)
    raw = {path: entry for path, entry in homes_snapshot(tmp_path).items()
           if Path(path).parent == home and not Path(path).name.startswith("stream.jsonl")}
    _, (summary,) = rows_snapshot(db)

    assert expire(tmp_path, dry_run=False) == ReplayReport(removed={"J1": 150})

    assert {path: entry for path, entry in homes_snapshot(tmp_path).items()
            if Path(path).parent == home} == raw
    assert len(raw) == 4
    _, (after,) = rows_snapshot(db)
    replay_column = telemetry_columns(db).index("replay_dir")
    assert after[replay_column] is None
    assert [value for index, value in enumerate(after) if index != replay_column] == [
        value for index, value in enumerate(summary) if index != replay_column]


@pytest.mark.parametrize(("extra", "young", "folder_stays", "cleared"), [
    (False, False, False, True),
    (True, False, True, True),
    (False, True, True, False),
], ids=["empty", "other-file", "young-current"])
def test_dedicated_replay_dir_removed_only_when_empty(tmp_path: Path, extra: bool, young: bool,
                                                      folder_stays: bool, cleared: bool) -> None:
    root = tmp_path / "replay"
    environ = {"HOME": str(tmp_path / "home"), "ORCH_REPLAY_ROOT": str(root)}
    home = replay_files(one_replay(tmp_path, root / "claude-bot" / "J1"))
    if extra:
        (home / "other.txt").write_text("keep")
    if young:
        os.utime(home / "stream.jsonl", (NOW, NOW))

    expire(tmp_path, environ=environ, dry_run=False)

    assert home.exists() == folder_stays
    assert (root / "claude-bot").is_dir()
    if folder_stays:
        assert sorted(os.listdir(home)) == ["other.txt"] * extra + ["stream.jsonl"] * young
    assert replay_dirs(tmp_path / "orch.db") == {"J1": None if cleared else str(home)}


def after_the_first_read(monkeypatch, *statements: str) -> None:
    real = job_cleanup.health._read_orch_ro

    def then_change(db: Path, read):
        rows = real(db, read)
        with sqlite3.connect(db) as connection:
            for statement in statements:
                connection.execute(statement)
        connection.close()
        return rows

    monkeypatch.setattr(job_cleanup.health, "_read_orch_ro", then_change)


WAKE_RUN = "0123456789abcdef" * 2
OTHER_RUN = "fedcba9876543210" * 2


@pytest.mark.parametrize(("finished_at", "wake_state", "reason"), [
    (OLD_REPLAY, "queued", "wake-active"),
    (OLD_REPLAY, "claimed", "wake-active"),
    (OLD_REPLAY, "acked", "wake-active"),
    (OLD_REPLAY, "done", None),
    (OLD_REPLAY, None, None),
    (None, "done", "recent"),
    (UNREADABLE, None, "bad-finished-at"),
])
def test_wake_replay_kept_only_while_its_wake_is_active(finished_at: object, wake_state: str | None,
                                                        reason: str | None) -> None:
    row = ReplayRow(WAKE_RUN, "orchestrator", "/x", finished_at, None, parent_job_id="wake1",
                    wake_state=wake_state)

    assert job_cleanup.replay_keep_reason(row, REPLAY_CUTOFF) == reason


def wake_inbox(db: Path, parent: str, pull_state: str | None) -> None:
    with sqlite3.connect(db) as connection:
        orchestrator_pull.ensure_inbox_columns(connection)
        if pull_state is not None:
            connection.execute(
                "INSERT INTO driver_inbox (job_id, inbox_repo, inbox_number, body, status, created_at,"
                " pull_state) VALUES (?, 'o/r', 1, '', 'posted', 0, ?)", (parent, pull_state))
    connection.close()


def wake_replay(tmp_path: Path, run_id: str = WAKE_RUN, parent: str = "wake1") -> Path:
    home = replay_files(replay_home(tmp_path, run_id, "orchestrator"))
    replay_telemetry(tmp_path / "orch.db", run_id, "orchestrator", home, parent=parent)
    return home


@pytest.mark.parametrize("pull_state", ["done", None], ids=["done", "deleted"])
def test_a_finished_wake_attempt_expires_on_the_host_sweep(tmp_path: Path, pull_state: str | None) -> None:
    db = database(tmp_path, [])
    home = wake_replay(tmp_path)
    (home / "events.jsonl").write_text("{}\n")
    wake_inbox(db, "wake1", pull_state)

    assert expire(tmp_path, bot="orchestrator", dry_run=False) == ReplayReport()
    assert expire(tmp_path, bot=None, dry_run=True) == ReplayReport(removed={WAKE_RUN: 150})
    assert expire(tmp_path, bot=None, dry_run=False) == ReplayReport(removed={WAKE_RUN: 150})
    assert sorted(os.listdir(home)) == ["events.jsonl"]
    assert replay_dirs(db) == {WAKE_RUN: None}


@pytest.mark.parametrize("pull_state", ["queued", "claimed", "acked"])
def test_every_attempt_of_an_active_wake_is_kept(tmp_path: Path, pull_state: str) -> None:
    db = database(tmp_path, [])
    homes = {run_id: str(wake_replay(tmp_path, run_id)) for run_id in (WAKE_RUN, OTHER_RUN)}
    wake_inbox(db, "wake1", pull_state)
    files = homes_snapshot(tmp_path)

    assert expire(tmp_path, bot=None, dry_run=False) == ReplayReport(
        kept={WAKE_RUN: "wake-active", OTHER_RUN: "wake-active"})
    assert homes_snapshot(tmp_path) == files
    assert replay_dirs(db) == homes


@pytest.mark.parametrize("pull_state", ["claimed", "queued"])
def test_a_wake_reclaimed_after_the_first_read_keeps_its_replay(tmp_path: Path, monkeypatch,
                                                                 pull_state: str) -> None:
    db = database(tmp_path, [])
    home = wake_replay(tmp_path)
    wake_inbox(db, "wake1", "done")
    files = homes_snapshot(tmp_path)
    after_the_first_read(monkeypatch, f"UPDATE driver_inbox SET pull_state = '{pull_state}' WHERE job_id = 'wake1'")

    assert expire(tmp_path, bot=None, dry_run=False) == ReplayReport(kept={WAKE_RUN: "changed"})
    assert homes_snapshot(tmp_path) == files
    assert replay_dirs(db) == {WAKE_RUN: str(home)}


def test_replay_reread_race_keeps_a_requeued_job(tmp_path: Path, monkeypatch) -> None:
    db = scoped_replays(tmp_path)
    rows = rows_snapshot(db)
    files = homes_snapshot(tmp_path)
    after_the_first_read(monkeypatch, "UPDATE jobs SET state = 'queued', finished_at = NULL WHERE id = 'J1'")

    assert expire(tmp_path, dry_run=False) == ReplayReport(kept={"J1": "changed", "J3": "live"})
    assert homes_snapshot(tmp_path) == files
    assert rows_snapshot(db)[1] == rows[1]


def test_replay_clear_matches_only_the_same_row(tmp_path: Path, monkeypatch) -> None:
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY), ("J2", "t2", "done", OLD_REPLAY),
                             ("J3", "t3", "done", OLD_REPLAY)])
    for job_id in ("J1", "J2", "J3"):
        replay_telemetry(db, job_id, "claude-bot", replay_home(tmp_path, job_id))
    replay_files(replay_home(tmp_path, "J1"))
    replay_files(replay_home(tmp_path, "J2"))
    replay_files(replay_home(tmp_path, "J3"), when=NOW)
    moved = str(tmp_path / "moved" / "J2")
    after_the_first_read(monkeypatch, f"UPDATE job_telemetry SET replay_dir = '{moved}' WHERE job_id = 'J2'")

    report = expire(tmp_path, dry_run=False)

    assert report == ReplayReport(removed={"J1": 150}, kept={"J2": "changed", "J3": "young-generation"})
    assert replay_dirs(db) == {"J1": None, "J2": moved, "J3": str(replay_home(tmp_path, "J3"))}
    assert [sorted(os.listdir(replay_home(tmp_path, job_id))) for job_id in ("J1", "J2", "J3")] == [
        [], ["stream.jsonl", "stream.jsonl.1"], ["stream.jsonl", "stream.jsonl.1"]]


def test_unsafe_generation_keeps_the_replay_on_a_real_pass(tmp_path: Path) -> None:
    _fifo_generation(one_replay(tmp_path))
    rows = rows_snapshot(tmp_path / "orch.db")
    files = homes_snapshot(tmp_path)

    assert expire(tmp_path, dry_run=False) == ReplayReport(kept={"J1": "unsafe-path"})
    assert homes_snapshot(tmp_path) == files
    assert rows_snapshot(tmp_path / "orch.db") == rows


@pytest.mark.parametrize(("make", "removed", "left"), [
    (_symlinked_generation, 50, ["stream.jsonl"]),
    (_hard_linked_generation, 100, ["other", "stream.jsonl.1"]),
])
def test_unsafe_generation_stays_while_its_old_sibling_goes(tmp_path: Path, make, removed: int,
                                                            left: list[str]) -> None:
    home = one_replay(tmp_path)
    make(home)

    assert expire(tmp_path, dry_run=False) == ReplayReport(removed={"J1": removed})
    assert sorted(os.listdir(home)) == left
    assert (home / "stream.jsonl").is_symlink() == (make is _symlinked_generation)
    assert replay_dirs(tmp_path / "orch.db") == {"J1": str(home)}


def test_replay_second_pass_is_a_no_op(tmp_path: Path) -> None:
    db = scoped_replays(tmp_path)

    assert expire(tmp_path, bot=None, dry_run=False) == ReplayReport(
        removed={"J1": 150, "J2": 150, "W1": 150}, kept={"J3": "live"})
    rows = rows_snapshot(db)
    files = homes_snapshot(tmp_path)

    assert expire(tmp_path, bot=None, dry_run=False) == ReplayReport(kept={"J3": "live"})
    assert homes_snapshot(tmp_path) == files
    assert rows_snapshot(db) == rows


def test_locked_db_keeps_the_replay_db_locked(tmp_path: Path, monkeypatch) -> None:
    db = scoped_replays(tmp_path)
    rows = rows_snapshot(db)
    files = homes_snapshot(tmp_path)
    monkeypatch.setattr(job_cleanup, "REPLAY_BUSY_SECONDS", 0)
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        report = expire(tmp_path, dry_run=False)
    finally:
        holder.close()

    assert report == ReplayReport(kept={"J1": "db-locked", "J3": "live"})
    assert homes_snapshot(tmp_path) == files
    assert rows_snapshot(db) == rows


def test_reader_on_a_rollback_journal_db_keeps_the_replay_db_locked(tmp_path: Path, monkeypatch) -> None:
    db = scoped_replays(tmp_path)
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    rows = rows_snapshot(db)
    files = homes_snapshot(tmp_path)
    monkeypatch.setattr(job_cleanup, "REPLAY_BUSY_SECONDS", 0)
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN")
        holder.execute("SELECT * FROM jobs").fetchall()
        report = expire(tmp_path, bot=None, dry_run=False)
    finally:
        holder.close()

    assert report == ReplayReport(kept={"J1": "db-locked", "J2": "db-locked", "J3": "live",
                                        "W1": "db-locked"})
    assert homes_snapshot(tmp_path) == files
    assert rows_snapshot(db) == rows


@pytest.mark.parametrize(("dry_run", "verb"), [(True, "would remove"), (False, "removed")])
def test_replay_lines_format(dry_run: bool, verb: str) -> None:
    report = ReplayReport(removed={"J2": 3 * 2**29, "J1": 2**29},
                          kept={"K2": "live", "K1": "unsafe-path", "K3": "live"})

    assert job_cleanup.replay_lines(report, dry_run=dry_run) == [
        f"replay: {verb} 2 (2.00 GiB), kept 3 (live 2, unsafe-path 1)",
        f"replay: {verb} J1 {2**29} bytes",
        f"replay: {verb} J2 {3 * 2**29} bytes",
        "replay: kept K1 unsafe-path",
        "replay: kept K2 live",
        "replay: kept K3 live",
    ]
    assert job_cleanup.replay_lines(ReplayReport(removed={"J1": 150}), dry_run=dry_run) == [
        f"replay: {verb} 1 (0.00 GiB), kept 0", f"replay: {verb} J1 150 bytes"]
    assert job_cleanup.replay_lines(ReplayReport(failed="bad days"), dry_run=dry_run) == [
        "replay: failed: bad days"]


def empty_machines(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path = tmp_path / "machines.yml"
    path.write_text("")
    return path


BOT_REPLAY_LINES = ["replay: removed 1 (0.00 GiB), kept 1 (live 1)",
                    "replay: removed J1 150 bytes", "replay: kept J3 live"]
BACKLOG_REPLAY_LINES = ["replay: removed 3 (0.00 GiB), kept 1 (live 1)",
                        "replay: removed J1 150 bytes", "replay: removed J2 150 bytes",
                        "replay: removed W1 150 bytes", "replay: kept J3 live"]


@pytest.mark.parametrize(("sweep", "lines", "cleared"),
                         [(["--bot", "claude-bot"], BOT_REPLAY_LINES, {"J1"}),
                          (["--backlog"], BACKLOG_REPLAY_LINES, {"J1", "J2", "W1"})],
                         ids=["bot", "backlog"])
def test_replay_sweep_runs_with_no_device_targets(
    tmp_path: Path, capsys, monkeypatch, sweep: list[str], lines: list[str], cleared: set[str]
) -> None:
    listed = empty_machines(tmp_path, monkeypatch)
    db = scoped_replays(tmp_path)

    code, out = cleanup(["run", *sweep, "--db", str(db), "--machines", str(listed)], NoCalls(), capsys)

    assert code == 0, out
    assert out.splitlines() == lines
    homes = {"J1": "claude-bot", "J2": "codex-bot", "J3": "claude-bot", "J4": "claude-bot", "W1": "claude-bot"}
    assert {job_id for job_id, bot in homes.items()
            if not any(replay_home(tmp_path, job_id, bot).iterdir())} == cleared
    assert {job_id for job_id, path in replay_dirs(db).items() if path is None} == cleared


def test_cli_bot_pass_names_only_its_own_replays(tmp_path: Path, capsys, monkeypatch) -> None:
    listed = empty_machines(tmp_path, monkeypatch)
    db = scoped_replays(tmp_path)

    def named(*sweep: str) -> set[str]:
        code, out = cleanup(["run", *sweep, "--dry-run", "--db", str(db), "--machines", str(listed)],
                            NoCalls(), capsys)
        assert code == 0, out
        return {re.fullmatch(r"replay: (?:would remove|kept) (\w+) .*", line)[1]
                for line in out.splitlines()[1:]}

    assert named("--bot", "claude-bot") == {"J1", "J3"}
    assert named("--bot", "codex-bot") == {"J2"}
    assert named("--backlog") == {"J1", "J2", "J3", "W1"}


def test_backlog_root_pass_has_no_replay_sweep(tmp_path: Path, capsys, monkeypatch) -> None:
    old, db = retired_jobs(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    database(tmp_path, [("J1", "t9", "done", OLD_REPLAY)])
    replay_telemetry(db, "J1", "claude-bot", replay_home(tmp_path))
    replay_files(replay_home(tmp_path))
    assert expire(tmp_path) == ReplayReport(removed={"J1": 150})

    code, out = cleanup(["run", "--backlog", "--root", f"pc:{old}", "--db", str(db)],
                        ShellTransport(tmp_path), capsys)

    assert code == 0, out
    assert out and not [line for line in out.splitlines() if line.startswith("replay:")]


def test_state_dir_with_root_is_refused(tmp_path: Path, capsys) -> None:
    db = database(tmp_path, [])

    code = job_cleanup.main(["run", "--backlog", "--root", "pc:/old/work", "--state-dir",
                             str(tmp_path / "state"), "--db", str(db)], clock=lambda: NOW)

    captured = capsys.readouterr()
    assert code == 2
    assert captured.err == "orch cleanup run: --state-dir does not apply to --root\n"
    assert captured.out == ""


def test_state_dir_home_is_named(tmp_path: Path, capsys, monkeypatch) -> None:
    listed = empty_machines(tmp_path, monkeypatch)
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY), ("J2", "t2", "done", OLD_REPLAY)])
    state = replay_files(tmp_path / "state" / "jobs" / "J1")
    waiter_home = replay_files(waiter.default_state_dir("claude-bot") / "jobs" / "J2")
    assert waiter_home.is_relative_to(tmp_path / "home")
    replay_telemetry(db, "J1", "claude-bot", state)
    replay_telemetry(db, "J2", "claude-bot", waiter_home)
    monkeypatch.chdir(tmp_path)

    def lines(*flags: str) -> list[str]:
        code, out = cleanup(["run", "--bot", "claude-bot", "--dry-run", "--db", str(db),
                             "--machines", str(listed), *flags], NoCalls(), capsys)
        assert code == 0, out
        return out.splitlines()[1:]

    assert lines() == ["replay: would remove J2 150 bytes", "replay: kept J1 unsafe-path"]
    named = ["replay: would remove J1 150 bytes", "replay: would remove J2 150 bytes"]
    assert lines("--state-dir", str(tmp_path / "other"), "--state-dir", str(tmp_path / "state")) == named
    assert lines("--state-dir", "state") == named


def test_replay_sweep_runs_after_the_device_lines_under_the_bot_lock(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = work_root(tmp_path)
    job_folder(root, "done1")
    db = database(tmp_path, [("done1", "t1", "done", OLD), ("J1", "t2", "done", OLD_REPLAY)])
    replay_telemetry(db, "J1", "claude-bot", replay_home(tmp_path))
    replay_files(replay_home(tmp_path))
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    real = job_cleanup.expire_replays
    locked = []

    def under_the_lock(db: Path, **kwargs) -> ReplayReport:
        with open(db.parent / "cleanup-claude-bot.lock", "a") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked.append(True)
        return real(db, **kwargs)

    monkeypatch.setattr(job_cleanup, "expire_replays", under_the_lock)

    code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)], ShellTransport(tmp_path), capsys)

    assert code == 0, out
    assert locked == [True]
    lines = out.splitlines()
    device = [index for index, line in enumerate(lines) if line.startswith("pc claude-bot ")]
    replay = [index for index, line in enumerate(lines) if line.startswith("replay: ")]
    assert device and replay and max(device) < min(replay), lines
    assert "replay: removed J1 150 bytes" in lines


BAD_DAYS = ("orch cleanup run: failed: replay: ORCH_REPLAY_RETENTION_DAYS must be a positive number"
            " of days, not 'abc'")


@pytest.mark.parametrize("devices", [(), ("pc",)], ids=["no targets", "an offline target"])
def test_bad_replay_retention_fails_the_cli_pass(
    tmp_path: Path, capsys, monkeypatch, devices: tuple[str, ...]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ORCH_REPLAY_RETENTION_DAYS", "abc")
    db = database(tmp_path, [("J1", "t1", "done", OLD_REPLAY)])
    replay_telemetry(db, "J1", "claude-bot", replay_home(tmp_path))
    replay_files(replay_home(tmp_path))
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, *devices))
    transport = ShellTransport(tmp_path)
    transport.offline.add("pc-claude-bot")

    code, out = cleanup(["run", "--bot", "claude-bot", "--db", str(db)], transport, capsys)

    assert code == 1, out
    lines = out.splitlines()
    assert [line for line in lines if line.startswith("replay: failed: ")] == [
        "replay: failed: ORCH_REPLAY_RETENTION_DAYS must be a positive number of days, not 'abc'"]
    assert not [line for line in lines if line.startswith("replay: ") and "remove" in line], lines
    if devices:
        assert lines[-1] == f"orch cleanup run: failed: pc claude-bot {work_root(tmp_path)}: ssh failed"
    else:
        assert lines[-1] == BAD_DAYS


def test_cli_replay_pass_changes_no_file_or_row(tmp_path: Path, capsys, monkeypatch) -> None:
    listed = empty_machines(tmp_path, monkeypatch)
    db = scoped_replays(tmp_path)
    for job_id, make in [("S1", _symlinked_generation), ("H1", _hard_linked_generation),
                         ("F1", _fifo_generation)]:
        database(tmp_path, [(job_id, "t9", "done", OLD_REPLAY)])
        replay_telemetry(db, job_id, "claude-bot", replay_home(tmp_path, job_id))
        make(replay_home(tmp_path, job_id))
    database(tmp_path, [("Y1", "t9", "done", OLD_REPLAY)])
    replay_telemetry(db, "Y1", "claude-bot", replay_home(tmp_path, "Y1"))
    replay_files(replay_home(tmp_path, "Y1"), when=NOW)
    (tmp_path / "cleanup-claude-bot.lock").touch()
    rows = rows_snapshot(db)
    files = tree_snapshot(tmp_path)

    outs = [cleanup(["run", *sweep, "--db", str(db), "--machines", str(listed)], NoCalls(), capsys)
            for sweep in (["--bot", "claude-bot", "--dry-run"], ["--backlog", "--dry-run"])]

    assert [code for code, _ in outs] == [0, 0], outs
    assert all("replay: kept Y1 young-generation" in out.splitlines() for _, out in outs), outs
    assert tree_snapshot(tmp_path) == files
    assert rows_snapshot(db) == rows
