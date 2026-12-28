from __future__ import annotations

import signal
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import device_monitor, device_pool, process_tree, queue as queue_module
from lib import qa_proof_placement as proof
from lib.dashboard import ATTENTION_REASONS
from lib.device_monitor import DeviceMonitor
from lib.placed_run import PlacedRun
from lib.qa_proof_placement import CAPABILITY_UNQUALIFIED, measure_host_capabilities
from lib.queue import JobRequest
from lib.remote import Exchanged
from tests.test_remote_start import TAG, FakeTransport, monitor_setup

SCOPE = process_tree.scope_unit(TAG)
CGROUP = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{SCOPE}"
RUNNER = 11
WORKER = 12
CHILD = 30
STRANGER = 40


class Box:
    def __init__(self, tmp_path: Path, *, finished: bool, stubborn: bool = False):
        self.queue, self.pool, config, self.job_id = monitor_setup(tmp_path, "claude", box=True)
        self.pool.attach_runner(
            self.job_id, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
        )
        self.pool.attach_worker(
            self.job_id, owner="claude", pid=WORKER, start="w", run_tag=TAG, run_scope=SCOPE
        )
        if finished:
            self.queue.finish(self.job_id, owner="claude", handoff_comment_id="c1")
        self.root = tmp_path / "cgroup"
        self.kill_file = self.root / CGROUP.lstrip("/") / "cgroup.kill"
        self.kill_file.parent.mkdir(parents=True)
        self.kill_file.write_text("0")
        self.listing = {
            CHILD: process_tree.Process(
                CHILD, ppid=1, start="c", tagged=True, group=CHILD, scope=SCOPE, cgroup=CGROUP
            ),
            STRANGER: process_tree.Process(
                STRANGER, ppid=1, start="x", tagged=False, group=STRANGER
            ),
        }
        self.stubborn = stubborn
        self.scans = 0
        self.signals: list[tuple[int, int, str]] = []
        self.monitor = DeviceMonitor(
            self.pool,
            config,
            FakeTransport(),
            alive=lambda *_: False,
            kill=self.kill,
            scan=self.scan,
            cgroup_root=self.root,
        )

    def scan(self, tag: str | None) -> dict[int, process_tree.Process]:
        self.scans += 1
        return {
            pid: process
            for pid, process in self.listing.items()
            if not process.tagged or tag == TAG
        }

    def kill(self, pid: int, sig: int) -> None:
        self.signals.append((pid, sig, self.kill_file.read_text()))
        if sig == signal.SIGKILL and not self.stubborn:
            self.listing.pop(pid, None)

    def reconcile(self):
        return self.monitor.reconcile(1000.0, 600.0, lambda *_: None)


def test_a_finished_box_job_with_a_dead_runner_has_its_tree_killed_then_its_slot_released(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, finished=True)

    result = box.reconcile()

    assert box.signals == [(CHILD, signal.SIGSTOP, "1"), (CHILD, signal.SIGKILL, "1")]
    assert result.stopped == (box.job_id,)
    assert result.released == (box.job_id,)
    assert box.pool.placement(box.job_id) is None


def test_a_running_box_jobs_tree_is_never_touched(tmp_path: Path) -> None:
    box = Box(tmp_path, finished=False)

    result = box.reconcile()

    assert box.signals == []
    assert box.scans == 0
    assert box.kill_file.read_text() == "0"
    assert result.released == () and result.stopped == ()
    assert box.pool.placement(box.job_id) is not None


def test_a_box_slot_is_kept_while_a_killed_member_survives_and_released_once_it_dies(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, finished=True, stubborn=True)

    first = box.reconcile()
    assert first.stopped == (box.job_id,) and first.released == ()
    assert box.pool.placement(box.job_id) is not None

    box.stubborn = False
    box.signals.clear()
    second = box.reconcile()
    assert box.signals == [(CHILD, signal.SIGSTOP, "1"), (CHILD, signal.SIGKILL, "1")]
    assert second.released == (box.job_id,)
    assert box.pool.placement(box.job_id) is None


def test_a_box_slot_is_kept_and_nothing_signalled_when_processes_cannot_be_listed(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, finished=True)

    def unknown(_tag: str | None) -> dict[int, process_tree.Process]:
        raise process_tree.ProcessesUnknown("cannot list /proc")

    box.monitor.scan = unknown
    result = box.reconcile()

    assert box.signals == []
    assert result.released == ()
    assert box.pool.placement(box.job_id) is not None


@pytest.mark.parametrize("stubborn", [False, True])
def test_a_box_runs_kill_never_signals_a_process_outside_its_tag_scope_and_session(
    tmp_path: Path, stubborn: bool
) -> None:
    box = Box(tmp_path, finished=True, stubborn=stubborn)

    box.reconcile()
    box.reconcile()

    assert box.signals and all(pid != STRANGER for pid, _, _ in box.signals)


OTHER_RUN = "b" * 32
REUSED = 50
OTHER_CHILD = 51


class StartlessWorkerPidReused:
    def __init__(self, tmp_path: Path, *, orphaned: bool, run_tag: str | None = None):
        self.queue, self.pool, config, self.job_id = monitor_setup(tmp_path, "claude", box=True)
        self.pool.attach_runner(
            self.job_id, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
        )
        self.pool.attach_worker(
            self.job_id, owner="claude", pid=REUSED, start=None, run_tag=run_tag
        )
        if orphaned:
            with self.queue.connect() as connection:
                device_pool.orphan_slot(connection, self.job_id, 100.0)
        else:
            self.queue.finish(self.job_id, owner="claude", handoff_comment_id="c1")
        self.listing = {
            REUSED: process_tree.Process(REUSED, ppid=1, start="other", tagged=False, group=REUSED),
            OTHER_CHILD: process_tree.Process(
                OTHER_CHILD, ppid=REUSED, start="o", tagged=False, group=REUSED
            ),
        }
        self.signals: list[tuple[int, int]] = []
        self.monitor = DeviceMonitor(
            self.pool,
            config,
            FakeTransport(),
            alive=lambda pid, _start: pid in self.listing,
            kill=lambda pid, sig: self.signals.append((pid, sig)),
            scan=self.scan,
            cgroup_root=tmp_path / "cgroup",
        )


    def scan(self, tag: str | None) -> dict[int, process_tree.Process]:
        return {
            pid: replace(process, tagged=tag == OTHER_RUN and pid == OTHER_CHILD)
            for pid, process in self.listing.items()
        }


@pytest.mark.parametrize("orphaned", [False, True], ids=["finished-slot", "orphan"])
def test_a_recorded_worker_pid_without_its_start_never_names_a_kill_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphaned: bool
) -> None:
    monkeypatch.setattr(device_monitor, "run_tag", lambda pid: OTHER_RUN if pid == REUSED else None)
    box = StartlessWorkerPidReused(tmp_path, orphaned=orphaned)

    result = box.monitor.reconcile(1000.0, 600.0, lambda *_: None)

    assert box.signals == []
    assert result.released == ()
    if not orphaned:
        assert box.pool.placement(box.job_id) is not None


@pytest.mark.parametrize("orphaned", [False, True], ids=["finished-slot", "orphan"])
def test_a_recorded_worker_pid_without_its_start_adopts_no_process_it_is_responsible_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphaned: bool
) -> None:
    disowned = process_tree.Process(52, ppid=1, start="d", tagged=False, group=52)
    monkeypatch.setattr(device_monitor.sys, "platform", "darwin")
    monkeypatch.setattr(device_monitor, "_responsible_pid", lambda pid: REUSED)
    box = StartlessWorkerPidReused(tmp_path, orphaned=orphaned, run_tag=TAG)
    box.listing[disowned.pid] = disowned

    box.monitor.reconcile(1000.0, 600.0, lambda *_: None)

    assert box.signals == []


@pytest.mark.parametrize(("worker_pid_live", "attempt"), [(True, "submitted"), (False, "ended")])
def test_a_forgotten_box_orphan_settles_its_attempt_only_when_its_pids_are_gone(
    tmp_path: Path, worker_pid_live: bool, attempt: str
) -> None:
    box = StartlessWorkerPidReused(tmp_path, orphaned=True)
    if not worker_pid_live:
        box.listing.clear()
    with box.queue.connect() as connection:
        proof.record_claim(connection, box.job_id, "claude", "claude-default", "box", 50.0, required=True)
        connection.execute(f"UPDATE {proof.ATTEMPTS_TABLE} SET state = 'submitted'")

    assert box.monitor.reconcile(1000.0, 600.0, lambda *_: None).forgotten == (box.job_id,)

    with box.queue.connect() as connection:
        assert connection.execute(f"SELECT state FROM {proof.ATTEMPTS_TABLE}").fetchone()[0] == attempt


def test_a_cancelled_claim_is_refused_at_every_start_gate(tmp_path: Path) -> None:
    def subdir(name: str) -> Path:
        path = tmp_path / name
        path.mkdir()
        return path

    q_runner, pool_runner, _cfg_runner, job_runner = monitor_setup(
        subdir("runner"), "claude", box=True
    )
    before_runner = pool_runner.placement(job_runner)
    assert before_runner is not None
    assert q_runner.stop(job_runner, actor="max").outcome == "stopped"
    with pytest.raises(queue_module.JobCancelledError):
        pool_runner.attach_runner(
            job_runner, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
        )
    assert pool_runner.placement(job_runner) == before_runner

    q_local, pool_local, _cfg_local, job_local = monitor_setup(
        subdir("local"), "claude", box=True
    )
    pool_local.attach_runner(
        job_local, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
    )
    before_local = pool_local.placement(job_local)
    assert before_local is not None
    assert q_local.stop(job_local, actor="max").outcome == "stopped"
    with pytest.raises(queue_module.JobCancelledError):
        pool_local.attach_worker(
            job_local,
            owner="claude",
            pid=WORKER,
            start="w",
            run_tag=TAG,
            run_scope=SCOPE,
            runner=RUNNER,
        )
    assert pool_local.placement(job_local) == before_local

    q_remote, pool_remote, _cfg_remote, job_remote = monitor_setup(
        subdir("remote"), "claude", box=False
    )
    pool_remote.attach_runner(
        job_remote, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
    )
    before_remote = pool_remote.placement(job_remote)
    assert before_remote is not None
    assert q_remote.stop(job_remote, actor="max").outcome == "stopped"
    with pytest.raises(queue_module.JobCancelledError):
        pool_remote.attach_worker(
            job_remote, owner="claude", remote=True, tag=TAG, runner=RUNNER
        )
    assert pool_remote.placement(job_remote) == before_remote

    q_gate, pool_gate, cfg_gate, job_gate = monitor_setup(
        subdir("gate"), "claude", box=True
    )
    pool_gate.attach_runner(
        job_gate, owner="claude", pid=RUNNER, start="r", alive=lambda *_: False
    )
    pool_gate.attach_worker(
        job_gate,
        owner="claude",
        pid=WORKER,
        start="w",
        run_tag=TAG,
        run_scope=SCOPE,
        runner=RUNNER,
    )
    before_gate = pool_gate.placement(job_gate)
    assert before_gate is not None
    device = cfg_gate.device(before_gate.device)
    assert device is not None
    placed = PlacedRun(
        pool=pool_gate,
        placement=before_gate,
        device=device,
        owner="claude",
        log=lambda _line: None,
        transport=FakeTransport(),
        account="claude-default",
        account_home=None,
        runner=RUNNER,
    )
    assert q_gate.stop(job_gate, actor="max").outcome == "stopped"
    called: list[bool] = []
    with pytest.raises(queue_module.JobCancelledError):
        placed.open_gate(WORKER, lambda: called.append(True))
    assert called == []
    assert pool_gate.placement(job_gate) == before_gate


def test_a_stopped_box_job_keeps_its_slot_while_its_runner_lives_then_is_killed_and_released(
    tmp_path: Path,
) -> None:
    box = Box(tmp_path, finished=False, stubborn=True)
    runner_alive = True
    box.monitor.alive = lambda pid, _start: runner_alive and pid == RUNNER
    assert box.queue.stop(box.job_id, actor="max").outcome == "stopped"

    while_runner_lives = box.reconcile()
    assert box.signals == []
    assert box.scans == 0
    assert while_runner_lives.stopped == () and while_runner_lives.released == ()
    assert box.pool.placement(box.job_id) is not None

    runner_alive = False
    while_child_stubborn = box.reconcile()
    assert box.signals == [(CHILD, signal.SIGSTOP, "1"), (CHILD, signal.SIGKILL, "1")]
    assert box.kill_file.read_text() == "1"
    assert while_child_stubborn.stopped == (box.job_id,)
    assert while_child_stubborn.released == ()
    assert box.pool.placement(box.job_id) is not None

    box.stubborn = False
    box.signals.clear()
    after_child_dies = box.reconcile()
    assert after_child_dies.released == (box.job_id,)
    assert box.pool.placement(box.job_id) is None


def test_a_stopped_remote_job_gets_sigterm_then_sigkill_after_60s_and_keeps_its_slot_until_gone(
    tmp_path: Path,
) -> None:
    queue, pool, config, job_id = monitor_setup(tmp_path, "codex", box=False)
    pool.attach_runner(job_id, owner="codex", pid=RUNNER, start="r", alive=lambda *_: False)
    pool.attach_worker(job_id, owner="codex", remote=True, tag=TAG, runner=RUNNER)
    assert queue.stop(job_id, actor="max").outcome == "stopped"
    transport = FakeTransport(check=1)
    runner_alive = True
    clock = [100.0]
    monitor = DeviceMonitor(
        pool,
        config,
        transport,
        alive=lambda pid, _start: runner_alive and pid == RUNNER,
        clock=lambda: clock[0],
    )
    lost: list[tuple[str, str, str]] = []

    def on_lost(lost_job: str, device: str, reason: str) -> None:
        lost.append((lost_job, device, reason))

    first = monitor.reconcile(990.0, 600.0, on_lost)
    assert first.stopped == () and first.released == ()
    assert transport.signals == []
    assert all(kind != "stop" for kind, _, _ in transport.calls)
    assert pool.placement(job_id) is not None

    runner_alive = False
    transport.calls.clear()

    at_1000 = monitor.reconcile(1000.0, 600.0, on_lost)
    assert at_1000.stopped == (job_id,) and at_1000.released == ()
    assert transport.signals == ["TERM"]
    assert pool.placement(job_id) is not None

    clock[0] = 130.0
    at_wall_jump = monitor.reconcile(5000.0, 600.0, on_lost)
    assert at_wall_jump.stopped == (job_id,) and at_wall_jump.released == ()
    assert transport.signals == ["TERM", "TERM"]
    assert pool.placement(job_id) is not None

    clock[0] = 160.0
    at_60s = monitor.reconcile(5030.0, 600.0, on_lost)
    assert at_60s.stopped == (job_id,) and at_60s.released == ()
    assert transport.signals == ["TERM", "TERM", "KILL"]
    assert pool.placement(job_id) is not None

    transport.check = 255
    clock[0] = 161.0
    when_unreachable = monitor.reconcile(5031.0, 600.0, on_lost)
    assert when_unreachable.stopped == () and when_unreachable.released == ()
    assert transport.signals == ["TERM", "TERM", "KILL"]
    assert pool.placement(job_id) is not None
    assert monitor._stop_signaled == {job_id: 100.0}

    transport.check = 0
    clock[0] = 162.0
    when_gone = monitor.reconcile(5032.0, 600.0, on_lost)
    assert when_gone.released == (job_id,)
    assert pool.placement(job_id) is None
    assert monitor._stop_signaled == {}
    assert lost == []


def test_remote_sigkill_waits_60s_after_first_sigterm_completes(tmp_path: Path) -> None:
    queue, pool, config, job_id = monitor_setup(tmp_path, "codex", box=False)
    pool.attach_runner(job_id, owner="codex", pid=RUNNER, start="r", alive=lambda *_: False)
    pool.attach_worker(job_id, owner="codex", remote=True, tag=TAG, runner=RUNNER)
    assert queue.stop(job_id, actor="max").outcome == "stopped"
    clock = [100.0]

    class SlowFirstStopTransport(FakeTransport):
        def run(self, argv, *, timeout: float) -> int:
            before = len(self.calls)
            code = super().run(argv, timeout=timeout)
            kind = self.calls[-1][0]
            if before == 0 and kind == "check":
                clock[0] += 40.0
            elif before == 1 and kind == "stop":
                clock[0] += 10.0
            return code

    transport = SlowFirstStopTransport(check=1)
    monitor = DeviceMonitor(
        pool,
        config,
        transport,
        alive=lambda *_: False,
        clock=lambda: clock[0],
    )

    first = monitor.reconcile(1000.0, 600.0, lambda *_: None)
    assert first.stopped == (job_id,)
    assert transport.signals == ["TERM"]
    assert clock[0] == 150.0

    clock[0] = 180.0
    at_30s = monitor.reconcile(1080.0, 600.0, lambda *_: None)
    assert at_30s.stopped == (job_id,)
    assert transport.signals == ["TERM", "TERM"]

    clock[0] = 209.0
    at_59s = monitor.reconcile(1109.0, 600.0, lambda *_: None)
    assert at_59s.stopped == (job_id,)
    assert transport.signals == ["TERM", "TERM", "TERM"]

    clock[0] = 210.0
    at_60s = monitor.reconcile(1110.0, 600.0, lambda *_: None)
    assert at_60s.stopped == (job_id,)
    assert transport.signals == ["TERM", "TERM", "TERM", "KILL"]


def test_failed_remote_sigterm_does_not_start_sigkill_countdown(tmp_path: Path) -> None:
    queue, pool, config, job_id = monitor_setup(tmp_path, "codex", box=False)
    pool.attach_runner(job_id, owner="codex", pid=RUNNER, start="r", alive=lambda *_: False)
    pool.attach_worker(job_id, owner="codex", remote=True, tag=TAG, runner=RUNNER)
    assert queue.stop(job_id, actor="max").outcome == "stopped"
    clock = [100.0]

    class FlakyStopTransport(FakeTransport):
        def __init__(self) -> None:
            super().__init__(check=1)
            self.stop_code = 255

        def run(self, argv, *, timeout: float) -> int:
            code = super().run(argv, timeout=timeout)
            if self.calls[-1][0] == "stop":
                return self.stop_code
            return code

    transport = FlakyStopTransport()
    monitor = DeviceMonitor(
        pool,
        config,
        transport,
        alive=lambda *_: False,
        clock=lambda: clock[0],
    )

    failed = monitor.reconcile(1000.0, 600.0, lambda *_: None)
    assert failed.stopped == () and failed.released == ()
    assert transport.signals == ["TERM"]
    assert monitor._stop_signaled == {}

    transport.stop_code = 0
    clock[0] = 200.0
    first_ok = monitor.reconcile(1100.0, 600.0, lambda *_: None)
    assert first_ok.stopped == (job_id,)
    assert transport.signals == ["TERM", "TERM"]
    assert monitor._stop_signaled == {job_id: 200.0}

    clock[0] = 259.0
    monitor.reconcile(1159.0, 600.0, lambda *_: None)
    assert transport.signals == ["TERM", "TERM", "TERM"]

    clock[0] = 260.0
    monitor.reconcile(1160.0, 600.0, lambda *_: None)
    assert transport.signals == ["TERM", "TERM", "TERM", "KILL"]


def test_stop_signaled_is_pruned_when_a_slot_is_released_externally(tmp_path: Path) -> None:
    queue, pool, config, job_id = monitor_setup(tmp_path, "codex", box=False)
    pool.attach_runner(job_id, owner="codex", pid=RUNNER, start="r", alive=lambda *_: False)
    pool.attach_worker(job_id, owner="codex", remote=True, tag=TAG, runner=RUNNER)
    assert queue.stop(job_id, actor="max").outcome == "stopped"
    transport = FakeTransport(check=1)
    monitor = DeviceMonitor(pool, config, transport, alive=lambda *_: False)

    monitor.reconcile(1000.0, 600.0, lambda *_: None)
    assert job_id in monitor._stop_signaled

    assert pool.release(job_id, owner="codex")
    monitor.reconcile(1010.0, 600.0, lambda *_: None)
    assert monitor._stop_signaled == {}


@pytest.fixture
def capability_monitor(tmp_path: Path):
    now = [1000.0]
    queue, pool, config, _ = monitor_setup(tmp_path, "claude", box=False, now=now)
    rules: set[str] = set()
    measured: list[tuple[float, set[str]]] = []
    monitor = DeviceMonitor(
        pool, config, FakeTransport(), capability_rules=lambda: rules,
        measure_capabilities=lambda _config, needed, at: measured.append((at, set(needed))),
    )

    def poll(at: float) -> list[tuple[float, set[str]]]:
        now[0] = at
        measured.clear()
        monitor.check_capabilities(at)
        return list(measured)

    return SimpleNamespace(queue=queue, pool=pool, rules=rules, poll=poll)


def _need_docker(queue) -> None:
    queue.enqueue(JobRequest(
        repo="owner/repo", ticket_id="9", action="build", recipient="claude", source_comment_id="9",
        timeout_seconds=60, detail='{"required_capabilities":{"docker":1800}}',
    ), dedupe_key="9")


def test_docker_is_probed_only_once_a_project_opts_in_then_every_ten_minutes(capability_monitor) -> None:
    rig = capability_monitor
    assert rig.poll(1000.0) == []
    rig.rules.add("docker")
    assert rig.poll(1030.0) == [(1030.0, {"docker"})]
    assert rig.poll(1629.0) == []
    assert rig.poll(1630.0) == [(1630.0, {"docker"})]


def test_a_queued_docker_job_is_probed_for_at_once_and_faster_while_held(capability_monitor) -> None:
    rig = capability_monitor
    _need_docker(rig.queue)
    assert rig.poll(1000.0) == [(1000.0, {"docker"})]
    assert rig.pool.claim("claude") is None
    assert rig.poll(1119.0) == []
    assert rig.poll(1120.0) == [(1120.0, {"docker"})]


def test_a_probe_the_monitor_runs_lets_the_held_job_be_claimed(tmp_path: Path) -> None:
    queue, pool, config, _ = monitor_setup(tmp_path, "claude", box=False)
    scripts = []

    class Answers:
        def exchange(self, argv, *, timeout, input=b""):
            scripts.append(argv[-1])
            user = "claude-bot" if "claude-bot" in " ".join(argv) else argv[-4]
            reply = f"ORCH-PROOF-BEGIN\nORCH-PROOF-USER {user}\nORCH-PROOF-CAP 0 0\nORCH-PROOF-END\n"
            return Exchanged(0, reply.encode(), "")

    monitor = DeviceMonitor(
        pool, config, FakeTransport(),
        measure_capabilities=partial(measure_host_capabilities, queue.connect, Answers()),
    )
    _need_docker(queue)
    assert pool.claim("claude") is None
    assert monitor.check_capabilities(1000.0) is True
    assert scripts and all("docker" in script and "info" in script for script in scripts)
    claimed, placed = pool.claim("claude")
    assert (claimed.request.ticket_id, placed.device) == ("9", "pc")


def test_the_dashboard_shows_the_missing_capability_reason() -> None:
    assert CAPABILITY_UNQUALIFIED in ATTENTION_REASONS
