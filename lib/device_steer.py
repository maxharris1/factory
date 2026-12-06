from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Literal, TextIO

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
from lib.steer_control import JOB_ID_PATTERN, SPOOL_ENV, SteerError, spool_dir
from lib.steer_loop import SteerLoop
from lib.telemetry import STEER_EVENT, harness_session_id

POLL_SECONDS = 0.5
REAP_SECONDS = 0.05
OUTPUT_GRACE_SECONDS = 5.0
STOPPED_EXIT = 143

_FIELDS = ("request_id", "op", "actor", "status", "detail", "text", "budget", "paused")


def transition_line(state: State, event: Steer | ChildExited, actions: tuple[Action, ...]) -> bytes:
    line = {"type": STEER_EVENT, "phase": state.phase.value, **dict.fromkeys(_FIELDS), "cancel": False}
    for action in actions:
        match action:
            case Ack(request_id, status, detail):
                line |= {"request_id": request_id, "status": status, "detail": detail}
            case Record(actor, op, text):
                line |= {"op": op, "actor": actor, "text": text}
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


def _silence(stream: BinaryIO | TextIO) -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, stream.fileno())
    os.close(devnull)


class _Output:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._open = False
        self._dropping_child = False
        self.error: OSError | None = None

    def child(self, chunk: bytes) -> None:
        with self._lock:
            if not self._dropping_child:
                self._write(chunk)
                self._open = not chunk.endswith(b"\n")

    def steer(self, line: bytes) -> None:
        with self._lock:
            self._write(b"\n" + line if self._open else line)
            self._open = False

    def drop_child(self) -> None:
        with self._lock:
            self._dropping_child = True

    def _write(self, data: bytes) -> None:
        if self.error is not None:
            return
        try:
            self._stream.write(data)
            self._stream.flush()
        except OSError as error:
            self.error = error
            _silence(self._stream)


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
    def __init__(self, pipe: BinaryIO, out: _Output, session: _Session, harness: str) -> None:
        super().__init__(daemon=True)
        self._pipe = pipe
        self._out = out
        self._session = session
        self._harness = harness
        self._reading_since: float | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            while True:
                self._reading_since = time.monotonic()
                chunk = self._pipe.readline()
                self._reading_since = None
                if not chunk:
                    return
                self._out.child(chunk)
                if self._session.harness_session_id is None:
                    self._session.harness_session_id = _session_id(self._harness, chunk)
        except Exception as error:
            self.error = error

    def drain(self) -> bool:
        started = time.monotonic()
        while self.is_alive():
            self.join(REAP_SECONDS)
            since = self._reading_since
            if since is not None and time.monotonic() - max(since, started) >= OUTPUT_GRACE_SECONDS:
                return False
        return True


def _signal_group(child: subprocess.Popen[bytes], signum: int) -> bool:
    child.poll()
    try:
        os.killpg(child.pid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _end_group(child: subprocess.Popen[bytes]) -> None:
    for signum, grace in ((signal.SIGTERM, KILL_GRACE_SECONDS), (signal.SIGKILL, float("inf"))):
        deadline = time.monotonic() + grace
        if not _signal_group(child, signum):
            break
        while _signal_group(child, 0) and time.monotonic() < deadline:
            time.sleep(REAP_SECONDS)
    child.wait()


def _supervise(
    child: subprocess.Popen[bytes], copier: _Copier, out: _Output, loop: SteerLoop
) -> Literal["exited", "stop", "cancel", "broken"]:
    verdict: Literal["exited", "stop", "cancel", "broken", "keep"] = "keep"
    while verdict == "keep":
        try:
            child.wait(POLL_SECONDS)
            verdict = "exited"
        except subprocess.TimeoutExpired:
            verdict = loop.tick()
            if verdict == "keep" and (copier.error or out.error) is not None:
                verdict = "broken"
    _end_group(child)
    return verdict


def run(spool: Path, job_id: str, harness: str, argv: Sequence[str]) -> int:
    try:
        spool.mkdir(mode=0o700, parents=True, exist_ok=True)
        spool_dir({SPOOL_ENV: str(spool.absolute())})
    except (SteerError, OSError) as error:
        _log(f"steer spool {spool}: {error}")
        return 2
    out = _Output(sys.stdout.buffer)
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
    launch: tuple[str, ...] | Literal["paused", "end", "cancel"] = tuple(argv)
    while True:
        while launch == "paused":
            time.sleep(POLL_SECONDS)
            launch = loop.idle()
        if launch == "cancel":
            return STOPPED_EXIT
        if launch == "end":
            return STOPPED_EXIT if stopped else status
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
        verdict = _supervise(child, copier, out, loop)
        if copier.drain():
            child.stdout.close()
        else:
            out.drop_child()
            _log(f"{launch[0]} output is still open after its process group ended")
        error = copier.error or out.error
        if error is not None and verdict in ("exited", "broken"):
            _log(f"copying {launch[0]} output failed: {error}")
            return 1
        status = 128 - child.returncode if child.returncode < 0 else child.returncode
        stopped = stopped or verdict == "cancel"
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
