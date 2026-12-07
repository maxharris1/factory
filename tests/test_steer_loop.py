from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from lib import steer_loop
from lib.harnesses.resume_steer import NO_SESSION_ID, RESUME_TEXT, Unsupported, resume_command
from lib.harnesses.resume_steer import ChildExited, Phase, State, Steer, step
from lib.job_run import Budget
from lib.steer_control import SteerError, SteerRequest, ack_request, enqueue_request, new_request, poll_requests
from lib.steer_loop import SteerLoop

JOB = "job1"
CMD = ("cursor-agent", "--output-format", "stream-json", "-p", "--force")


def argv(session_id: str, text: str) -> tuple[str, ...]:
    return ("cursor-agent", "--resume", session_id, "--output-format", "stream-json", "-p", "--force", text)


@dataclass
class FakeSession:
    log: list[tuple]
    harness_session_id: str | None = "S-1"

    def record_steer(self, actor, op, text, status, pinned_to_pr=False):
        self.log.append(("record", actor, op, text, status, pinned_to_pr))

    def set_paused(self, paused):
        self.log.append(("set_paused", paused))


class LoggedBudget(Budget):
    def __init__(self, log: list[tuple], clock):
        super().__init__(600, clock=clock)
        self.log = log

    def pause(self):
        self.log.append(("budget.pause",))
        super().pause()

    def resume(self):
        self.log.append(("budget.resume",))
        super().resume()


@dataclass
class Rig:
    spool: Path
    resume: object
    now: list[float] = field(default_factory=lambda: [0.0])
    log: list[tuple] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.session = FakeSession(self.log)
        self.budget = LoggedBudget(self.log, lambda: self.now[0])
        self.loop = SteerLoop(self.spool, JOB, self.resume, self.session, self.budget, self.messages.append)

    def send(self, op: str, text: str | None = None) -> SteerRequest:
        request = new_request(JOB, op, "alice", text=text)
        enqueue_request(self.spool, request)
        return request

    def ack(self, request: SteerRequest) -> tuple[str, str] | None:
        [path] = self.spool.glob(f"*-{request.id}.json")
        ack = json.loads(path.read_text()).get("ack")
        return None if ack is None else (ack["status"], ack["detail"])

    def pending(self) -> list[str]:
        return [r.op for r in poll_requests(self.spool, JOB)]

    def calls(self, name: str) -> list[tuple]:
        return [entry for entry in self.log if entry[0] == name]

    def pause(self) -> None:
        self.send("pause")
        assert self.loop.tick() == "stop"
        assert self.loop.after(False) == "paused"
        self.log.clear()


@pytest.fixture
def rig(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    return Rig(spool, resume_command("cursor", CMD))


@pytest.mark.parametrize("count", [0, 1, 2])
def test_each_call_polls_once(rig, monkeypatch, count):
    polls = []

    def spy(*args, **kwargs):
        polls.append(1)
        return poll_requests(*args, **kwargs)

    monkeypatch.setattr(steer_loop, "poll_requests", spy)
    for _ in range(count):
        rig.send("resume")
    rig.loop.tick()
    assert len(polls) == 1
    for _ in range(count):
        rig.send("resume")
    rig.loop.idle()
    assert len(polls) == 2


def test_nudge_relaunches_after_the_child_stops(rig):
    nudge = rig.send("nudge", "rebase")
    assert rig.loop.tick() == "stop"
    assert rig.ack(nudge) is None
    assert rig.loop.after(False) == argv("S-1", "rebase")
    assert rig.loop.after(False) == "end"
    assert rig.ack(nudge) == ("applied", "")
    assert rig.calls("record") == [("record", "alice", "nudge", "rebase", "applied", False)]
    assert not rig.budget.paused


def test_pause_runs_its_hooks_only_after_the_child_stops(rig):
    pause = rig.send("pause")
    assert rig.loop.tick() == "stop"
    assert (rig.ack(pause), rig.budget.paused, rig.log) == (None, False, [])
    assert rig.loop.after(False) == "paused"
    assert rig.log == [
        ("budget.pause",),
        ("set_paused", True),
        ("record", "alice", "pause", None, "applied", False),
    ]
    assert rig.ack(pause) == ("applied", "")
    assert rig.messages == []


def test_nudge_while_paused_credits_only_paused_time(rig):
    rig.now[0] = 10
    rig.pause()
    rig.now[0] = 20
    rig.send("nudge", "look")
    assert rig.loop.idle() == argv("S-1", "look")
    assert not rig.budget.paused
    assert rig.calls("set_paused") == []
    rig.now[0] = 50
    assert rig.loop.after(True) == "paused"
    assert rig.budget.paused
    rig.now[0] = 70
    assert rig.budget.remaining() == 600 + 10 + 20 - 70


def test_resume_relaunches_with_resume_text(rig):
    rig.send("pause")
    rig.loop.tick()
    rig.loop.after(False)
    rig.send("resume")
    assert rig.loop.idle() == argv("S-1", RESUME_TEXT)
    assert rig.calls("set_paused") == [("set_paused", True), ("set_paused", False)]
    assert not rig.budget.paused


def test_stop_while_running_cancels_then_acks(rig):
    stop = rig.send("stop")
    assert rig.loop.tick() == "cancel"
    assert rig.ack(stop) is None
    assert rig.loop.after(False) == "end"
    assert rig.ack(stop) == ("applied", "")
    assert len(rig.calls("record")) == 1


def test_stop_while_paused_cancels_with_ack_written(rig):
    rig.pause()
    stop = rig.send("stop")
    assert rig.loop.idle() == "cancel"
    assert rig.ack(stop) == ("applied", "")
    assert rig.calls("record") == [("record", "alice", "stop", None, "applied", False)]


def test_nudge_without_session_id_fails_and_keeps_running(rig):
    rig.session.harness_session_id = None
    nudge = rig.send("nudge", "hi")
    assert rig.loop.tick() == "keep"
    assert rig.ack(nudge) == ("failed", NO_SESSION_ID)
    assert rig.log == [("record", "alice", "nudge", "hi", "failed", False)]
    assert rig.messages == []


@pytest.mark.parametrize("op", ["nudge", "pause"])
def test_unsupported_resume_rejects_all_but_stop(tmp_path, op):
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    rig = Rig(spool, Unsupported("harness"))
    request = rig.send(op, "hi" if op == "nudge" else None)
    assert rig.loop.tick() == "keep"
    assert rig.ack(request) == ("rejected", "steer-unsupported")
    rig.send("stop")
    assert rig.loop.tick() == "cancel"


def test_tick_steps_one_terminating_request_per_poll(rig):
    rig.send("nudge", "first")
    rig.send("pause")
    assert rig.loop.tick() == "stop"
    assert rig.pending() == ["nudge", "pause"]
    assert rig.loop.after(False) == argv("S-1", "first")
    assert rig.pending() == ["pause"]
    assert rig.loop.tick() == "stop"
    assert rig.loop.after(False) == "paused"


@pytest.mark.parametrize(
    ("ops", "expected", "left"),
    [
        (("resume", "stop"), argv("S-1", RESUME_TEXT), ["stop"]),
        (("stop", "nudge"), "cancel", []),
    ],
)
def test_idle_stops_at_the_first_launch_and_settles_requests_behind_a_cancel(rig, ops, expected, left):
    rig.pause()
    for op in ops:
        rig.send(op, "hi" if op == "nudge" else None)
    assert rig.loop.idle() == expected
    assert rig.pending() == left


def test_stop_while_paused_rejects_the_requests_queued_behind_it(rig):
    rig.pause()
    rig.send("stop")
    nudge = rig.send("nudge", "late")
    assert rig.loop.idle() == "cancel"
    assert rig.ack(nudge) == ("rejected", "stopping")


def test_stop_while_running_rejects_the_requests_queued_behind_it(rig):
    stop = rig.send("stop")
    nudge = rig.send("nudge", "late")
    assert rig.loop.tick() == "cancel"
    assert rig.loop.after(False) == "end"
    assert (rig.ack(stop), rig.ack(nudge)) == (("applied", ""), ("rejected", "stopping"))
    assert rig.pending() == []


def test_child_exit_while_running_rejects_the_requests_still_queued(rig):
    nudge = rig.send("nudge", "late")
    assert rig.loop.after(True) == "end"
    assert rig.ack(nudge) == ("rejected", "stopping")
    assert rig.pending() == []


def test_child_exit_while_running_ends_quietly(rig):
    assert rig.loop.after(True) == "end"
    assert rig.log == []
    assert rig.messages == []


def test_idle_without_a_launch_stays_paused(rig):
    rig.pause()
    assert rig.loop.idle() == "paused"
    pause = rig.send("pause")
    assert rig.loop.idle() == "paused"
    assert rig.ack(pause) == ("applied", "already")
    assert rig.loop.after(False) == "paused"


def test_session_id_is_read_when_each_request_steps(rig):
    rig.send("nudge", "one")
    rig.loop.tick()
    assert rig.loop.after(False) == argv("S-1", "one")
    rig.session.harness_session_id = "S-2"
    rig.send("nudge", "two")
    rig.loop.tick()
    assert rig.loop.after(False) == argv("S-2", "two")


FAILURES = {
    "oserror": OSError("disk gone"),
    "steer-error": SteerError("spool broken"),
    "false": False,
}


def failing_ack(monkeypatch, failure, times: int = 1) -> list[tuple]:
    calls = []

    def fake(spool, request_id, status, detail=""):
        calls.append((request_id, status, detail))
        if len(calls) <= times:
            if failure is False:
                return False
            raise failure
        return ack_request(spool, request_id, status, detail)

    monkeypatch.setattr(steer_loop, "ack_request", fake)
    return calls


def counted_steps(monkeypatch) -> list[object]:
    events = []
    real = steer_loop.step

    def spy(state, event):
        events.append(event)
        return real(state, event)

    monkeypatch.setattr(steer_loop, "step", spy)
    return events


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES.keys())
def test_failed_ack_is_retried_alone_on_a_later_poll(rig, monkeypatch, failure):
    calls = failing_ack(monkeypatch, failure)
    events = counted_steps(monkeypatch)
    resume = rig.send("resume")
    assert rig.loop.tick() == "keep"
    assert rig.ack(resume) is None
    assert rig.calls("record") == [("record", "alice", "resume", None, "applied", False)]
    assert len(rig.messages) == 1
    assert resume.id in rig.messages[0]
    assert rig.loop.tick() == "keep"
    assert rig.ack(resume) == ("applied", "already")
    assert calls == [(resume.id, "applied", "already")] * 2
    assert len(rig.calls("record")) == 1
    assert len(rig.messages) == 1
    assert len(events) == 1
    assert rig.loop.tick() == "keep"
    assert len(calls) == 2


def test_ack_that_fails_twice_logs_once(rig, monkeypatch):
    calls = failing_ack(monkeypatch, OSError("disk gone"), times=2)
    resume = rig.send("resume")
    rig.loop.tick()
    rig.loop.tick()
    assert rig.ack(resume) is None
    rig.loop.tick()
    assert rig.ack(resume) == ("applied", "already")
    assert len(calls) == 3
    assert len(rig.messages) == 1
    assert len(rig.calls("record")) == 1


def test_terminating_request_retries_its_ack_on_the_next_idle(rig, monkeypatch):
    failing_ack(monkeypatch, OSError("disk gone"))
    events = counted_steps(monkeypatch)
    pause = rig.send("pause")
    assert rig.loop.tick() == "stop"
    assert rig.loop.after(False) == "paused"
    assert rig.ack(pause) is None
    assert rig.loop.idle() == "paused"
    assert rig.ack(pause) == ("applied", "")
    assert rig.calls("budget.pause") == [("budget.pause",)]
    assert rig.calls("set_paused") == [("set_paused", True)]
    assert len(rig.calls("record")) == 1
    assert len(rig.messages) == 1
    assert len(events) == 1


def test_poll_error_logs_once_per_message_and_recovers(rig, monkeypatch):
    errors = [SteerError("a"), SteerError("a"), OSError("b")]

    def flaky(spool, job_id):
        if errors:
            raise errors.pop(0)
        return poll_requests(spool, job_id)

    monkeypatch.setattr(steer_loop, "poll_requests", flaky)
    assert rig.loop.tick() == "keep"
    assert rig.loop.idle() == "paused"
    assert rig.loop.tick() == "keep"
    assert len(rig.messages) == 2
    assert "a" in rig.messages[0]
    assert "b" in rig.messages[1]
    assert rig.calls("record") == []
    resume = rig.send("resume")
    assert rig.loop.tick() == "keep"
    assert rig.ack(resume) == ("applied", "already")
    assert len(rig.calls("record")) == 1
    assert len(rig.messages) == 2


def hooked(rig, on_step=None) -> Rig:
    def logged(state, event, actions):
        rig.log.append(("step", state.phase, type(event).__name__, actions))

    rig.loop = SteerLoop(
        rig.spool, JOB, rig.resume, rig.session, rig.budget, rig.messages.append, on_step=on_step or logged
    )
    return rig


def test_on_step_fires_once_per_pause_before_its_hooks_run(rig):
    hooked(rig).send("pause")
    assert rig.loop.tick() == "stop"
    assert rig.loop.after(False) == "paused"
    names = [entry[0] for entry in rig.log]
    assert names.count("step") == 1
    assert names.index("step") < names.index("budget.pause") < names.index("set_paused")
    assert rig.log[0][1:3] == (Phase.PAUSED, "Steer")


def test_on_step_reports_the_reducer_transition(rig):
    seen = []
    hooked(rig, lambda state, event, actions: seen.append((state, event, actions)))
    rig.send("nudge", "look")
    rig.loop.tick()
    rig.loop.after(True)
    prior = State(Phase.RUNNING, rig.resume)
    for state, event, actions in seen:
        assert step(prior, event) == (state, actions)
        prior = state
    assert [type(event) for _, event, _ in seen] == [Steer, ChildExited]


def test_on_step_fires_once_per_stepping_call(rig, monkeypatch):
    failing_ack(monkeypatch, OSError("disk gone"))
    hooked(rig)

    def steps() -> list[tuple]:
        return [entry[1:3] for entry in rig.calls("step")]

    rig.send("nudge", "rebase")
    assert rig.loop.tick() == "stop"
    assert steps() == [(Phase.RUNNING, "Steer")]
    assert rig.loop.after(False) == argv("S-1", "rebase")
    assert len(steps()) == 1
    rig.send("pause")
    assert rig.loop.tick() == "stop"
    assert steps()[1:] == [(Phase.PAUSED, "Steer")]
    assert rig.loop.after(False) == "paused"
    assert len(steps()) == 2
    rig.send("nudge", "look")
    assert rig.loop.idle() == argv("S-1", "look")
    assert steps()[2:] == [(Phase.PAUSED_TURN, "Steer")]
    names = [entry[0] for entry in rig.log]
    assert len(names) - names[::-1].index("step") - 1 < names.index("budget.resume")
    assert rig.loop.after(True) == "paused"
    assert steps()[3:] == [(Phase.PAUSED, "ChildExited")]


def test_finish_rejects_the_requests_still_queued_in_a_paused_turn(rig):
    rig.pause()
    rig.send("nudge", "look")
    assert rig.loop.idle() == argv("S-1", "look")
    late = rig.send("resume")
    rig.loop.finish()
    assert rig.ack(late) == ("rejected", "stopping")
    assert rig.pending() == []


def test_poll_seconds_defaults_to_half_a_second_and_can_be_set(rig):
    assert rig.loop.poll_seconds == 0.5
    loop = SteerLoop(rig.spool, JOB, rig.resume, rig.session, rig.budget, rig.messages.append, poll_seconds=0.1)
    assert loop.poll_seconds == 0.1


def test_finish_settles_a_stop_kept_by_tick(rig):
    stop = rig.send("stop")
    assert rig.loop.tick() == "cancel"
    assert rig.ack(stop) is None
    rig.loop.finish()
    assert rig.ack(stop) == ("applied", "")
    assert rig.calls("record") == [("record", "alice", "stop", None, "applied", False)]
    assert rig.pending() == []


@pytest.mark.parametrize("op", ["nudge", "pause"])
def test_finish_rejects_an_aborted_kept_step(rig, op):
    text = "look" if op == "nudge" else None
    request = rig.send(op, text)
    assert rig.loop.tick() == "stop"
    rig.loop.finish()
    assert rig.ack(request) == ("rejected", "stopping")
    assert rig.log == [("record", "alice", op, text, "rejected", False)]
    assert not rig.budget.paused
    assert rig.pending() == []


def test_finish_settles_the_kept_step_before_rejecting_later_requests(rig):
    stop = rig.send("stop")
    assert rig.loop.tick() == "cancel"
    nudge = rig.send("nudge", "late")
    rig.loop.finish()
    assert rig.calls("record") == [
        ("record", "alice", "stop", None, "applied", False),
        ("record", "alice", "nudge", "late", "rejected", False),
    ]
    assert (rig.ack(stop), rig.ack(nudge)) == (("applied", ""), ("rejected", "stopping"))
    rig.loop.finish()
    assert len(rig.calls("record")) == 2
