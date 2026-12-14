from __future__ import annotations

from dataclasses import replace

import pytest

from lib.factory_md import FactoryConfig, HoldConfig
from lib.feeder_gates import GateLines, Holds, PathPolicy, Ref
from lib.initiative_graph import InitiativeGraph, ReadySet, Ticket
from lib.initiative_publish import (
    AuthorizationError,
    DraftTicket,
    PublishAuthorization,
    PublishError,
    plan_batch,
)

APP = "org/app"


def _config(tickets: str = "github", **overrides) -> FactoryConfig:
    return FactoryConfig(
        base_branch="main",
        tickets=tickets,
        builder_harness="claude",
        reviewer_harness="codex",
        rounds_low=2,
        rounds_high=3,
        verify="none",
        ship="handoff",
        skills=(),
        **overrides,
    )


def _auth(initiative: str = "init", tracker: str = "github") -> PublishAuthorization:
    return PublishAuthorization(actor="max", initiative_id=initiative, tracker=tracker)


def _draft(tid: str, *touches: str, repo: str = APP, depends_on: tuple[str, ...] = (), risk: str = "low") -> DraftTicket:
    return DraftTicket(Ticket(tid, repo=repo, touches=touches, depends_on=depends_on), risk=risk)


def _plan(drafts, configs=None, **kwargs):
    kwargs.setdefault("authorization", _auth())
    return plan_batch("init", drafts, configs or {APP: _config()}, **kwargs)


def _feeder_wait(batch: tuple[str, ...], drafts, in_flight=(), max_holders=2):
    refs = {d.ticket.id: Ref("github", d.ticket.repo, d.ticket.id) for d in drafts}
    lines = {d.ticket.id: GateLines(touches=frozenset(d.ticket.touches)) for d in drafts}
    holds = Holds(policies={APP: PathPolicy(max_holders=max_holders)})
    for tid in in_flight:
        holds.take(refs[tid], (), lines[tid])
    for tid in batch:
        if (wait := holds.collision(refs[tid], lines[tid])) is not None:
            return wait
        holds.take(refs[tid], (), lines[tid])
    return None


DIRECTORY_DRAFTS = (_draft("a", "lib/x/"), _draft("b", "lib/y/"), _draft("c", "lib/"))


def test_in_flight_directory_case_admits_one_sibling() -> None:
    with_parent = _plan(DIRECTORY_DRAFTS, in_flight=("c",))
    assert with_parent.batch == ("a",)
    assert with_parent.alternatives == (("a",), ("b",))
    assert with_parent.optimality == "proven-widest"
    assert _feeder_wait(("a", "b"), DIRECTORY_DRAFTS, in_flight=("c",)) is not None

    released = _plan(DIRECTORY_DRAFTS, done=("c",))
    assert released.batch == ("a", "b")
    assert _feeder_wait(released.batch, DIRECTORY_DRAFTS) is None


def test_110_ticket_chain_is_feasible_not_proven() -> None:
    drafts = tuple(_draft(f"t{i:03}", f"f{i}.py", f"f{i + 1}.py") for i in range(110))
    plan = _plan(drafts, {APP: _config(max_holders_per_path=1)})
    assert plan.optimality == "feasible"
    assert len(plan.batch) == 55
    chosen = {int(tid[1:]) for tid in plan.batch}
    assert not any(i + 1 in chosen for i in chosen)
    for batch in plan.alternatives:
        assert _feeder_wait(batch, drafts, max_holders=1) is None


def test_small_graph_is_proven_widest_until_budget_runs_out() -> None:
    drafts = tuple(_draft(name, f"{name}.py", f"{nxt}.py") for name, nxt in zip("abcde", "bcdef"))
    assert _plan(drafts).optimality == "proven-widest"
    assert _plan(drafts, search_budget=4).optimality == "feasible"


@pytest.mark.parametrize(
    ("ready_batch", "kwargs", "reason"),
    [
        (("a", "b"), {"in_flight": ("c",)}, "waiting on file"),
        (("d",), {}, "unfinished dependencies c"),
    ],
)
def test_inadmissible_batch_fails_closed(monkeypatch, ready_batch, kwargs, reason) -> None:
    drafts = (*DIRECTORY_DRAFTS, _draft("d", "docs/d.md", depends_on=("c",)))
    forged = ReadySet(
        eligible=ready_batch,
        widest=ready_batch,
        widest_alternatives=(ready_batch,),
        blocked={},
        held={},
        optimal=True,
        explored=1,
    )
    monkeypatch.setattr(InitiativeGraph, "ready_set", lambda self, **_: forged)
    with pytest.raises(PublishError, match=reason):
        _plan(drafts, **kwargs)


def test_protected_changes_flagged_for_review() -> None:
    config = _config(hold=HoldConfig(paths=("lib/hold.py", ".github/**")))
    drafts = (
        _draft("risky", "src/r.py", risk="high"),
        _draft("held", "lib/hold.py"),
        _draft("workflows", ".github/"),
        _draft("plain", "src/p.py"),
    )
    plan = _plan(drafts, {APP: config})
    assert dict(plan.protected_review) == {
        "risky": ("Risk: high",),
        "held": ("hold path lib/hold.py",),
        "workflows": ("hold path .github/",),
    }
    assert set(plan.batch) == {"risky", "held", "workflows", "plain"}


@pytest.mark.parametrize(
    ("hold", "touch"),
    [
        ("lib/hold.py", "lib/*.py"),
        ("lib/hold.py", "lib/hold*.py"),
        ("lib/hold.py", "lib/?old.py"),
        ("lib/hold.py", "**/*.py"),
        ("lib/hold.py", "*"),
        (".github/workflows/**", ".github/**"),
        (".github/workflows/ci.yml", ".github/*/ci.yml"),
    ],
)
def test_wildcard_touch_that_can_reach_a_hold_path_is_flagged(hold: str, touch: str) -> None:
    plan = _plan((_draft("wild", touch),), {APP: _config(hold=HoldConfig(paths=(hold,)))})
    assert dict(plan.protected_review) == {"wild": (f"hold path {touch}",)}


@pytest.mark.parametrize("touch", ["src/*.py", "docs/**", "lib/sub/*.py"])
def test_wildcard_touch_outside_hold_paths_is_not_flagged(touch: str) -> None:
    plan = _plan((_draft("wild", touch),), {APP: _config(hold=HoldConfig(paths=("lib/hold.py",)))})
    assert dict(plan.protected_review) == {}


def _cycle_drafts():
    return (_draft("a", "a.py", depends_on=("b",)), _draft("b", "b.py", depends_on=("a",)))


@pytest.mark.parametrize(
    ("drafts", "configs", "authorization", "error", "message"),
    [
        (DIRECTORY_DRAFTS, None, None, AuthorizationError, "no publish authorization"),
        (DIRECTORY_DRAFTS, None, _auth(initiative="other"), AuthorizationError, "initiative other"),
        (DIRECTORY_DRAFTS, None, _auth(tracker="linear"), AuthorizationError, "tracker linear"),
        (
            (_draft("a", "a.py"), _draft("w", "w.py", repo="org/web")),
            {APP: _config(), "Org/Web": _config("linear")},
            _auth(),
            AuthorizationError,
            "more than one tracker",
        ),
        ((_draft("w", "w.py", repo="org/web"),), None, _auth(), PublishError, "has no factory config"),
        (_cycle_drafts(), None, _auth(), PublishError, "cycle: a -> b -> a"),
        ((_draft("a", "a.py", depends_on=("ghost",)),), None, _auth(), PublishError, "unknown id: a depends_on ghost"),
    ],
)
def test_rejects_unauthorized_or_cross_tracker_runs(drafts, configs, authorization, error, message) -> None:
    with pytest.raises(error, match=message):
        _plan(drafts, configs, authorization=authorization)


def test_invalid_authorization_and_risk_are_refused() -> None:
    with pytest.raises(ValueError, match="tracker"):
        PublishAuthorization(actor="max", initiative_id="init", tracker="jira")
    with pytest.raises(ValueError, match="actor"):
        replace(_auth(), actor=" ")
    with pytest.raises(ValueError, match="risk"):
        _draft("a", "a.py", risk="medium")
