from __future__ import annotations

import json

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
)
from lib.telemetry import STEER_EVENT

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
