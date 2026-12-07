from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from lib.harnesses.resume_steer import (
    STOPPING_DETAIL,
    Ack,
    Action,
    Cancel,
    ChildExited,
    Launch,
    PauseBudget,
    Phase,
    Record,
    ResumeBudget,
    ResumeCommand,
    SetPaused,
    State,
    Steer,
    Terminate,
    Unsupported,
    step,
)
from lib.steer_control import SteerError, ack_request, poll_requests

if TYPE_CHECKING:
    from lib.job_run import Log

POLL_SECONDS = 0.5


class Budget(Protocol):
    def pause(self) -> None: ...

    def resume(self) -> None: ...


class SteerSession(Protocol):
    @property
    def harness_session_id(self) -> str | None: ...

    def record_steer(
        self, actor: str, op: str, text: str | None, status: str, pinned_to_pr: bool = False
    ) -> None: ...

    def set_paused(self, paused: bool) -> None: ...


class SteerLoop:
    def __init__(
        self,
        spool: Path,
        job_id: str,
        resume: ResumeCommand | Unsupported,
        session: SteerSession,
        budget: Budget,
        log: Log,
        *,
        on_step: Callable[[State, Steer | ChildExited, tuple[Action, ...]], None] | None = None,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self.poll_seconds = poll_seconds
        self._spool = spool
        self._job_id = job_id
        self._session = session
        self._budget = budget
        self._state = State(Phase.RUNNING, resume)
        self._kept: tuple[Action, ...] = ()
        self._stepped: set[str] = set()
        self._log = log
        self._unacked: dict[str, Ack] = {}
        self._poll_errors: set[str] = set()
        self._on_step = on_step

    def tick(self) -> Literal["keep", "stop", "cancel"]:
        for actions in self._steps():
            cut = next((i for i, action in enumerate(actions) if isinstance(action, Terminate)), None)
            if cut is not None:
                self._run(actions[:cut])
                self._kept = actions[cut + 1 :]
                return "cancel" if any(isinstance(action, Cancel) for action in self._kept) else "stop"
            self._run(actions)
        return "keep"

    def idle(self) -> tuple[str, ...] | Literal["paused", "cancel"]:
        cancel = False
        for actions in self._steps():
            if (argv := self._run(actions)) is not None:
                return argv
            cancel = cancel or any(isinstance(action, Cancel) for action in actions)
        return "cancel" if cancel else "paused"

    def after(self, by_itself: bool) -> tuple[str, ...] | Literal["paused", "end"]:
        if by_itself:
            actions = self._step(ChildExited())
        else:
            actions, self._kept = self._kept, ()
        if (argv := self._run(actions)) is not None:
            return argv
        if self._state.phase is Phase.PAUSED:
            return "paused"
        for actions in self._steps():
            self._run(actions)
        return "end"

    def finish(self) -> None:
        kept, self._kept = self._kept, ()
        if not any(isinstance(action, Cancel) for action in kept):
            kept = tuple(_rejected(action) for action in kept)
        self._run(tuple(action for action in kept if isinstance(action, Ack | Record)))
        self._state = State(Phase.STOPPING, self._state.resume)
        for actions in self._steps():
            self._run(actions)

    def _steps(self) -> Iterator[tuple[Action, ...]]:
        try:
            requests = poll_requests(self._spool, self._job_id)
        except (SteerError, OSError) as error:
            if str(error) not in self._poll_errors:
                self._poll_errors.add(str(error))
                self._log(f"steer poll failed: {error}")
            return
        pending = {request.id for request in requests}
        self._unacked = {request_id: ack for request_id, ack in self._unacked.items() if request_id in pending}
        for ack in list(self._unacked.values()):
            self._ack(ack)
        for request in requests:
            if request.id not in self._stepped:
                self._stepped.add(request.id)
                yield self._step(Steer(request, self._session.harness_session_id))

    def _step(self, event: Steer | ChildExited) -> tuple[Action, ...]:
        self._state, actions = step(self._state, event)
        if self._on_step is not None:
            self._on_step(self._state, event, actions)
        return actions

    def _run(self, actions: tuple[Action, ...]) -> tuple[str, ...] | None:
        argv = None
        for action in actions:
            match action:
                case Ack():
                    self._ack(action)
                case Record(actor, op, text, status, pinned_to_pr):
                    self._session.record_steer(actor, op, text, status, pinned_to_pr)
                case PauseBudget():
                    self._budget.pause()
                case ResumeBudget():
                    self._budget.resume()
                case SetPaused(paused):
                    self._session.set_paused(paused)
                case Launch(launch_argv):
                    argv = launch_argv
                case Terminate() | Cancel():
                    pass
        return argv

    def _ack(self, ack: Ack) -> None:
        try:
            acked = ack_request(self._spool, ack.request_id, ack.status, ack.detail)
            reason = "no pending request"
        except (SteerError, OSError) as error:
            acked, reason = False, str(error)
        if acked:
            self._unacked.pop(ack.request_id, None)
            return
        if ack.request_id not in self._unacked:
            self._log(f"steer ack {ack.request_id} failed: {reason}")
        self._unacked[ack.request_id] = ack


def _rejected(action: Action) -> Action:
    match action:
        case Ack(request_id):
            return Ack(request_id, "rejected", STOPPING_DETAIL)
        case Record():
            return replace(action, status="rejected")
    return action
