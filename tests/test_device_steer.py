from __future__ import annotations

import json

import pytest

from lib.device_steer import transition_line
from lib.harnesses.resume_steer import ChildExited, Phase, State, Steer, resume_command, step
from lib.steer_control import new_request

CURSOR = resume_command("cursor", ("cursor-agent", "--output-format", "stream-json", "-p", "--force"))
UNSUPPORTED = resume_command("cursor", ("cursor-agent",))
KEYS = ["type", "phase", "request_id", "op", "actor", "status", "detail", "text", "budget", "paused", "cancel"]
QUIET = {"budget": None, "paused": None, "cancel": False}


def _request(phase, op, *, text=None, resume=CURSOR, session_id="S-1"):
    return State(phase, resume), Steer(new_request("job1", op, "max", text=text), session_id)


def _fields(op, text, status, detail):
    return {"op": op, "actor": "max", "status": status, "detail": detail, "text": text}


CASES = {
    "running-nudge": (_request(Phase.RUNNING, "nudge", text="rebase"),
                      {"phase": "running", **_fields("nudge", "rebase", "applied", ""), **QUIET}),
    "running-pause": (_request(Phase.RUNNING, "pause"),
                      {"phase": "paused", **_fields("pause", None, "applied", ""),
                       "budget": "pause", "paused": True, "cancel": False}),
    "paused-resume": (_request(Phase.PAUSED, "resume"),
                      {"phase": "running", **_fields("resume", None, "applied", ""),
                       "budget": "resume", "paused": False, "cancel": False}),
    "paused-nudge": (_request(Phase.PAUSED, "nudge", text="look"),
                     {"phase": "paused_turn", **_fields("nudge", "look", "applied", ""),
                      "budget": "resume", "paused": None, "cancel": False}),
    "running-stop": (_request(Phase.RUNNING, "stop"),
                     {"phase": "stopping", **_fields("stop", None, "applied", ""), **QUIET, "cancel": True}),
    "stopping-nudge": (_request(Phase.STOPPING, "nudge", text="hi"),
                       {"phase": "stopping", **_fields("nudge", "hi", "rejected", "stopping"), **QUIET}),
    "unsupported-resume": (_request(Phase.PAUSED, "resume", resume=UNSUPPORTED),
                           {"phase": "paused", **_fields("resume", None, "rejected", "steer-unsupported"), **QUIET}),
    "no-session-id": (_request(Phase.RUNNING, "nudge", text="hi", session_id=None),
                      {"phase": "running", **_fields("nudge", "hi", "failed", "no-session-id-yet"), **QUIET}),
    "exit-paused-turn": ((State(Phase.PAUSED_TURN, CURSOR), ChildExited()),
                         {"phase": "paused", "budget": "pause", "paused": None, "cancel": False}),
    "exit-running": ((State(Phase.RUNNING, CURSOR), ChildExited()), {"phase": "stopping", **QUIET}),
}


def _line(prior: State, event: Steer | ChildExited) -> bytes:
    state, actions = step(prior, event)
    return transition_line(state, event, actions)


@pytest.mark.parametrize(("transition", "expected"), CASES.values(), ids=CASES.keys())
def test_transition_line_encodes_one_reducer_step(transition, expected) -> None:
    prior, event = transition
    line = _line(prior, event)
    request = getattr(event, "request", None)
    want = dict.fromkeys(KEYS) | {"type": "orch_steer", "request_id": request and request.id} | expected
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    decoded = json.loads(line)
    assert decoded == want
    assert list(decoded) == KEYS
    assert b"S-1" not in line


def test_transition_line_keeps_multi_line_unicode_text_on_one_line() -> None:
    text = "first\nsecond é日本 \U0001f600"
    line = _line(*_request(Phase.RUNNING, "nudge", text=text))
    assert line.count(b"\n") == 1 and line.isascii()
    assert json.loads(line)["text"] == text
