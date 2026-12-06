from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Literal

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


class _Output:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._open = False

    def child(self, chunk: bytes) -> None:
        with self._lock:
            self._stream.write(chunk)
            self._stream.flush()
            self._open = not chunk.endswith(b"\n")

    def steer(self, line: bytes) -> None:
        with self._lock:
            self._stream.write(b"\n" + line if self._open else line)
            self._stream.flush()
            self._open = False


def _log(message: str) -> None:
    print(f"steer-run: {message}", file=sys.stderr, flush=True)


def _session_id(harness: str, line: bytes) -> str | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return harness_session_id(harness, event) if isinstance(event, dict) else None


def _copy(pipe: BinaryIO, out: _Output, session: _Session, harness: str) -> None:
    for chunk in iter(pipe.readline, b""):
        out.child(chunk)
        if session.harness_session_id is None:
            session.harness_session_id = _session_id(harness, chunk)


def _terminate(child: subprocess.Popen[bytes]) -> None:
    child.terminate()
    try:
        child.wait(KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def _supervise(child: subprocess.Popen[bytes], loop: SteerLoop) -> Literal["exited", "stop", "cancel"]:
    while True:
        try:
            child.wait(POLL_SECONDS)
            return "exited"
        except subprocess.TimeoutExpired:
            pass
        verdict = loop.tick()
        if verdict != "keep":
            _terminate(child)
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
            child = subprocess.Popen(launch, stdin=stdin, stdout=subprocess.PIPE)
        except OSError as error:
            _log(f"cannot start {launch[0]}: {error}")
            return 127
        stdin = subprocess.DEVNULL
        assert child.stdout is not None
        copier = threading.Thread(target=_copy, args=(child.stdout, out, session, harness), daemon=True)
        copier.start()
        verdict = _supervise(child, loop)
        copier.join()
        child.stdout.close()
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
