from __future__ import annotations

import argparse
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import BinaryIO, Literal, TextIO

from lib.harnesses import claude_steer, codex_steer
from lib.harnesses.resume_steer import (
    Ack,
    Action,
    Cancel,
    ChildExited,
    PauseBudget,
    Record,
    ResumeBudget,
    SetPaused,
    State,
    Steer,
    resume_command,
)
from lib.job_state import KILL_GRACE_SECONDS
from lib.steer_control import JOB_ID_PATTERN, SPOOL_ENV, SteerError, SteerRequest, spool_dir
from lib.steer_loop import SteerLoop
from lib.telemetry import STEER_EVENT, harness_session_id

POLL_SECONDS = 0.5
REAP_SECONDS = 0.05
OUTPUT_GRACE_SECONDS = 5.0
STOP_GRACE_SECONDS = 5.0
OUTPUT_BACKLOG_BYTES = 1 << 20
STOPPED_EXIT = 143
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGHUP)

_FIELDS = ("request_id", "op", "actor", "status", "detail", "text", "pinned_to_pr", "budget", "paused")


def transition_line(state: State, event: Steer | ChildExited, actions: tuple[Action, ...]) -> bytes:
    return _steer_line(state.phase.value, actions)


def _steer_line(phase: str | None, actions: Sequence[Action]) -> bytes:
    line = {"type": STEER_EVENT, "phase": phase, **dict.fromkeys(_FIELDS), "cancel": False}
    for action in actions:
        match action:
            case Ack(request_id, status, detail):
                line |= {"request_id": request_id, "status": status, "detail": detail}
            case Record(actor, op, text, _, pinned):
                line |= {"op": op, "actor": actor, "text": text, "pinned_to_pr": pinned}
            case PauseBudget():
                line["budget"] = "pause"
            case ResumeBudget():
                line["budget"] = "resume"
            case SetPaused(paused):
                line["paused"] = paused
            case Cancel():
                line["cancel"] = True
    return (json.dumps(line, separators=(",", ":")) + "\n").encode()


class _Session:
    harness_session_id: str | None = None

    def record_steer(self, actor: str, op: str, text: str | None, status: str, pinned_to_pr: bool = False) -> None:
        pass

    def set_paused(self, paused: bool) -> None:
        pass


class _NullBudget:
    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass


def _silence(stream: TextIO) -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, stream.fileno())
    os.close(devnull)


class _Output:
    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._ready = threading.Condition()
        self._chunks: deque[tuple[bytes, bool]] = deque()
        self._backlog = 0
        self._open = False
        self._wrote_at = time.monotonic()
        self.error: OSError | None = None
        self.lost = False
        threading.Thread(target=self._write_all, daemon=True).start()

    def child(self, copier: _Copier | _CodexBridge, chunk: bytes) -> None:
        with self._ready:
            self._ready.wait_for(lambda: copier.released or self._backlog < OUTPUT_BACKLOG_BYTES)
            if not copier.abandoned:
                self._push(chunk, True)
                self._open = not chunk.endswith(b"\n")

    def steer(self, line: bytes) -> None:
        with self._ready:
            self._push(b"\n" + line if self._open else line, False)
            self._open = False

    def release(self, copier: _Copier | _CodexBridge, *, abandon: bool = False) -> None:
        with self._ready:
            copier.released = True
            copier.abandoned = abandon
            self._ready.notify_all()

    def flush(self, idle: float | None) -> None:
        started = time.monotonic()
        with self._ready:
            while self._backlog:
                left = None if idle is None else max(started, self._wrote_at) + idle - time.monotonic()
                if left is not None and left <= 0:
                    return
                self._ready.wait(left)

    def _push(self, data: bytes, from_child: bool) -> None:
        if self.error is not None:
            self.lost = self.lost or from_child
            return
        self._chunks.append((data, from_child))
        self._backlog += len(data)
        self._ready.notify_all()

    def _write_all(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._chunks)
                data, from_child = self._chunks[0]
            try:
                view = memoryview(data)
                while view:
                    select.select([], [self._fd], [])
                    view = view[os.write(self._fd, view[: select.PIPE_BUF]) :]
                    self._wrote_at = time.monotonic()
            except OSError as error:
                with self._ready:
                    self.error = error
                    self.lost = self.lost or any(child for _, child in self._chunks)
                    self._chunks.clear()
                    self._backlog = 0
                    self._ready.notify_all()
                return
            with self._ready:
                self._chunks.popleft()
                self._backlog -= len(data)
                self._ready.notify_all()


def _log(message: str) -> None:
    try:
        print(f"steer-run: {message}", file=sys.stderr, flush=True)
    except OSError:
        _silence(sys.stderr)


def _session_id(harness: str, line: bytes) -> str | None:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return harness_session_id(harness, event) if isinstance(event, dict) else None


class _Copier(threading.Thread):
    def __init__(
        self,
        pipe: BinaryIO,
        out: _Output,
        session: _Session,
        harness: str,
        read: Callable[[BinaryIO], None] | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self._pipe = pipe
        self._out = out
        self._session = session
        self._harness = harness
        self._read = read or self.copy
        self.released = False
        self.abandoned = False
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self._read(self._pipe)
        except Exception as error:
            self.error = error

    def copy(self, pipe: BinaryIO) -> None:
        while chunk := pipe.readline():
            self._out.child(self, chunk)
            if self._session.harness_session_id is None:
                self._session.harness_session_id = _session_id(self._harness, chunk)


class _Signals:
    def __init__(self) -> None:
        self.received: int | None = None
        self._previous: dict[int, Callable[[int, FrameType | None], object] | int | None] = {}

    def _handle(self, signum: int, _frame: object) -> None:
        if self.received is None:
            self.received = signum

    def __enter__(self) -> _Signals:
        if threading.current_thread() is threading.main_thread():
            for signum in FORWARDED_SIGNALS:
                self._previous[signum] = signal.signal(signum, self._handle)
        return self

    def __exit__(self, *_exc: object) -> None:
        for signum, handler in self._previous.items():
            if handler is not None:
                signal.signal(signum, handler)


def _signal_group(child: subprocess.Popen[bytes], signum: int) -> bool:
    child.poll()
    try:
        os.killpg(child.pid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _end_group(child: subprocess.Popen[bytes], first: int = signal.SIGTERM) -> None:
    for signum, grace in ((first, KILL_GRACE_SECONDS), (signal.SIGKILL, float("inf"))):
        deadline = time.monotonic() + grace
        if not _signal_group(child, signum):
            break
        while _signal_group(child, 0) and time.monotonic() < deadline:
            time.sleep(REAP_SECONDS)
    child.wait()


def _supervise(
    child: subprocess.Popen[bytes], copier: _Copier, out: _Output, loop: SteerLoop, signals: _Signals
) -> Literal["exited", "stop", "cancel", "broken", "signal"]:
    verdict: Literal["exited", "stop", "cancel", "broken", "signal", "keep"] = "keep"
    while verdict == "keep":
        if signals.received is not None:
            return "signal"
        try:
            child.wait(POLL_SECONDS)
            verdict = "exited"
        except subprocess.TimeoutExpired:
            if signals.received is not None:
                return "signal"
            verdict = loop.tick()
            if verdict == "keep" and (copier.error is not None or out.lost):
                verdict = "broken"
    return verdict


class _ClaudeBridge(_Session):
    def __init__(self) -> None:
        self.actions: list[Action] = []
        self.copier: _Copier | None = None

    def pause(self) -> None:
        self.actions.append(PauseBudget())

    def resume(self) -> None:
        self.actions.append(ResumeBudget())

    def set_paused(self, paused: bool) -> None:
        self.actions.append(SetPaused(paused))

    def consume(self, stream: BinaryIO) -> None:
        assert self.copier is not None
        self.copier.copy(stream)


@dataclass(kw_only=True)
class _RemoteClaudeSteer(claude_steer.ClaudeSteer):
    out: _Output
    bridge: _ClaudeBridge
    stopped: bool = field(default=False, init=False)

    def _run(self, request: SteerRequest) -> claude_steer.Outcome:
        self.bridge.actions.clear()
        status, detail = super()._run(request)
        record = Record(request.actor, request.op, request.text, status, request.pin_to_pr)
        self.out.steer(_steer_line(None, (*self.bridge.actions, Ack(request.id, status, detail), record)))
        self.stopped = self.stopped or (request.op == "stop" and status == "applied")
        return status, detail

    def reject_queued(self) -> None:
        self.ledger.close()
        self._drain()


def _run_claude(spool: Path, job_id: str, argv: Sequence[str], out: _Output, signals: _Signals) -> int:
    bridge = _ClaudeBridge()
    steer = _RemoteClaudeSteer(
        brief=lambda: sys.stdin.buffer.read().decode("utf-8", errors="replace"),
        spool=spool,
        job_id=job_id,
        record_steer=bridge.record_steer,
        log=_log,
        budget=bridge,
        session=bridge,
        out=out,
        bridge=bridge,
    )
    launch = claude_steer.steer_argv(argv)
    if signals.received is not None:
        steer.reject_queued()
        out.flush(OUTPUT_GRACE_SECONDS)
        return 128 + signals.received
    try:
        child = subprocess.Popen(launch, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    except OSError as error:
        _log(f"cannot start {launch[0]}: {error}")
        steer.reject_queued()
        out.flush(OUTPUT_GRACE_SECONDS)
        return 127
    assert child.stdin is not None and child.stdout is not None
    copier = bridge.copier = _Copier(child.stdout, out, bridge, claude_steer.DRIVER.name, read=steer.consume)
    feeder = threading.Thread(target=steer.feed, args=(child.stdin,), daemon=True)
    copier.start()
    feeder.start()
    while signals.received is None and copier.error is None and not out.lost and not steer.stopped:
        try:
            child.wait(POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            pass
    steer.ledger.close()
    steer.ledger.interrupt_acked.set()
    out.release(copier)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while steer.stopped and signals.received is None and child.poll() is None and time.monotonic() < deadline:
        time.sleep(REAP_SECONDS)
    _end_group(child, signals.received or signal.SIGTERM)
    steer._close(wait=False)
    copier.join(OUTPUT_GRACE_SECONDS)
    if copier.is_alive():
        out.release(copier, abandon=True)
        _log(f"{launch[0]} output is still open after its process group ended")
    else:
        child.stdout.close()
    feeder.join(steer.ack_retry_seconds + POLL_SECONDS)
    if not feeder.is_alive():
        steer.reject_queued()
    if signals.received is not None:
        out.flush(OUTPUT_GRACE_SECONDS)
        return 128 + signals.received
    if steer.stopped:
        out.flush(OUTPUT_GRACE_SECONDS)
        return STOPPED_EXIT
    out.flush(None)
    if copier.error is not None or out.lost:
        _log(f"copying {launch[0]} output failed: {copier.error or out.error}")
        return 1
    return 128 - child.returncode if child.returncode < 0 else child.returncode


class _CodexBridge(_Session, _NullBudget):
    def __init__(self, out: _Output) -> None:
        self._out = out
        self.released = False
        self.abandoned = False
        self.error: Exception | None = None

    def consume(self, stream: BinaryIO) -> None:
        try:
            while chunk := stream.readline():
                self._out.child(self, chunk)
        except Exception as error:
            self.error = error


class _RemoteCodexSteer(codex_steer.CodexSteer):
    def __init__(
        self,
        launch: codex_steer.AppServerLaunch,
        brief: str,
        bridge: _CodexBridge,
        out: _Output,
        *,
        spool: Path,
        job_id: str,
    ) -> None:
        super().__init__(
            launch,
            brief,
            bridge,
            budget=bridge,
            spool=spool,
            job_id=job_id,
            log=_log,
            poll_seconds=POLL_SECONDS,
        )
        self.bridge = bridge
        self.out = out
        self.stopped = False
        self.closing = False

    def _on_stdout_eof(self) -> None:
        self.out.release(self.bridge)

    def _hold(self, paused: bool) -> None:
        if self.paused != paused:
            super()._hold(paused)
            action = PauseBudget() if paused else ResumeBudget()
            self.out.steer(_steer_line(None, (action, SetPaused(paused))))

    def _finish(self, request: SteerRequest, status: str, detail: str = "") -> None:
        record = Record(request.actor, request.op, request.text, status, request.pin_to_pr)
        self.out.steer(_steer_line(None, (Ack(request.id, status, detail), record)))
        super()._finish(request, status, detail)
        if request.op == "stop" and status == "applied":
            self.stopped = True
            self.out.release(self.bridge)

    def _act(self, request: SteerRequest, paused: bool | None = None) -> None:
        if self.closing:
            self._finish(request, *codex_steer.SESSION_ENDED)
        else:
            super()._act(request, paused)

    def reject_queued(self) -> None:
        self.closing = True
        self._drain()


def _read_brief(stream: BinaryIO, signals: _Signals) -> str:
    """Read stream to EOF, or until a signal arrives (PEP 475 would retry a bare read across it)."""
    fd = stream.fileno()
    chunks = []
    while signals.received is None:
        if select.select([fd], [], [], POLL_SECONDS)[0]:
            if not (chunk := os.read(fd, 65536)):
                break
            chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _run_codex(
    spool: Path,
    job_id: str,
    plan: codex_steer.AppServerLaunch,
    out: _Output,
    signals: _Signals,
) -> int:
    bridge = _CodexBridge(out)
    brief = "" if plan.prompt is not None else _read_brief(sys.stdin.buffer, signals)
    steer = _RemoteCodexSteer(plan, brief, bridge, out, spool=spool, job_id=job_id)
    if signals.received is not None:
        steer.reject_queued()
        out.flush(OUTPUT_GRACE_SECONDS)
        return 128 + signals.received
    try:
        child = subprocess.Popen(plan.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    except OSError as error:
        _log(f"cannot start {plan.argv[0]}: {error}")
        steer.reject_queued()
        out.flush(OUTPUT_GRACE_SECONDS)
        return 127
    assert child.stdin is not None and child.stdout is not None
    driver = threading.Thread(target=steer.run, args=(child.stdin, child.stdout), daemon=True)
    driver.start()
    while signals.received is None and bridge.error is None and not out.lost and not steer.stopped:
        try:
            child.wait(POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            pass
    steer.closing = True
    out.release(bridge)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while steer.stopped and signals.received is None and child.poll() is None and time.monotonic() < deadline:
        time.sleep(REAP_SECONDS)
    _end_group(child, signals.received or signal.SIGTERM)
    driver.join(OUTPUT_GRACE_SECONDS)
    if driver.is_alive():
        out.release(bridge, abandon=True)
        _log(f"{plan.argv[0]} output is still open after its process group ended")
    else:
        child.stdout.close()
        steer.reject_queued()
    if signals.received is not None:
        out.flush(OUTPUT_GRACE_SECONDS)
        return 128 + signals.received
    if steer.stopped:
        out.flush(OUTPUT_GRACE_SECONDS)
        return STOPPED_EXIT
    out.flush(None)
    if bridge.error is not None or out.lost:
        _log(f"copying {plan.argv[0]} output failed: {bridge.error or out.error}")
        return 1
    code = 128 - child.returncode if child.returncode < 0 else child.returncode
    if code == 0 and steer.failure is not None:
        _log(f"codex app-server exited 0 but the job failed: {steer.failure}")
        return 1
    return code


def run(spool: Path, job_id: str, harness: str, argv: Sequence[str]) -> int:
    try:
        spool.mkdir(mode=0o700, parents=True, exist_ok=True)
        spool_dir({SPOOL_ENV: str(spool.absolute())})
    except (SteerError, OSError) as error:
        _log(f"steer spool {spool}: {error}")
        return 2
    with _Signals() as signals:
        out = _Output(sys.stdout.fileno())
        if harness == claude_steer.DRIVER.name:
            return _run_claude(spool, job_id, argv, out, signals)
        if harness == codex_steer.DRIVER.name:
            plan = codex_steer.launch(argv, Path.cwd())
            if isinstance(plan, codex_steer.AppServerLaunch):
                return _run_codex(spool, job_id, plan, out, signals)
            _log(str(plan))
        session = _Session()
        loop = SteerLoop(
            spool,
            job_id,
            resume_command(harness, argv),
            session,
            _NullBudget(),
            _log,
            on_step=lambda *transition: out.steer(transition_line(*transition)),
        )
        stdin = None
        status = 0
        stopped = False
        copy_error: Exception | None = None
        launch: tuple[str, ...] | Literal["paused", "end", "cancel"] = tuple(argv)
        while True:
            while launch == "paused" and signals.received is None:
                time.sleep(POLL_SECONDS)
                if signals.received is not None:
                    break
                launch = loop.idle()
            if signals.received is not None:
                loop.finish()
                out.flush(OUTPUT_GRACE_SECONDS)
                return 128 + signals.received
            if launch == "cancel" or (launch == "end" and stopped):
                out.flush(OUTPUT_GRACE_SECONDS)
                return STOPPED_EXIT
            if launch == "end":
                out.flush(None)
                if copy_error is not None or out.lost:
                    _log(f"copying {argv[0]} output failed: {copy_error or out.error}")
                    return 1
                return status
            try:
                child = subprocess.Popen(launch, stdin=stdin, stdout=subprocess.PIPE, start_new_session=True)
            except OSError as error:
                _log(f"cannot start {launch[0]}: {error}")
                status = 127
                launch = loop.after(True)
                continue
            stdin = subprocess.DEVNULL
            assert child.stdout is not None
            copier = _Copier(child.stdout, out, session, harness)
            copier.start()
            verdict = _supervise(child, copier, out, loop, signals)
            stopped = stopped or verdict == "cancel"
            out.release(copier)
            first = signals.received if verdict == "signal" else signal.SIGTERM
            assert first is not None
            _end_group(child, first)
            copier.join(OUTPUT_GRACE_SECONDS)
            if copier.is_alive():
                out.release(copier, abandon=True)
                _log(f"{launch[0]} output is still open after its process group ended")
            else:
                child.stdout.close()
            copy_error = copier.error or copy_error
            if verdict == "broken":
                _log(f"copying {launch[0]} output failed: {copier.error or out.error}")
                loop.finish()
                return 1
            if verdict == "signal":
                continue
            status = 128 - child.returncode if child.returncode < 0 else child.returncode
            launch = loop.after(verdict == "exited")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="orch steer-run", usage="orch steer-run --spool DIR --job-id ID --harness H -- ARGV..."
    )
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--harness", required=True)
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1 :]
    if not command:
        parser.error("a command is required after --")
    if not JOB_ID_PATTERN.fullmatch(args.job_id):
        parser.error(f"invalid job id: {args.job_id!r}")
    return run(args.spool, args.job_id, args.harness, command)
