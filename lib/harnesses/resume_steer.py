from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from lib.steer_control import SteerRequest

HARNESS = "harness"
NOT_PRINT_MODE = "not print mode"
ALREADY_RESUMES = "already resumes"
AMBIGUOUS_PROMPT = "ambiguous prompt"

_RESUME_OPTIONS = frozenset({"--resume", "--conversation", "-r", "--continue"})
_RESUME_PREFIXES = ("--resume=", "--conversation=")


@dataclass(frozen=True)
class ResumeSpec:
    flag: str
    print_flags: frozenset[str]
    prompt_prefixes: tuple[str, ...]
    value_options: frozenset[str]
    resume_options: frozenset[str] = _RESUME_OPTIONS


RESUME_SPECS: dict[str, ResumeSpec] = {
    "cursor": ResumeSpec(
        flag="--resume",
        print_flags=frozenset({"-p", "--print"}),
        prompt_prefixes=(),
        value_options=frozenset(
            {"--output-format", "--model", "-m", "--mode", "--api-key", "--workspace"}
        ),
    ),
    "gemini": ResumeSpec(
        flag="--conversation",
        print_flags=frozenset({"-p", "--print", "--prompt"}),
        prompt_prefixes=("--prompt=", "--print="),
        value_options=frozenset(
            {
                "-o",
                "--output-format",
                "--model",
                "-m",
                "--effort",
                "--input-format",
                "--print-timeout",
            }
        ),
        resume_options=_RESUME_OPTIONS | {"-c"},
    ),
}


@dataclass(frozen=True)
class Unsupported:
    reason: str


@dataclass(frozen=True)
class ResumeCommand:
    flag: str
    head: tuple[str, ...]
    tail: tuple[str, ...]
    prompt_prefix: str

    def argv(self, session_id: str, message: str) -> tuple[str, ...]:
        return (
            self.head[0],
            self.flag,
            session_id,
            *self.head[1:],
            self.prompt_prefix + message,
            *self.tail,
        )


def resume_command(driver: str, argv: Sequence[str]) -> ResumeCommand | Unsupported:
    spec = RESUME_SPECS.get(driver)
    if spec is None:
        return Unsupported(HARNESS)
    cmd = tuple(argv)
    rest = cmd[1:]
    if not any(
        part in spec.print_flags or part.startswith(spec.prompt_prefixes) for part in rest
    ):
        return Unsupported(NOT_PRINT_MODE)
    if any(part in spec.resume_options or part.startswith(_RESUME_PREFIXES) for part in rest):
        return Unsupported(ALREADY_RESUMES)
    slots: list[tuple[int, str]] = []
    skip_value = False
    for index, part in enumerate(rest, start=1):
        if skip_value:
            skip_value = False
        elif part in spec.value_options:
            skip_value = True
        elif prefix := next((p for p in spec.prompt_prefixes if part.startswith(p)), None):
            slots.append((index, prefix))
        elif part == "-" or not part.startswith("-"):
            slots.append((index, ""))
    if len(slots) > 1:
        return Unsupported(AMBIGUOUS_PROMPT)
    if not slots:
        return ResumeCommand(spec.flag, cmd, (), "")
    index, prefix = slots[0]
    return ResumeCommand(spec.flag, cmd[:index], cmd[index + 1 :], prefix)


NO_SESSION_ID = "no-session-id-yet"
STEER_UNSUPPORTED = "steer-unsupported"
STOPPING_DETAIL = "stopping"
ALREADY = "already"
RESUME_TEXT = "The operator resumed this job. Continue from where you stopped."


class Phase(Enum):
    RUNNING = "running"
    PAUSED = "paused"
    PAUSED_TURN = "paused_turn"
    STOPPING = "stopping"


@dataclass(frozen=True)
class State:
    phase: Phase
    resume: ResumeCommand | Unsupported


@dataclass(frozen=True)
class Steer:
    request: SteerRequest
    session_id: str | None


@dataclass(frozen=True)
class ChildExited:
    pass


@dataclass(frozen=True)
class Terminate:
    pass


@dataclass(frozen=True)
class Cancel:
    pass


@dataclass(frozen=True)
class PauseBudget:
    pass


@dataclass(frozen=True)
class ResumeBudget:
    pass


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]


@dataclass(frozen=True)
class SetPaused:
    paused: bool


@dataclass(frozen=True)
class Ack:
    request_id: str
    status: str
    detail: str


@dataclass(frozen=True)
class Record:
    actor: str
    op: str
    text: str | None
    status: str
    pinned_to_pr: bool


Action = Terminate | Launch | PauseBudget | ResumeBudget | SetPaused | Ack | Record | Cancel
_Effects = Callable[[ResumeCommand | Unsupported, str | None, str | None], tuple[Action, ...]]


@dataclass(frozen=True)
class _Row:
    to: Phase | None
    needs_id: bool
    detail: str
    effects: _Effects


def _fixed(*actions: Action) -> _Effects:
    return lambda cmd, session_id, text: actions


_ROWS: dict[tuple[Phase, str], _Row] = {
    (Phase.RUNNING, "nudge"): _Row(
        None, True, "", lambda cmd, sid, text: (Terminate(), Launch(cmd.argv(sid, text)))
    ),
    (Phase.RUNNING, "pause"): _Row(
        Phase.PAUSED, True, "", _fixed(Terminate(), PauseBudget(), SetPaused(True))
    ),
    (Phase.RUNNING, "resume"): _Row(None, False, ALREADY, _fixed()),
    (Phase.RUNNING, "stop"): _Row(Phase.STOPPING, False, "", _fixed(Terminate(), Cancel())),
    (Phase.PAUSED, "nudge"): _Row(
        Phase.PAUSED_TURN, True, "", lambda cmd, sid, text: (ResumeBudget(), Launch(cmd.argv(sid, text)))
    ),
    (Phase.PAUSED, "pause"): _Row(None, False, ALREADY, _fixed()),
    (Phase.PAUSED, "resume"): _Row(
        Phase.RUNNING,
        True,
        "",
        lambda cmd, sid, text: (ResumeBudget(), SetPaused(False), Launch(cmd.argv(sid, RESUME_TEXT))),
    ),
    (Phase.PAUSED, "stop"): _Row(Phase.STOPPING, False, "", _fixed(Cancel())),
    (Phase.PAUSED_TURN, "nudge"): _Row(
        None, True, "", lambda cmd, sid, text: (Terminate(), Launch(cmd.argv(sid, text)))
    ),
    (Phase.PAUSED_TURN, "pause"): _Row(None, False, ALREADY, _fixed()),
    (Phase.PAUSED_TURN, "resume"): _Row(Phase.RUNNING, True, "", _fixed(SetPaused(False))),
    (Phase.PAUSED_TURN, "stop"): _Row(Phase.STOPPING, False, "", _fixed(Terminate(), Cancel())),
}

_EXITS: dict[Phase, tuple[Phase, tuple[Action, ...]]] = {
    Phase.RUNNING: (Phase.STOPPING, ()),
    Phase.PAUSED: (Phase.PAUSED, ()),
    Phase.PAUSED_TURN: (Phase.PAUSED, (PauseBudget(),)),
    Phase.STOPPING: (Phase.STOPPING, ()),
}


def _outcome(request: SteerRequest, status: str, detail: str) -> tuple[Action, ...]:
    return (
        Ack(request.id, status, detail),
        Record(request.actor, request.op, request.text, status, request.pin_to_pr),
    )


def step(state: State, event: Steer | ChildExited) -> tuple[State, tuple[Action, ...]]:
    if isinstance(event, ChildExited):
        phase, actions = _EXITS[state.phase]
        return State(phase, state.resume), actions
    request = event.request
    if state.phase is Phase.STOPPING:
        return state, _outcome(request, "rejected", STOPPING_DETAIL)
    row = _ROWS[state.phase, request.op]
    if request.op != "stop":
        if isinstance(state.resume, Unsupported):
            return state, _outcome(request, "rejected", STEER_UNSUPPORTED)
        if row.needs_id and event.session_id is None:
            return state, _outcome(request, "failed", NO_SESSION_ID)
    effects = row.effects(state.resume, event.session_id, request.text)
    return State(row.to or state.phase, state.resume), effects + _outcome(request, "applied", row.detail)
