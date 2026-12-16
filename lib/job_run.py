"""`orch job run`: run a job's command under an orch-owned heartbeat (#49).

Bots used to hand-roll `while true; do orch job heartbeat ...; sleep; done`
loops, and one outlived its job by hours. Here the heartbeat lives in the
same process that runs the command:

* the first heartbeat is sent before the command starts, so a job that is
  not running (or not this bot's) is refused and nothing runs;
* it then beats every `interval` seconds on a daemon thread (by default
  every 15 seconds, or a third of the job's timeout if that is shorter; an
  --interval override is capped at 30 seconds and at a third of the
  timeout, so a live job never looks stale: lib/job_state.py);
* it stops for good on the first QueueError (the job was finished, failed,
  cancelled or timed out, e.g. by the command's own `orch job done`), and
  retries transient storage errors at the next interval; on JobCancelledError,
  a local run stops its command (SIGTERM, then SIGKILL after the kill grace)
  without starting one whose gate has not yet opened;
* it stops when the command exits, and dies with this process, so no loop
  can outlive the job;
* with a `Budget` (#199: the job's timeout_seconds, printed in the brief),
  a command still running when the wall clock runs out is stopped: SIGTERM,
  then SIGKILL after KILL_GRACE_SECONDS, and run returns only once the
  child is reaped, so its death is confirmed before the job can fail and
  T6 can retry it. A remote run's Control is stopped instead, and
  lib/placed_run.py confirms its worker gone on the device; a run past its
  budget returns a failing status even when its command exited 0;
* every process the command started dies with it (#199 r1): the command
  runs with RUN_TAG_ENV set to a fresh tag, run tracks its process tree
  while it runs, and once it has exited run stops (SIGSTOP), then kills
  (SIGKILL), every live process that carries the tag or descends from a
  tracked one, and returns only when none is left;
* death counts only once a look at this machine's processes succeeds and
  finds none of the run left (#199 r4): while `ps` or /proc cannot be read,
  run keeps beating and holds the job and its slot, so T6 cannot retry it;
* on Linux, run is the command's child subreaper while it runs (#199 r2),
  so a descendant orphaned between two looks, even one that dropped the tag
  and left the session, is reparented to run rather than to init, and is
  killed with the rest;
* on Linux, a gated command is spawned by `systemd-run --scope` into its
  own systemd user scope (lib/process_tree.py scope_prefix), and run waits
  for the gate to start inside it before `started` records it, so every
  descendant, even one that left the session and dropped the tag, stays
  findable by the scope; a user with no usable user manager or Linger off
  gets a log line saying the run is uncontained, and the command still runs;
* on Linux, the gate raises the command's oom_score_adj to 800 (#1229,
  lib/oom.py), so the OOM killer takes the worker and its children before
  run; a refused write is logged and the command still runs;
* on macOS the command runs as the child of an anchor that is its own
  responsible process (#329, #846), an identity every descendant inherits;
  the anchor keeps the worker pid and lives until the run's kill round, so
  a descendant reparented to launchd, even after its parent exited, is
  killed with the rest;
* with a `cpu_cap` (#1221), a gated command's pid is pinned before its gate
  opens to cpu_cap CPUs (lib/harness_env.py cpu_window), which the command
  and every descendant inherit; where affinity is unavailable a log line
  says so, and the env cap the caller passed still applies;
* with a `steer` (#3426), a command that ran to its own exit, inside its
  budget and not cancelled, can be followed by another argv under the same
  heartbeat, handlers, subreaper, setup and teardown; while each command
  runs, `steer.tick()` is asked about once every `steer.poll_seconds`
  whether to keep it, stop it so another argv can follow, or cancel the
  run as a job cancel does; between commands, a paused run starts none and
  asks `steer.idle()` on the same cadence for the argv that resumes it;
  a command after the first reads stdin from /dev/null, and an optional
  `steer.finish()` runs once the last command and its reader are done.

`run` never finishes the job: `orch job done` stays the bot's call.
"""

from __future__ import annotations

import ctypes
import math
import os
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import IO, Literal, Protocol, TypeGuard

from lib import oom
from lib.harness_env import cpu_window
from lib.job_state import HEARTBEAT_SECONDS, KILL_GRACE_SECONDS, MAX_HEARTBEAT_SECONDS
from lib.process_tree import (
    RUN_TAG_ENV,
    ProcessesUnknown,
    Tree,
    _one_line,
    _responsible_pid,
    entered_scope,
    processes,
    scope_prefix,
)
from lib.queue import JobCancelledError, QueueError
from lib.remote import KEEPER

FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
# How long run waits, once the command has exited, for `output` to drain the
# rest of its stdout (a process the command left behind may hold the pipe).
OUTPUT_GRACE_SECONDS = 5.0
BUDGET_PAUSE_POLL_SECONDS = 0.2
TRANSIENT_ERRORS = (sqlite3.Error, OSError)
# #199: how long a command past its budget has between SIGTERM and SIGKILL.
WALL_CLOCK = "wall-clock"
# How often run looks at the command's process tree while it runs.
TRACK_SECONDS = 1.0
# prctl(2) options for a child subreaper (Linux).
PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37

Beat = Callable[[], object]
Log = Callable[[str], None]


class Steer(Protocol):
    poll_seconds: float

    def tick(self) -> Literal["keep", "stop", "cancel"]: ...

    def after(self, by_itself: bool) -> Sequence[str] | Literal["paused", "end"]: ...

    def idle(self) -> Sequence[str] | Literal["paused", "cancel"]: ...


def _is_argv(value: object) -> TypeGuard[Sequence[str]]:
    return (
        not isinstance(value, str) and isinstance(value, Sequence) and bool(value)
        and all(isinstance(arg, str) for arg in value)
    )


# With `started`, the command is spawned behind this gate: it waits for
# "go" on the pipe whose read end is fd argv[1], then execs the command
# (same pid). "go" is written only after `started` has recorded the pid, so
# a runner that dies, or cannot record it, closes the pipe first and the
# command never runs. Before the exec it puts back the signal dispositions
# Python changed at its own start-up, as Popen does for a direct command.
# argv[2] is a close-on-exec report pipe, argv[3] the run's order socket
# for the anchor (-1 for none). The gate writes "g" on the report first,
# or "a" when it will exec the anchor below, so EOF before that byte means
# the gate never ran (#1140 r1 f-1: a systemd-run that failed). After it,
# EOF with no byte means the exec happened (#99 A2), a byte "x" means the
# command could not be exec'd, and a byte "n" means the gate read no "go"
# and exited 125.
# On macOS (#846) the gate instead execs _ANCHOR disclaimed (#329), same
# pid: the anchor is its own responsible process and starts the command as
# its child, so the command and every descendant name the anchor, an
# identity none can shed. The anchor outlives the command, so that name
# stays live for the run's kill round.
_GATE = """\
import os, signal, sys
if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
fd, report, order = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
anchor = sys.platform == "darwin"
try:
    os.write(report, b"a" if anchor else b"g")
except OSError:
    pass
go = os.read(fd, 3) == b"go\\n"
os.close(fd)
if not go:
    try:
        os.write(report, b"n")
    except OSError:
        pass
    sys.exit(125)
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
if sys.platform.startswith("linux"):
    try:
        with open("/proc/self/oom_score_adj", "w") as adj:
            adj.write("WORKER_ADJ")
    except OSError as exc:
        print(f"orch job run: worker oom_score_adj left as is (not WORKER_ADJ): {exc}", file=sys.stderr)

def disclaimed_exec(argv):
    import ctypes
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    def check(err, what):
        if err:
            raise OSError(err, f"{what}: {os.strerror(err)}")
    attr = ctypes.c_void_p()
    check(libc.posix_spawnattr_init(ctypes.byref(attr)), "posix_spawnattr_init")
    POSIX_SPAWN_SETEXEC = 0x40
    check(libc.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(POSIX_SPAWN_SETEXEC)), "setexec")
    check(libc.responsibility_spawnattrs_setdisclaim(ctypes.byref(attr), 1), "disclaim")
    args = (ctypes.c_char_p * (len(argv) + 1))(*map(os.fsencode, argv), None)
    env = [key + b"=" + value for key, value in os.environb.items()]
    envp = (ctypes.c_char_p * (len(env) + 1))(*env, None)
    err = libc.posix_spawnp(None, args[0], None, ctypes.byref(attr), args, envp)
    raise OSError(err, f"posix_spawnp: {os.strerror(err)}")

if anchor:
    os.environ["ORCH_RUN_ORDER_FD"] = str(order)
try:
    if anchor:
        disclaimed_exec([sys.executable, "-I", "-S", "-c", ANCHOR, str(report), *sys.argv[4:]])
    os.set_inheritable(report, False)
    if order >= 0:
        os.set_inheritable(order, False)
    os.execvp(sys.argv[4], sys.argv[4:])
except Exception as exc:
    os.write(report, b"x")
    print(f"orch job run: cannot start {sys.argv[4]}: {exc}", file=sys.stderr)
    sys.exit(127)
"""

# The macOS anchor (#846). It writes "s" on the report pipe (argv[1]) once
# the command started, or "x" if it could not, then the command's exit
# status and a newline once it exits. It forwards SIGTERM and SIGHUP; SIGINT
# reaches the command through their shared process group. For each signal
# it gets while the command has not exited it writes "f" after "s" and
# before the status, so run can tell a signal the live command got from a
# late one; one it got before "s" is written only if the command was not
# killed by a signal, whose status already says so.
# Given an order socket (fd ORCH_RUN_ORDER_FD) it catches SIGCHLD, so the
# command's exit lands there in the order the kernel delivered it against
# the signals run catches (#3428), and the anchor reaps the command only
# after that handler ran: a command that is gone has its exit there.
# It reaps the command with waitpid, as macOS Python before 3.13 has no
# waitid. It never exits on its own: only the run's kill round ends it.
_ANCHOR = """\
import os, signal, subprocess, sys, time
report = int(sys.argv[1])
order = int(os.environ.pop("ORCH_RUN_ORDER_FD", "-1"))
os.set_inheritable(report, False)
woken = None
if order >= 0:
    os.set_inheritable(order, False)
    woken, wake = os.pipe()
    signal.signal(signal.SIGCHLD, lambda signum, frame: os.write(wake, b"c"))
    signal.set_wakeup_fd(order)
child = None
status = None
ready = False
before_child = []
owed = 0

def say(message):
    try:
        os.write(report, message)
    except OSError:
        pass

def gone():
    global status
    if status is None:
        try:
            pid, wait_status = os.waitpid(child.pid, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid:
            status = os.waitstatus_to_exitcode(wait_status)
    return status is not None

def deliver(signum):
    global owed
    if gone():
        return
    if signum != signal.SIGINT:
        os.kill(child.pid, signum)
    if ready:
        say(b"f")
    else:
        owed += 1

def forward(signum, frame):
    if child is None:
        before_child.append(signum)
    else:
        deliver(signum)

for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    if signal.getsignal(signum) is not signal.SIG_IGN:
        signal.signal(signum, forward)
try:
    child = subprocess.Popen(sys.argv[2:])
except Exception as exc:
    say(b"x")
    print(f"orch job run: cannot start {sys.argv[2]}: {exc}", file=sys.stderr)
    sys.exit(127)
for signum in before_child:
    if not gone():
        os.kill(child.pid, signum)
        owed += 1
say(b"s")
ready = True
while status is None:
    if woken is not None:
        os.read(woken, 64)
    try:
        pid, wait_status = os.waitpid(child.pid, 0 if woken is None else os.WNOHANG)
    except ChildProcessError:
        continue
    if pid:
        status = os.waitstatus_to_exitcode(wait_status)
if status >= 0:
    say(b"f" * owed)
say(b"%d\\n" % status)
while True:
    time.sleep(3600)
"""
_GATE = _GATE.replace("ANCHOR", repr(_ANCHOR)).replace("WORKER_ADJ", str(oom.WORKER_ADJ))


def gate_argv(read_end: int, report: int, order: int, argv: list[str]) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", _GATE, str(read_end), str(report), str(order), *argv]


def heartbeat_interval(timeout_seconds: float, override: float | None) -> float:
    """Every 15 seconds or a third of the job timeout, whichever is shorter.

    An explicit override above 0 is capped at MAX_HEARTBEAT_SECONDS (below
    every stale threshold orch.yml allows) and at a third of the timeout.
    """
    if not timeout_seconds > 0:
        raise ValueError(f"the job's timeout_seconds ({timeout_seconds:g}) must be positive")
    limit = min(timeout_seconds / 3, MAX_HEARTBEAT_SECONDS)
    if override is None:
        return min(limit, HEARTBEAT_SECONDS)
    if not math.isfinite(override) or override <= 0:
        raise ValueError("--interval must be a number above 0")
    return min(override, limit)


class Budget:
    """A job's wall-clock budget (#199), from when `orch job run` started it."""

    def __init__(
        self,
        seconds: float,
        *,
        grace: float = KILL_GRACE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        max_pause_seconds: float = 1800,
    ):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("the wall-clock budget must be a number of seconds above 0")
        if not math.isfinite(max_pause_seconds) or max_pause_seconds < 0:
            raise ValueError("the pause credit must be a number of seconds of at least 0")
        self.seconds = seconds
        self.grace = grace
        self.clock = clock
        self.max_pause_seconds = max_pause_seconds
        self.started = clock()
        self.expired = False
        self.signum: int | None = None
        self._lock = threading.Lock()
        self._paused_at: float | None = None
        self._paused_for = 0.0

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused_at is not None

    def pause(self) -> None:
        with self._lock:
            if self._paused_at is None:
                self._paused_at = self.clock()

    def resume(self) -> None:
        with self._lock:
            if self._paused_at is not None:
                self._paused_for += self.clock() - self._paused_at
                self._paused_at = None

    def remaining(self) -> float:
        with self._lock:
            now = self.clock()
            paused_for = self._paused_for
            if self._paused_at is not None:
                paused_for += now - self._paused_at
        credit = min(self.max_pause_seconds, paused_for)
        return max(0.0, self.started + self.seconds + credit - now)

    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started)

    def describe(self) -> str:
        if self.seconds % 60:
            return f"{self.seconds:g}-second wall-clock budget"
        return f"{self.seconds / 60:g}-minute wall-clock budget"


class Heartbeat:
    def __init__(
        self,
        beat: Beat,
        interval: float,
        log: Log,
        on_end: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
    ):
        self._beat = beat
        self._interval = interval
        self._log = log
        self._on_end = on_end
        self._on_cancel = on_cancel
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="orch-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._beat()
            except JobCancelledError as exc:
                if self._on_cancel is not None:
                    self._on_cancel()
                if self._on_end is not None:
                    self._on_end()
                self._log(f"heartbeat stopped: {_one_line(exc)}")
                return
            except QueueError as exc:
                if self._on_end is not None:
                    self._on_end()
                self._log(f"heartbeat stopped: {_one_line(exc)}")
                return
            except TRANSIENT_ERRORS as exc:
                self._log(f"heartbeat failed, retrying: {_one_line(exc)}")


def run(
    argv: Sequence[str],
    *,
    beat: Beat,
    interval: float,
    log: Log,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    setup: Callable[[], Path | None] | None = None,
    teardown: Callable[[], None] | None = None,
    started: Callable[[int], None] | None = None,
    open_gate: Callable[[int, Callable[[], None]], None] | None = None,
    output: Callable[[IO[bytes]], None] | None = None,
    feed: Callable[[IO[bytes]], None] | None = None,
    duplex: Callable[[IO[bytes], IO[bytes]], None] | None = None,
    execed: Callable[[], None] | None = None,
    budget: Budget | None = None,
    cpu_cap: int | None = None,
    steer: Steer | None = None,
) -> int:
    """Beat once, run argv with a heartbeat, and return its exit status.

    A failing first beat propagates and the command never starts. A command
    killed by a signal returns 128 + the signal number; one that cannot be
    started returns 127. `setup` runs under the heartbeat before the command
    (its path, if any, becomes the working directory); `teardown` runs after
    the heartbeat stops, whenever setup succeeded.

    Signals: SIGTERM and SIGHUP are forwarded to the command. SIGINT is not:
    the command shares this process group, so a Ctrl-C or group SIGINT
    reaches it directly, and this process waits for it to exit. The handlers
    are Python handlers, never SIG_IGN, so the command starts with default
    dispositions (a disposition the caller already set to SIG_IGN is left
    alone and inherited, as for any command). A signal that arrives before
    the command starts is not dropped: during setup, or before a gated
    command's gate opens, it means the command never runs (exit 128 + the
    signal); during the spawn of an ungated command it is sent to the
    command once it exists. `started` gets the command's pid before the
    command may run (the device pool records it as the job's worker): the
    process waits at a gate until `started` returns, so a command never runs
    unrecorded. If `started` raises, the gate is closed, the command never
    runs, and 127 is returned. With `open_gate`, run hands it the pid and a
    callable that writes "go" instead of writing it itself, so the caller can
    check, under its own lock, that the command may still run (#462). If
    `open_gate` raises, the command never runs and 127 is returned, as for
    `started`. `execed` is called once the gated command was
    exec'd (or the gate ended without saying it could not exec), never for
    a command that did not start: its status alone cannot say (#99 A2).

    `output` (issue #93, lib/telemetry.py) takes the command's stdout: when
    given, stdout is a pipe and `output(pipe)` runs on a daemon thread until
    the pipe closes. After the command exits run waits up to
    OUTPUT_GRACE_SECONDS for it, then returns either way.

    `feed` takes the command's stdin on a separate daemon thread after the
    command starts. Returning from it closes the pipe. It can run alongside
    `output` and has the same bounded wait after the command exits.

    `duplex` (#3284) takes the command's stdin and stdout: when given, both
    are pipes and `duplex(stdin, stdout)` runs where `output` would, with the
    same wait. It owns stdin, so closing it is how the command sees EOF.
    Passing both `output` and `duplex` raises ValueError.

    `budget` (#199): a command still running when it runs out gets SIGTERM,
    then SIGKILL after budget.grace seconds; run returns once it is reaped,
    with budget.expired set and budget.signum the last signal sent.

    `cpu_cap` (#1221): a gated command is pinned to that many of the CPUs it
    may use before its gate opens, so every descendant inherits the pin.

    `steer` (#3426): every command waits at a gate, even without `started`.
    Once a command exits on its own and is reaped, run
    calls `steer.after(True)`, which returns the next argv or "end". The
    next argv runs with its own run tag, scope, session keeper, gate and
    reader, in the same working directory and with the same `output` or
    `duplex`, and reads stdin from /dev/null unless `feed` or `duplex` is
    set; run returns the last command's status. A return that is
    neither "end" nor a non-empty sequence of strings raises TypeError once
    the command is reaped. A next argv that cannot start returns 127
    without another call to `after`. The run stops without calling `after`,
    or before the gate of the argv it returned opens, on a cancel, a heartbeat
    stopped by any other queue error (the command is left to exit on its
    own), a budget that ran out (even after the command exited, which
    leaves budget.expired unset), a signal sent to the live command (SIGINT
    counts while the command is alive, though it reaches the command only
    through the process group), or a command killed by a signal. A cancel
    seen before run returns gives 128 + SIGTERM; otherwise run returns the
    last command's status. A signal caught once the command has exited is
    queued instead, judged by when the signal was delivered, not when its
    handler runs. `after` still runs, but the argv it returns never starts
    and run returns 128 + the first such signal (#3428).

    `steer.poll_seconds` must be a finite number above 0, or run raises
    ValueError before the first beat. While each command runs, run calls
    `steer.tick()` about once every poll_seconds, counted from the end of
    the previous call, and never once the command exited, the run was
    cancelled or its budget ran out. "keep" lets the command run; "cancel"
    stops it as a job cancel does (128 + SIGTERM, no call to `after`);
    "stop" stops it as a budget does (SIGTERM, then SIGKILL after the grace)
    without marking the budget, then run calls `steer.after(False)`, also
    when the command exited on its own in that poll. A stopped command's
    status never becomes the run's: run returns the last status of a
    command that exited on its own, or 128 + SIGTERM if none did. A runner
    signal sent to the live command during a stop still halts the run.
    Anything else raises TypeError once the command is killed and reaped.

    `steer.after` may also return "paused": no command runs, and run calls
    `steer.idle()` about once every poll_seconds, counted from the end of
    the previous call, until it returns the next argv, which then starts as
    one from `after` does. "paused" keeps waiting; "cancel" ends the run as a
    job cancel does (128 + SIGTERM). Anything else raises TypeError. The
    pause ends without another call to `idle` on a cancel (128 + SIGTERM), a
    runner signal (128 + that signal), a heartbeat stopped by any other
    queue error (the last status), or a budget that ran out, which sets
    budget.expired and returns 128 + SIGTERM. A budget paused by the steer
    runs out once the pause outlasts its credit (max_pause_seconds).

    A steer with a `finish` method has it called once, whatever ended the
    run, after the last command and the runner's other processes are reaped
    and its reader is joined, and before the heartbeat stops and teardown
    runs.
    """
    if output is not None and duplex is not None:
        raise ValueError("run takes output or duplex, not both")
    if feed is not None and duplex is not None:
        raise ValueError("run takes feed or duplex, not both")
    if steer is not None:
        poll = getattr(steer, "poll_seconds", None)
        if (
            not isinstance(poll, (int, float)) or isinstance(poll, bool)
            or not math.isfinite(poll) or poll <= 0
        ):
            raise ValueError("steer.poll_seconds must be a finite number of seconds above 0")
    beat()
    cancelled = threading.Event()
    ended = threading.Event()
    opening = threading.Lock()

    def under_gate(event: threading.Event) -> Callable[[], None]:
        def set_event() -> None:
            with opening:
                event.set()
        return set_event

    heartbeat = Heartbeat(
        beat, interval, log, on_cancel=under_gate(cancelled),
        on_end=under_gate(ended) if steer is not None else None,
    )
    child: subprocess.Popen[bytes] | None = None
    keeper: subprocess.Popen[bytes] | None = None
    reader: threading.Thread | None = None
    writer: threading.Thread | None = None
    reaper: bool | None = None
    status: int | None = None
    gate: int | None = None
    pending: list[int] = []
    previous: dict[int, object] = {}
    at_gate = False
    own = False
    by_steer = False
    waited = False
    exited: _Exit | None = None
    anchored: bool | None = None
    spawning: list[int] = []
    order: _DeliveryOrder | None = None
    asked: list[int] = []
    sent: list[int] = []
    late: list[int] = []

    def kill(signum: int) -> None:
        assert child is not None
        try:
            os.kill(child.pid, signum)
        except ProcessLookupError:
            pass

    def caught_alive(signum: int) -> bool:
        assert order is not None
        return order.pop_caught_before_exit(signum, bool(anchored))

    def settle(signum: int, running: bool) -> None:
        if anchored:
            kill(signum)
            (sent if running else asked).append(signum)
            return
        if running and signum != signal.SIGINT:
            kill(signum)
        (sent if running else late).append(signum)

    def bar() -> None:
        if gate is not None:
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, gate, inheritable=False)
            finally:
                os.close(null)

    def close_gate() -> None:
        nonlocal gate
        if gate is not None:
            fd, gate = gate, None
            os.close(fd)

    def spent() -> bool:
        return budget is not None and (budget.expired or budget.remaining() <= 0)

    def halted() -> bool:
        return cancelled.is_set() or ended.is_set() or bool(sent)

    def stopped() -> bool:
        return spent() or halted()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        if child is None or at_gate:
            pending.append(signum)
            bar()
            if steer is not None and child is None:
                late.append(signum)
            elif steer is not None:
                spawning.append(signum)
        elif steer is None:
            if signum != signal.SIGINT and child.poll() is None:
                child.send_signal(signum)
        elif waited:
            late.append(signum)
        else:
            settle(signum, caught_alive(signum))

    def shut() -> None:
        nonlocal status
        if status is not None:
            fd, status = status, None
            os.close(fd)

    def launch(argv: Sequence[str], last: int | None = None) -> int:
        nonlocal child, keeper, reader, writer, status, gate, at_gate, own, waited, exited
        nonlocal anchored, by_steer
        own = False
        by_steer = False
        waited = False
        exited = None
        anchored = None
        spawning.clear()
        if order is not None:
            order.forget()
        asked.clear()
        tag = secrets.token_hex(16)
        try:
            others = frozenset({(pid, process.start) for pid, process in processes(tag).items()})
        except ProcessesUnknown as exc:
            log(f"not starting {argv[0]}: {exc}")
            return 127
        tagged = {**(dict(env) if env is not None else os.environ), RUN_TAG_ENV: tag}
        try:
            keeper = _session_keeper(tagged)
        except OSError as exc:
            log(f"not starting {argv[0]}: cannot start the session keeper: {_one_line(exc)}")
            return 127
        if pending:
            log(f"not starting {argv[0]}: got signal {pending[0]}")
            return 128 + pending[0]
        if cancelled.is_set():
            log(f"not starting {argv[0]}: the job was cancelled")
            return 128 + signal.SIGTERM
        if last is not None and stopped():
            log(f"not starting {argv[0]}: the run was stopped")
            return last
        spawn = list(argv)
        read_end = report_read = report_write = -1
        gated = started is not None or sys.platform == "darwin" or steer is not None
        prefix = scope_prefix(tag, tagged, log) if started is not None else []
        if gated:
            read_end, gate = os.pipe()
            report_read, report_write = os.pipe()
            spawn = [*prefix, *gate_argv(read_end, report_write, -1 if order is None else order.anchor.fileno(), spawn)]
        at_gate = gated
        try:
            child = subprocess.Popen(
                spawn,
                cwd=cwd,
                env=tagged,
                pass_fds=(
                    (read_end, report_write, *([] if order is None else [order.anchor.fileno()]))
                    if gated else ()
                ),
                stdin=(
                    subprocess.PIPE if feed is not None or duplex is not None
                    else subprocess.DEVNULL if last is not None else None
                ),
                stdout=subprocess.PIPE if output is not None or duplex is not None else None,
            )
        except (OSError, ValueError) as exc:
            log(f"cannot start {argv[0]}: {_one_line(exc)}")
            return 127
        finally:
            if gated:
                os.close(read_end)
                os.close(report_write)
                if child is None:
                    close_gate()
                    os.close(report_read)
        if duplex is not None:
            reader = threading.Thread(
                target=duplex, args=(child.stdin, child.stdout), name="orch-output", daemon=True
            )
        elif output is not None:
            reader = threading.Thread(
                target=output, args=(child.stdout,), name="orch-output", daemon=True
            )
        if reader is not None:
            reader.start()

        def tree_of(scope: str | None) -> Tree:
            assert child is not None
            return Tree(
                child.pid, tag, adopts=reaper is not None, others=others,
                responsible=_responsible_pid if sys.platform == "darwin" else None,
                scope=scope,
            )

        if gated:

            def unstart() -> None:
                close_gate()
                os.close(report_read)
                tree_of(None).end(log)
                child.wait()

            try:
                opened = _await_gate(
                    child, report_read, budget, pending, cancelled,
                    lambda: last is not None and stopped(),
                )
            except BaseException:
                unstart()
                raise
            if isinstance(opened, bool):
                anchored = opened
            else:
                unstart()
                log(f"not starting {argv[0]}: {opened}")
                if pending:
                    return 128 + pending[0]
                if opened == "the job was cancelled":
                    return 128 + signal.SIGTERM
                if last is not None and stopped():
                    return last
                return 127
        scope = entered_scope(child.pid, tag, log) if prefix else None
        if gated and cpu_cap is not None:
            _cap_cpus(child.pid, tag, cpu_cap, log)
        if gated:
            status = report_read
            stopped_before_go = False

            def go() -> None:
                nonlocal at_gate, stopped_before_go
                over = last is not None and spent()
                with opening:
                    if pending or cancelled.is_set() or over or (last is not None and halted()):
                        stopped_before_go = True
                        return
                    assert gate is not None
                    if order is not None:
                        order.drop_exits_before_go()
                    try:
                        os.write(gate, b"go\n")
                    except BrokenPipeError:
                        pass  # the gate already died (a forwarded signal); its status says so
                    at_gate = False

            step = "could not record worker pid"
            try:
                if started is not None:
                    started(child.pid)
                step = "gate not opened for worker pid"
                if open_gate is not None:
                    open_gate(child.pid, go)
                else:
                    go()
            except Exception as exc:
                close_gate()  # the gate reads EOF: the command never runs
                shut()
                log(f"not starting {argv[0]}: {step} {child.pid}: {_one_line(exc)}")
                child.wait()
                return 127
            except BaseException:
                close_gate()
                shut()
                raise
            close_gate()
            said = b""
            if not stopped_before_go:
                try:
                    said = os.read(report_read, 1)
                except BaseException:
                    shut()
                    raise
            if stopped_before_go or said == b"n":
                shut()
                child.wait()
                if pending:
                    log(f"not starting {argv[0]}: got signal {pending[0]}")
                    return 128 + pending[0]
                if not stopped_before_go:
                    log(f"not starting {argv[0]}: {step} {child.pid}")
                    return 127
                if cancelled.is_set() or last is None:
                    log(f"not starting {argv[0]}: the job was cancelled")
                    return 128 + signal.SIGTERM
                log(f"not starting {argv[0]}: the run was stopped")
                return last
            if steer is not None:
                pending.clear()
            if said != b"s":
                shut()
            launched = said != b"x"
        else:
            launched = True
            anchored = False
        if launched:
            for signum in spawning:
                settle(signum, caught_alive(signum))
        if launched and execed is not None:
            execed()
        if launched and not at_gate and feed is not None:
            assert child.stdin is not None
            writer = threading.Thread(
                target=_feed_stdin, args=(feed, child.stdin, log), name="orch-input", daemon=True,
            )
            writer.start()
        for signum in pending:  # arrived while the command was being spawned
            if child.poll() is None:
                child.send_signal(signum)
        tree = tree_of(scope)
        exited = _Exit(child, status)
        try:
            code, stopped_by_steer = _wait(
                child, budget, argv[0], log, tree, cancelled, exited, steer,
            )
            waited = True
            (sent if exited.forwarded else late).extend(asked)
        finally:
            tree.end(log)
            child.wait()
        by_steer = launched and stopped_by_steer and not sent
        own = (
            steer is not None and launched and not stopped()
            and (by_steer or (code >= 0 and not exited.forwarded))
        )
        if not launched:
            return 127
        return code if code >= 0 else 128 - code

    def reap() -> None:
        nonlocal child, keeper, reader, writer, at_gate
        shut()
        if keeper is not None:
            keeper.kill()
            keeper.wait()
            keeper = None
        if reader is not None:
            reader.join(OUTPUT_GRACE_SECONDS)
            reader = None
        if writer is not None:
            writer.join(OUTPUT_GRACE_SECONDS)
            writer = None
        elif feed is not None and child is not None and child.stdin is not None:
            child.stdin.close()
        child = None
        at_gate = False

    def steered(argv: Sequence[str]) -> int:
        kept = 128 + signal.SIGTERM

        def kept_code(code: int) -> int:
            nonlocal kept
            if by_steer:
                return kept
            if own:
                kept = code
            return code

        def paused() -> tuple[list[str] | None, int]:
            assert steer is not None
            next_idle = time.monotonic() + steer.poll_seconds
            while True:
                if cancelled.is_set():
                    log("not starting: the job was cancelled")
                    return None, 128 + signal.SIGTERM
                if late:
                    log(f"not starting: got signal {late[0]}")
                    return None, 128 + late[0]
                if ended.is_set():
                    log("not starting: the run was stopped")
                    return None, kept
                if budget is not None and budget.remaining() <= 0:
                    _expire(budget, log, "stopping while paused")
                    return None, 128 + signal.SIGTERM
                now = time.monotonic()
                if now < next_idle:
                    ended.wait(min(next_idle - now, BUDGET_PAUSE_POLL_SECONDS))
                    continue
                decision = steer.idle()
                next_idle = time.monotonic() + steer.poll_seconds
                if decision == "paused":
                    continue
                if decision == "cancel":
                    cancelled.set()
                    log("job cancelled while paused")
                    return None, 128 + signal.SIGTERM
                if _is_argv(decision):
                    return list(decision), kept
                raise TypeError(f"steer.idle returned {decision!r}, not an argv, 'paused' or 'cancel'")

        code = kept_code(launch(argv))
        while own:
            reap()
            if stopped():
                break
            assert steer is not None
            decision = steer.after(not by_steer)
            if decision == "end":
                break
            if decision == "paused":
                next_argv, code = paused()
                if next_argv is None:
                    break
                decision = next_argv
            elif not _is_argv(decision):
                raise TypeError(f"steer.after returned {decision!r}, not an argv, 'paused' or 'end'")
            if late:
                log(f"not starting {decision[0]}: got signal {late[0]}")
                code = 128 + late[0]
                break
            if stopped():
                break
            code = kept_code(launch(list(decision), kept))
        return _past_budget(code, budget)

    heartbeat.start()
    prepared = False
    wakeup: int | None = None
    try:
        if steer is not None:
            order = _DeliveryOrder()
            wakeup = signal.set_wakeup_fd(order.mine.fileno())
            if signal.getsignal(signal.SIGCHLD) is not signal.SIG_IGN:
                previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, _ignore)
        for signum in (*FORWARDED_SIGNALS, signal.SIGINT):
            if signal.getsignal(signum) is not signal.SIG_IGN:
                previous[signum] = signal.signal(signum, on_signal)
        if setup is not None:
            workdir = setup()
            if workdir is not None:
                cwd = workdir
        prepared = True
        if pending:
            log(f"not starting {argv[0]}: got signal {pending[0]}")
            code = 128 + pending[0]
        elif cancelled.is_set():
            log(f"not starting {argv[0]}: the job was cancelled")
            code = 128 + signal.SIGTERM
        else:
            reaper = _subreaper(True)
            code = steered(argv)
    finally:
        shut()
        if keeper is not None:
            keeper.kill()
            keeper.wait()
        if reaper is not None:
            _subreaper(reaper)
        if reader is not None:
            reader.join(OUTPUT_GRACE_SECONDS)
        if writer is not None:
            writer.join(OUTPUT_GRACE_SECONDS)
        elif feed is not None and child is not None and child.stdin is not None:
            child.stdin.close()
        try:
            if (finish := getattr(steer, "finish", None)) is not None:
                finish()
        finally:
            heartbeat.stop()
            for signum, handler in previous.items():
                signal.signal(signum, handler)  # type: ignore[arg-type]
            if wakeup is not None:
                signal.set_wakeup_fd(wakeup)
            if order is not None:
                order.close()
            if prepared and teardown is not None:
                teardown()
    if steer is not None and cancelled.is_set():
        return 128 + signal.SIGTERM
    return code


def _feed_stdin(feed: Callable[[IO[bytes]], None], stdin: IO[bytes], log: Log) -> None:
    try:
        with stdin:
            feed(stdin)
    except BrokenPipeError:
        pass
    except Exception as exc:
        log(f"feeding stdin failed: {_one_line(exc)}")


def _cap_cpus(pid: int, tag: str, cap: int, log: Log) -> None:
    try:
        window = cpu_window(os.sched_getaffinity(pid), cap, tag)
        if window is None:
            return
        os.sched_setaffinity(pid, window)
    except AttributeError:
        why = "no affinity API"
    except OSError as exc:
        why = _one_line(exc)
    else:
        log(f"cpu cap: worker pid {pid} on CPUs {sorted(window)}")
        return
    log(f"cpu cap: affinity path skipped ({why}); env cap ORCH_CPU_CAP={cap} still applies")


def _session_keeper(env: Mapping[str, str]) -> subprocess.Popen[bytes] | None:
    """Returns once the keeper has printed its pid, so it already ignores the
    TERM a stop sends the run once the command starts (#827 f-6)."""
    if not sys.platform.startswith("linux") or os.getsid(0) != os.getpid():
        return None
    keeper = subprocess.Popen(
        ["sh", "-c", KEEPER, "orch-keeper"], env={**env, "PATH": os.environ.get("PATH", os.defpath)},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    assert keeper.stdout is not None
    with keeper.stdout:
        ready = keeper.stdout.readline().strip() == str(keeper.pid).encode()
    if not ready:
        keeper.kill()
        keeper.wait()
        raise OSError(f"the keeper exited {keeper.returncode} before it ignored TERM")
    return keeper


def _subreaper(on: bool) -> bool | None:
    """Make this process a child subreaper (or not); its earlier setting, None where it cannot."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError):
        return None
    was = ctypes.c_int(0)
    if prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(was), 0, 0, 0) != 0:
        return None
    if prctl(PR_SET_CHILD_SUBREAPER, int(on), 0, 0, 0) != 0:
        return None
    return bool(was.value)


def _await_gate(
    child: subprocess.Popen[bytes],
    report: int,
    budget: Budget | None,
    pending: list[int],
    cancelled: threading.Event,
    stopped: Callable[[], bool],
) -> bool | str:
    """Whether the gate will exec the anchor once it says "g" or "a", else why it
    never ran: systemd-run can exit long after spawn without exec'ing the gate
    (#1140 r1 f-1)."""
    while not pending and not cancelled.is_set():
        left = None if budget is None else budget.remaining()
        if stopped():
            return "the run was stopped"
        if left == 0:
            assert budget is not None
            budget.expired = True
            budget.signum = signal.SIGKILL
            return f"the gate did not start within the {budget.describe()}"
        if _readable(report, 0.1 if left is None else min(0.1, left)):
            said = os.read(report, 1)
            if said in (b"g", b"a"):
                return said == b"a"
            return f"the gate never started: its launcher exited {child.wait()}"
    if pending:
        return f"got signal {pending[0]}"
    return "the job was cancelled"


def _past_budget(code: int, budget: Budget | None) -> int:
    """#199 r1: a run stopped past its budget fails, whatever status its command gave."""
    if budget is None or not budget.expired or code != 0:
        return code
    return 128 + (budget.signum or signal.SIGTERM)


def _wait(
    child: subprocess.Popen[bytes],
    budget: Budget | None,
    name: str,
    log: Log,
    tree: Tree,
    cancelled: threading.Event,
    exited: _Exit,
    steer: Steer | None,
) -> tuple[int, bool]:
    reason: Literal["cancel", "budget", "steer"]
    next_track = 0.0
    next_tick = time.monotonic() + steer.poll_seconds if steer is not None else math.inf
    while True:
        now = time.monotonic()
        if now >= next_track:
            tree.track_if_listable()
            now = time.monotonic()
            next_track = now + TRACK_SECONDS
        timeout = 0.0 if cancelled.is_set() else min(max(0.0, next_track - now), 0.2)
        if budget is not None:
            timeout = min(timeout, budget.remaining())
        timeout = min(timeout, max(0.0, next_tick - now))
        code = exited.wait(timeout)
        if code is not None:
            return code, False
        if cancelled.is_set():
            reason = "cancel"
            break
        if budget is not None and budget.remaining() <= 0:
            code = exited.wait(0)
            if code is not None:
                return code, False
            reason = "budget"
            break
        if steer is not None and time.monotonic() >= next_tick:
            decision = steer.tick()
            next_tick = time.monotonic() + steer.poll_seconds
            if decision == "cancel":
                cancelled.set()
            elif decision == "stop":
                code = exited.wait(0)
                if code is not None:
                    return code, True
                reason = "steer"
                break
            elif decision != "keep":
                raise TypeError(
                    f"steer.tick returned {decision!r}, not 'keep', 'stop' or 'cancel'"
                )
    if reason == "budget":
        assert budget is not None
        budget.expired = True
        log(f"{name} ran past its {budget.describe()}; stopping pid {child.pid} (SIGTERM)")
        budget.signum = signal.SIGTERM
        grace_seconds = budget.grace
    else:
        why = "job cancelled; stopping" if reason == "cancel" else "steer: stopping"
        log(f"{why} {name} (pid {child.pid}) (SIGTERM)")
        grace_seconds = budget.grace if budget is not None else KILL_GRACE_SECONDS
    tree.track_if_listable()
    child.send_signal(signal.SIGTERM)
    grace = time.monotonic() + grace_seconds
    while True:
        tree.track_if_listable()
        code = exited.wait(max(0.0, min(0.2, grace - time.monotonic())))
        if code is not None:
            return code, reason == "steer"
        if time.monotonic() >= grace:
            break
    log(f"{name} (pid {child.pid}) ignored SIGTERM for {grace_seconds:g}s; killing it (SIGKILL)")
    if reason == "budget":
        assert budget is not None
        budget.signum = signal.SIGKILL
    tree.track_if_listable()
    if exited.status is None:
        child.kill()
        return child.wait(), reason == "steer"
    tree.end(log)
    return -signal.SIGKILL, reason == "steer"


def _readable(fd: int, timeout: float) -> bool:
    """select() refuses a descriptor past FD_SETSIZE (1024); poll() takes any."""
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return bool(poller.poll(math.ceil(timeout * 1000)))


def _ignore(_signum: int, _frame: FrameType | None) -> None:
    pass


class _DeliveryOrder:
    """#3428: Python runs a signal's handler late; its wakeup byte is written at delivery."""

    def __init__(self) -> None:
        linux = sys.platform.startswith("linux")
        self.folder = None if linux else tempfile.mkdtemp(prefix="orch-run-", dir="/tmp")
        token = secrets.token_hex(8)
        self.seen: list[tuple[object, int]] = []
        self.inbox = self._bound(f"\0orch-run-{token}-inbox" if linux else "inbox")
        self.mine = self._bound(f"\0orch-run-{token}-run" if linux else "run")
        self.anchor = self._bound(f"\0orch-run-{token}-anchor" if linux else "anchor")
        for sock in (self.mine, self.anchor):
            sock.connect(self.inbox.getsockname())

    def _bound(self, name: str) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(name if self.folder is None else os.path.join(self.folder, name))
        sock.setblocking(False)
        return sock

    def _drain(self) -> None:
        while True:
            try:
                data, sender = self.inbox.recvfrom(64)
            except BlockingIOError:
                return
            self.seen.extend((sender, signum) for signum in data)

    def forget(self) -> None:
        self._drain()
        self.seen.clear()

    def drop_exits_before_go(self) -> None:
        self._drain()
        self.seen = [event for event in self.seen if event[1] != signal.SIGCHLD]

    def pop_caught_before_exit(self, signum: int, anchored: bool) -> bool:
        self._drain()
        me = self.mine.getsockname()
        exits = (self.anchor if anchored else self.mine).getsockname(), signal.SIGCHLD
        catches = [i for i, event in enumerate(self.seen) if event == (me, signum)]
        exited = exits in self.seen[:catches[0] if catches else len(self.seen)]
        self.seen = [event for event in self.seen if event != (me, signum)]
        return not exited

    def close(self) -> None:
        for sock in (self.inbox, self.mine, self.anchor):
            sock.close()
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)


class _Exit:
    def __init__(self, child: subprocess.Popen[bytes], status: int | None):
        self.child = child
        self.status = status
        self.said = b""
        self.forwarded = False

    def wait(self, timeout: float) -> int | None:
        if self.status is None:
            try:
                return self.child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return None
        if not _readable(self.status, timeout):
            return None
        chunk = os.read(self.status, 64)
        if not chunk:
            return self.child.wait()
        self.said += chunk
        line, newline, _ = self.said.partition(b"\n")
        if not newline:
            return None
        self.forwarded = b"f" in line
        return int(line.replace(b"f", b""))


class Control:
    """How `follow`'s body learns it must stop: a signal, or the job ended elsewhere."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.signum: int | None = None
        self.reason = ""

    def stop(self, signum: int, reason: str) -> None:
        if self.signum is None:
            self.signum, self.reason = signum, reason
        self._event.set()

    def wait(self, seconds: float) -> None:
        """Sleep up to seconds; return at once when asked to stop."""
        self._event.wait(seconds)


def follow(
    body: Callable[[Control], int],
    *,
    beat: Beat,
    interval: float,
    log: Log,
    setup: Callable[[], object] | None = None,
    teardown: Callable[[], None] | None = None,
    budget: Budget | None = None,
) -> int:
    """Beat once, then run body (a remote run's follower) under a heartbeat (#128).

    There is no local child here: the harness runs detached on its device.
    The heartbeat beats the local database on its own thread whatever the
    link does. SIGTERM, SIGHUP and SIGINT, and the heartbeat stopping on a
    QueueError (the job was finished, failed or timed out), set the body's
    Control, which stops the remote worker. A signal during setup means the
    body never runs (exit 128 + the signal). `teardown` runs after the
    heartbeat stops, whenever setup succeeded. A `budget` that runs out
    while the body runs stops the Control the same way (SIGTERM), with
    budget.expired set; the worker's death is confirmed on the device by
    lib/placed_run.py before its slot is freed or its job retried (#199).
    """
    beat()
    control = Control()
    heartbeat = Heartbeat(
        beat, interval, log, on_end=lambda: control.stop(signal.SIGTERM, "the job ended")
    )
    previous: dict[int, object] = {}
    watch: _BudgetWatch | None = None

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        control.stop(signum, f"got signal {signum}")

    heartbeat.start()
    prepared = False
    try:
        for signum in (*FORWARDED_SIGNALS, signal.SIGINT):
            if signal.getsignal(signum) is not signal.SIG_IGN:
                previous[signum] = signal.signal(signum, on_signal)
        if setup is not None:
            setup()
        prepared = True
        if control.signum is not None:
            log(f"not starting: {control.reason}")
            return 128 + control.signum
        if budget is not None:
            watch = _BudgetWatch(budget, control, log)
            watch.start()
        code = body(control)
        if watch is not None:
            assert budget is not None
            ended_past_budget = budget.remaining() <= 0
            watch.cancel()
            watch.join()
            if ended_past_budget and control.signum is None:
                _expire(budget, log, "its device stopped its remote worker")
        return _past_budget(code, budget)
    finally:
        if watch is not None:
            watch.cancel()
            watch.join()
        heartbeat.stop()
        for signum, handler in previous.items():
            signal.signal(signum, handler)  # type: ignore[arg-type]
        if prepared and teardown is not None:
            teardown()


class _BudgetWatch:
    def __init__(self, budget: Budget, control: Control, log: Log) -> None:
        self._budget, self._control, self._log = budget, control, log
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="orch-budget", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._done.set()

    def join(self) -> None:
        self._thread.join()

    def _watch(self) -> None:
        budget = self._budget
        while not self._done.is_set() and self._control.signum is None:
            left = budget.remaining()
            if left <= 0:
                if not self._done.is_set():
                    _out_of_budget(budget, self._control, self._log)
                return
            deadline_moves = budget.paused
            self._done.wait(max(left, BUDGET_PAUSE_POLL_SECONDS) if deadline_moves else left)


def _out_of_budget(budget: Budget, control: Control, log: Log) -> None:
    if control.signum is not None:
        return  # already stopping for another reason
    _expire(budget, log, "stopping its remote worker")
    control.stop(signal.SIGTERM, f"past its {budget.describe()}")


def _expire(budget: Budget, log: Log, then: str) -> None:
    budget.expired = True
    budget.signum = signal.SIGTERM
    log(f"the run passed its {budget.describe()}; {then}")

