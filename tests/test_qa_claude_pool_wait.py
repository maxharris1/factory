"""An unavailable Claude login is a queue condition before the first launch."""
import pytest

from lib import account_doctor, qa_cloud
from lib.machines_yml import orch_host
from lib.qa_runners import AccountState, RunnerOutage
from tests.test_qa_cloud import Lab, WEIGHTED, _adapter_calls

CLAUDE = "claude-cloud"
CURSOR = "cursor-cloud"


def _held(lab, monkeypatch):
    env = next(r.environment for r in lab.run.thread.base.factory.qa.runners if r.name == CLAUDE)
    lab.worker.serving = {CLAUDE: {env: frozenset({"a", "b"})}}
    lab.worker.pool_machines = lambda: None
    states = {"a": AccountState(signed_in=False), "b": AccountState(paused=True)}

    def current(connection, machines, accounts, now, project=None):
        assert set(accounts) == set(states)
        return states.copy()

    monkeypatch.setattr(qa_cloud, "read_account_states", current)
    return states


def test_no_eligible_login_waits_and_recovers_on_first_available_account(tmp_path, monkeypatch):
    lab = Lab(tmp_path, lanes=1)
    states = _held(lab, monkeypatch)
    job = lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT COUNT(*) FROM qa_lanes") == [(0,)]
    assert not lab.posted and not lab.launched()
    states["a"] = AccountState()
    lab.tick()
    assert len(lab.fakes[CLAUDE].launched) == 1


@pytest.mark.parametrize("assignment", [None, WEIGHTED])
def test_fallback_checks_the_destination_pool_before_moving(tmp_path, monkeypatch, assignment):
    lab = Lab(tmp_path, lanes=1, runners=(CURSOR, CLAUDE))
    states = _held(lab, monkeypatch)
    job = lab.enqueue(ids=1, runner=CURSOR, assignment=assignment)
    lab.fakes[CURSOR].launch_errors.append(RunnerOutage("not submitted"))
    lab.tick()
    assert not lab.fakes[CLAUDE].launched and not lab.posted
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    states["b"] = AccountState()
    lab.run.now[0] += 10000
    lab.fakes[CURSOR].launch_errors.append(RunnerOutage("not submitted"))
    lab.tick()
    assert len(lab.fakes[CLAUDE].launched) == 1


def test_sqlite_signin_holds_are_scoped_and_release_without_a_worker_restart(tmp_path):
    lab = Lab(tmp_path, lanes=1)
    queue = lab.run.queue
    env = lab.run.thread.base.factory.qa.runners[0].environment
    lab.worker.serving = {CLAUDE: {env: frozenset({"held", "busy"}), "other": frozenset({"free"})}}
    lab.worker.pool_machines = lambda: None
    with queue.connect() as db:
        account_doctor.hold(db, "held", orch_host(None), "runtime", "signed out", queue.now())
        assert account_doctor.reserve_pair(db, "busy", orch_host(None), "test", queue.now())
        db.commit()
    lab.enqueue(ids=1)
    lab.tick()
    assert not lab.launched() and not lab.posted
    with queue.connect() as db:
        account_doctor.release_pair(db, "busy", orch_host(None), "test")
        db.commit()
    lab.tick()
    assert len(lab.fakes[CLAUDE].launched) == 1


def test_uncertain_attempt_reconciles_even_when_the_pool_is_now_unavailable(tmp_path, monkeypatch):
    lab = Lab(tmp_path, lanes=1)
    lab.silent.add((0, 1))
    job = lab.enqueue(ids=1)
    lab.tick()
    [(agent,)] = lab.run.rows("SELECT agent_id FROM qa_lanes WHERE job_id=?", job)
    assert agent
    with lab.run.queue.connect() as db:
        db.execute("UPDATE qa_lanes SET agent_id=NULL, agent_url=NULL, state='launching' WHERE job_id=?", (job,))
    lab.worker = lab.new_worker()
    _held(lab, monkeypatch)
    calls = _adapter_calls(lab, CLAUDE)
    lab.tick()
    assert len(calls) == len(lab.fakes[CLAUDE].launched) == 1
    assert lab.run.rows("SELECT agent_id FROM qa_lanes WHERE job_id=?", job) == [(agent,)]
