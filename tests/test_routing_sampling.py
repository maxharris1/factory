import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import account_doctor, lane_limit, routing_settings, usage_readings
from lib.dispatch import helpers
from lib.dispatch.helpers import _detail_routing, _route_go, _ticket_facts
from lib.dispatch.rebase import RebaseStep
from lib.dispatch.types import RetargetProof, RouteError
from lib.device_pool import DevicePool
from lib.dispatcher import CIResult, Dispatcher
from lib.factory_md import FactoryRouting
from lib.machines_yml import Account, Device, MachinesConfig
from lib.orch_yml import Project
from lib.queue import JobRequest, SQLiteJobQueue
from lib.role_router import (
    Draw,
    GuardFacts,
    Hardness,
    HarnessShares,
    HeadroomReading,
    RoutingError,
    Sample,
    TicketFacts,
    central_pool,
    central_routing,
    family_for,
    sample_json,
)
from lib.wait import format_job
from tests.test_dispatcher import (
    TRUSTED_LOGINS,
    FakeGrokDelivery,
    FakeReviewActions,
    comment,
    factory,
    ticket,
    track,
)
from tests.test_dispatcher import setup as unconfigured_setup

HEAD = "a" * 40
ROUTED = replace(factory(), routing=FactoryRouting(budget="medium"))


def _go(extra: str = "", state: str = "building") -> str:
    return (
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator "
        f"state={state} {extra}-->\nGo.\n"
    )


def _table(*, build: float, review: float, fix: float = 0.0):
    return replace(central_routing(), shares={"gemini": HarnessShares(build=build, review=review, fix=fix)})


NOW = 1_800_000_000.0


def _ticking_clock() -> Callable[[], float]:
    """A clock that moves a millisecond per read. A frozen clock gives every job the
    same created_at, and the stored-route query then breaks the tie on the job's random
    uuid, so which job a ticket restores its route from changes from run to run."""
    ticks = itertools.count()
    return lambda: NOW + next(ticks) * 0.001


BOX = Device("box", 4, {"claude": "claude-bot", "codex": "codex-bot", "gemini": "gemini-bot"}, local=True)
ONE_GEMINI_DEVICE = MachinesConfig(devices=(BOX,))
TRUSTED = {**TRUSTED_LOGINS, "github": {**TRUSTED_LOGINS["github"], "gemini-login": {"gemini-bot"}}}


def setup(
    tmp_path: Path,
    config: MachinesConfig = ONE_GEMINI_DEVICE,
    projects: tuple[Project, ...] = (),
) -> tuple[Dispatcher, SQLiteJobQueue]:
    path = tmp_path / "d.db"
    queue = SQLiteJobQueue(path, clock=_ticking_clock())
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins=TRUSTED,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        projects=projects,
        devices=SimpleNamespace(config=config, reconcile=lambda *_: None),
    )
    return dispatcher, queue


@pytest.fixture
def _guard_spy(monkeypatch: pytest.MonkeyPatch) -> tuple[list[GuardFacts], list[str]]:
    reads: list[GuardFacts] = []
    harnesses: list[str] = []
    real = Dispatcher._guards

    def counted(self: Dispatcher, ticket: object) -> Callable[[str], GuardFacts] | None:
        reader = real(self, ticket)
        if reader is None:
            return None

        def read(harness: str) -> GuardFacts:
            harnesses.append(harness)
            reads.append(reader(harness))
            return reads[-1]

        return read

    monkeypatch.setattr(Dispatcher, "_guards", counted)
    return reads, harnesses


@pytest.fixture
def guard_reads(_guard_spy: tuple[list[GuardFacts], list[str]]) -> list[GuardFacts]:
    return _guard_spy[0]


@pytest.fixture
def guard_harnesses(_guard_spy: tuple[list[GuardFacts], list[str]]) -> list[str]:
    return _guard_spy[1]


def _shares(monkeypatch: pytest.MonkeyPatch, *, build: float, review: float, fix: float = 0.0) -> None:
    table = _table(build=build, review=review, fix=fix)
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: table)


def _routing(queue: SQLiteJobQueue, action: str) -> dict:
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT detail FROM jobs WHERE action = ? ORDER BY created_at, rowid", (action,)
        ).fetchall()
    assert len(rows) == 1, action
    return json.loads(rows[0]["detail"])["routing"]


def _draw(role: str, *, picked: bool) -> Draw:
    return Draw(
        role=role,
        harness="gemini",
        seed=f"owner/repo#42:{role}",
        draw=0.1,
        share=0.25,
        chance=0.5 if picked else 0.05,
        picked=picked,
        skipped_reason=None,
        hardness=Hardness("high", False, 0, None, 1.25) if role in ("build", "fix") else None,
    )


def _seed_route(queue: SQLiteJobQueue, routing: dict) -> None:
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="build",
            recipient=str(routing["builder"]),
            source_comment_id="go-seed",
            timeout_seconds=5400,
            detail=json.dumps({"routing": routing}),
        ),
        dedupe_key="seed-route:g1",
    )


def test_the_sample_rides_the_build_review_and_fix_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=0.001, review=0.25)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))

    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    routing = json.loads(build.request.detail)["routing"]
    sample = routing["sample"]
    assert sorted(sample) == ["build", "review"]
    assert sample["build"]["seed"] == "owner/repo#42:build"
    assert sample["review"]["seed"] == "owner/repo#42:review"
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    ready = comment(
        "ready-1",
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={HEAD} -->\nReady.\n",
        author="claude-login",
        created_at=2,
    )
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))
    review = queue.claim("codex")
    assert review is not None and review.request.action == "review"
    assert json.loads(review.request.detail)["routing"]["sample"] == sample
    queue.finish(review.id, owner="codex", handoff_comment_id="verdict-1")

    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer "
        f"round=1/3 head={HEAD} verdict=REVISE risk=high -->\nRevise.\n",
        author="codex-login",
        created_at=3,
    )
    dispatcher.process(
        ticket(go, ready, verdict, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED)
    )
    fix = queue.claim("claude")
    assert fix is not None and fix.request.action == "fix"
    assert json.loads(fix.request.detail)["routing"]["sample"] == sample


def test_an_unnamed_go_replays_the_stored_sample_and_reads_no_guard_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=0.25, review=0.25)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    stored = _routing(queue, "build")
    assert stored["builder"] == "gemini" and stored["sample"]["build"]["picked"] is True
    reads = len(guard_reads)

    routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
    again = _route_go(routed, {"kind": "go", "state": "building"})

    assert again is not None and again.router_picks is not None
    assert again.factory.builder_harness == "gemini"
    assert sample_json(again.router_picks.sample) == stored["sample"]
    second = comment("go-2", _go(), author="grok-login", created_at=5)
    dispatcher.process(ticket(go, second, factory_config=ROUTED))
    assert len(guard_reads) == reads


def test_a_stored_route_without_a_sample_stays_undrawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=1.0, review=1.0)
    dispatcher, queue = setup(tmp_path)
    _seed_route(queue, {"builder": "claude", "reviewer": "codex", "builder_model": "claude-opus-5-5"})
    go = comment("go-1", _go(), author="grok-login")

    routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
    again = _route_go(routed, {"kind": "go", "state": "building"})

    assert routed.router_picks is not None and routed.router_picks.sample is None
    assert again is not None and again.router_picks is not None
    assert again.router_picks.sample is None
    assert again.factory.builder_harness == "claude"
    dispatcher.process(ticket(go, factory_config=ROUTED))
    assert guard_reads == []


def test_the_refused_reviewer_re_pick_replays_the_stored_review_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=0.25, review=0.25)
    dispatcher, queue = setup(tmp_path)
    dispatcher.refused_harnesses = frozenset({"codex"})
    sample = Sample(build=_draw("build", picked=False), review=_draw("review", picked=True))
    _seed_route(
        queue,
        {
            "builder": "claude",
            "builder_model": "claude-opus-5-5",
            "reviewer": "codex",
            "reviewer_model": "gpt-6.2-sol",
            "sample": sample_json(sample),
        },
    )

    routed = dispatcher._routed(ticket(factory_config=ROUTED))

    assert routed.factory.reviewer_harness == "gemini"
    assert routed.router_picks is not None and routed.router_picks.sample == sample
    assert guard_reads == []


@pytest.mark.parametrize("named", ["builder=claude ", "reviewer=codex "])
def test_a_go_naming_a_side_makes_no_draw_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts], named: str
) -> None:
    _shares(monkeypatch, build=1.0, review=1.0)
    dispatcher, queue = setup(tmp_path)
    dispatcher.process(ticket(comment("go-1", _go(named), author="grok-login"), factory_config=ROUTED))

    routing = _routing(queue, "build")
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert "sample" not in routing


_FEEDER_BRIEF = """<!-- orch:v1 kind=brief from=grok-bot role=orchestrator risk=high -->
**Brief for #7: Example** (factory feeder)

- Goal: Example
- Ticket: https://github.com/owner/repo/issues/7
- PR: #42 on branch `factory/issue-7` off `main`
- Risk: high (from the ticket's Risk line)
{type_line}- Start: building (the ticket names 3 files or fewer, so it starts building)
- Builder: claude; reviewer: codex

### Acceptance criteria
- ac-1: it works.

### Ticket
````
Risk: high
{ticket_lines}Depends on: none

```
Touches: fenced/inside.py
```

## Acceptance criteria

- ac-1: it works.
````

### Notes about this repo (from factory.md at `main`)
Plan first: yes
Touches: prose/a.py, prose/b.py, prose/c.py, prose/d.py
"""


def _brief_ticket(*, type_line: str, ticket_lines: str, issue_body: str):
    body = _FEEDER_BRIEF.format(type_line=type_line, ticket_lines=ticket_lines)
    brief = comment("brief-1", body, author="grok-login", created_at=0)
    return replace(ticket(brief, risk="low"), issue_body=issue_body)


def test_ticket_facts_come_from_the_trusted_brief_and_its_ticket_block() -> None:
    editable = "Plan first: yes\nTouches: issue/a.py, issue/b.py, issue/c.py, issue/d.py\n- Type: bug-fix\n"
    full = _brief_ticket(
        type_line="- Type: perf-issue\n",
        ticket_lines="Plan first: yes\nTouches: a.py, b.py, ./a.py, c.py, d.py\n",
        issue_body=editable,
    )
    bare = _brief_ticket(type_line="", ticket_lines="", issue_body=editable)

    assert _ticket_facts(full) == TicketFacts(
        repo="owner/repo",
        ticket="42",
        risk="low",
        plan_first=True,
        touches=("a.py", "b.py", "c.py", "d.py"),
        ticket_type="perf-issue",
    )
    assert _ticket_facts(bare) == TicketFacts(
        repo="owner/repo", ticket="42", risk="low", plan_first=False, touches=(), ticket_type=None
    )
    assert _ticket_facts(replace(full, brief_comment=None)) == TicketFacts(
        repo="owner/repo", ticket="42", risk="low", plan_first=False, touches=(), ticket_type=None
    )


def _queued_build_detail(path: Path, go_body: str) -> dict:
    path.mkdir()
    dispatcher, queue = setup(path)
    dispatcher.process(ticket(comment("go-1", go_body, author="grok-login")))
    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    return json.loads(build.request.detail)


def test_a_legacy_pair_repo_queues_the_same_detail_with_shares_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    today = _queued_build_detail(tmp_path / "today", _go())
    _shares(monkeypatch, build=1.0, review=1.0)

    shared = _queued_build_detail(tmp_path / "shared", _go())

    assert shared == today
    assert "routing" not in shared
    assert guard_reads == []


def _outcome(queue: SQLiteJobQueue, comment_id: str) -> str:
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT outcome FROM handled_comments WHERE comment_id = ?", (comment_id,)
        ).fetchone()
    return str(row["outcome"])


def _ready_comment() -> object:
    return comment(
        "ready-1",
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={HEAD} -->\nReady.\n",
        author="claude-login",
        created_at=2,
    )


def _outside(*comments: object) -> object:
    return replace(
        ticket(*comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED),
        ready_starts_review=True,
    )


@pytest.mark.parametrize("build_share", [0.0, 0.25, 1.0])
def test_a_ticket_built_outside_the_queue_starts_review_on_its_builders_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts], build_share: float
) -> None:
    _shares(monkeypatch, build=build_share, review=0.0)
    dispatcher, queue = setup(tmp_path)

    dispatcher.process(_outside(_ready_comment()))

    assert _outcome(queue, "ready-1") == "queued-review"
    routing = _routing(queue, "review")
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert "build" not in routing.get("sample", {})


def test_a_route_stored_on_a_review_is_replayed_by_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0)
    dispatcher, queue = setup(tmp_path)
    ready = _ready_comment()
    dispatcher.refused_harnesses = frozenset({"gemini"})
    dispatcher.process(_outside(ready))
    review = _routing(queue, "review")
    assert review["reviewer"] == "codex"
    assert review["sample"]["review"]["skipped_reason"] == "refused"
    job = queue.claim("codex")
    assert job is not None
    queue.finish(job.id, owner="codex", handoff_comment_id="verdict-1")
    reads = len(guard_reads)

    dispatcher.refused_harnesses = frozenset()
    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer "
        f"round=1/3 head={HEAD} verdict=REVISE risk=high -->\nRevise.\n",
        author="codex-login",
        created_at=3,
    )
    dispatcher.process(_outside(ready, verdict))

    fix = _routing(queue, "fix")
    assert (fix["builder"], fix["reviewer"]) == ("claude", "codex")
    assert fix["sample"] == review["sample"]
    assert len(guard_reads) == reads


def test_a_factory_md_slots_pool_takes_no_draw_and_leaves_the_review_chance_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=0.5, review=0.25)
    pinned = replace(
        factory(),
        routing=FactoryRouting(budget="medium", slots={"build": (("claude", "claude-opus-5-5", "medium"),)}),
    )
    dispatcher, queue = setup(tmp_path)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=pinned))

    routing = _routing(queue, "build")
    assert routing["builder"] == "claude"
    assert "build" not in routing["sample"]
    assert routing["sample"]["review"]["chance"] == 0.25


@pytest.mark.parametrize(
    ("ci", "job", "action"), [("success", "codex", "review"), ("failure", "claude", "fix")]
)
def test_a_ready_on_a_newer_head_keeps_the_outside_queue_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci: str, job: str, action: str
) -> None:
    _shares(monkeypatch, build=1.0, review=0.0)
    dispatcher, queue = setup(tmp_path)
    ready = _ready_comment()
    newer = replace(
        ticket(ready, head=HEAD, ci={HEAD: CIResult(ci)}, factory_config=ROUTED),
        ready_starts_review=True,
    )
    track(queue)
    dispatcher._fresh_reader = lambda ref: newer
    stale = replace(newer, current_head="b" * 40, ci={})

    dispatcher.process(stale)

    assert _outcome(queue, "ready-1") == f"queued-{'review' if ci == 'success' else 'ci-fix'}"
    routing = _routing(queue, action)
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert "build" not in routing.get("sample", {})
    assert queue.claim(job) is not None


def _two_accounts(harness: str) -> MachinesConfig:
    return MachinesConfig(
        devices=(replace(BOX, accounts={harness: f"{harness}-a"}),),
        accounts=(Account(f"{harness}-a", harness), Account(f"{harness}-b", harness, signed_in_on=frozenset({"box"}))),
    )


def _far_from_the_pin(harness: str) -> MachinesConfig:
    return MachinesConfig(
        devices=(
            Device("box", 4, {h: bot for h, bot in BOX.harnesses.items() if h != harness}, local=True),
            Device("far", 4, {harness: f"{harness}-bot"}),
        )
    )


def _read_usage(queue: SQLiteJobQueue, harness: str, account: str, used: float) -> None:
    with queue.connect() as connection:
        connection.execute(usage_readings.ACCOUNT_READINGS_DDL)
        for window in usage_readings.WINDOWS:
            connection.execute(
                usage_readings.ACCOUNT_READINGS_UPSERT,
                (account, "box", window, harness, f"{harness}-bot", used, int(NOW) + 3600, NOW - 60, "probe", 0, NOW - 60,
                 None, None),
            )


def _limit(queue: SQLiteJobQueue, harness: str, account: str) -> None:
    with queue.connect() as connection:
        connection.execute(lane_limit.ACCOUNT_DDL)
        connection.execute(
            f"INSERT INTO {lane_limit.ACCOUNT_TABLE}"
            " (account, harness, bot, recipient, limited_at, until, source, job_id)"
            " VALUES (?, ?, ?, ?, ?, ?, 'event', 'job-limited')",
            (account, harness, f"{harness}-bot", harness, NOW - 60, int(NOW) + 3600),
        )


def _lane_limit(queue: SQLiteJobQueue, harness: str) -> None:
    with queue.connect() as connection:
        connection.execute(lane_limit.DDL)
        connection.execute(
            f"INSERT INTO {lane_limit.TABLE} (recipient, harness, bot, limited_at, until, source, job_id)"
            " VALUES (?, ?, ?, ?, ?, 'event', 'job-limited')",
            (harness, harness, f"{harness}-bot", NOW - 60, int(NOW) + 3600),
        )


def _sign_in_hold(queue: SQLiteJobQueue, harness: str = "gemini") -> None:
    with queue.connect() as connection:
        account_doctor.hold(connection, f"{harness}-default", "box", "runtime", "not logged in", NOW - 60)


def _sign_out_lock(queue: SQLiteJobQueue, harness: str) -> None:
    with queue.connect() as connection:
        assert account_doctor.reserve_pair(connection, f"{harness}-default", "box", "signout-1", NOW - 60)


def _job(
    queue: SQLiteJobQueue,
    harness: str,
    ticket_id: str,
    action: str,
    *,
    repo: str = "owner/repo",
    state: str = "queued",
) -> None:
    job = queue.enqueue(
        JobRequest(repo, ticket_id, action, harness, f"go-{ticket_id}-{action}", 5400),
        dedupe_key=f"{harness}:{repo}#{ticket_id}:{action}",
    )
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job.id))


def _builds_in_flight(queue: SQLiteJobQueue, harness: str) -> None:
    _job(queue, harness, "7", "plan")
    _job(queue, harness, "7", "build", state="running")
    _job(queue, harness, "8", "fix", state="running")
    _job(queue, harness, "9", "review")
    _job(queue, harness, "10", "build", state="done")


def _at_one_job(harness: str) -> MachinesConfig:
    return replace(ONE_GEMINI_DEVICE, accounts=(Account(f"{harness}-default", harness, max_jobs=1),))


def _review_at_max_jobs(queue: SQLiteJobQueue, harness: str) -> None:
    _job(queue, harness, "9", "review")
    assert DevicePool(queue, _at_one_job(harness)).claim(harness) is not None
    _read_usage(queue, harness, f"{harness}-default", 0.9)


def _five_and_seven_day(headroom: float) -> tuple[HeadroomReading, ...]:
    return tuple(HeadroomReading(window, headroom, NOW - 60) for window in usage_readings.WINDOWS)


def _no_seed(queue: SQLiteJobQueue) -> None:
    return None


@dataclass(frozen=True)
class Seed:
    name: str
    facts: GuardFacts
    skipped_reason: str | None
    write: Callable[[SQLiteJobQueue], None] = _no_seed
    config: MachinesConfig = ONE_GEMINI_DEVICE
    projects: tuple[Project, ...] = ()
    refused: frozenset[str] = frozenset()
    harness: str = "gemini"


def seeds(harness: str) -> tuple[Seed, ...]:
    default = f"{harness}-default"
    return tuple(
        replace(seed, harness=harness)
        for seed in (
            Seed("open", GuardFacts(), None),
            Seed("refused", GuardFacts(refused=True), "refused", refused=frozenset({harness})),
            Seed("sign-in-hold", GuardFacts(signed_out=True), "signed-out", lambda q: _sign_in_hold(q, harness)),
            Seed("sign-out-lock", GuardFacts(signed_out=True), "signed-out", lambda q: _sign_out_lock(q, harness)),
            Seed(
                "outside-the-pins",
                GuardFacts(signed_out=True),
                "signed-out",
                config=_far_from_the_pin(harness),
                projects=(Project("owner/repo", devices=frozenset({"box"})),),
            ),
            Seed("usage-limit", GuardFacts(usage_held=True), "usage-held", lambda q: _limit(q, harness, default)),
            Seed("lane-wide-limit", GuardFacts(usage_held=True), "usage-held", lambda q: _lane_limit(q, harness)),
            Seed(
                "headroom-floor",
                GuardFacts(usage_held=True),
                "usage-held",
                lambda q: _read_usage(q, harness, default, 0.97),
            ),
            Seed(
                "paused",
                GuardFacts(usage_held=True),
                "usage-held",
                config=replace(ONE_GEMINI_DEVICE, accounts=(Account(default, harness, paused=True),)),
            ),
            Seed(
                "low-headroom",
                GuardFacts(readings=_five_and_seven_day(0.1)),
                "low-headroom",
                lambda q: _read_usage(q, harness, default, 0.9),
            ),
            Seed(
                "low-headroom-at-max-jobs",
                GuardFacts(readings=_five_and_seven_day(0.1)),
                "low-headroom",
                lambda q: _review_at_max_jobs(q, harness),
                config=_at_one_job(harness),
            ),
            Seed(
                "builds-in-flight",
                GuardFacts(builds_in_flight=2),
                "builds-in-flight",
                lambda q: _builds_in_flight(q, harness),
            ),
            Seed(
                "one-of-two-accounts-held",
                GuardFacts(readings=_five_and_seven_day(0.7)),
                None,
                lambda q: (_limit(q, harness, f"{harness}-a"), _read_usage(q, harness, f"{harness}-b", 0.3)),
                config=_two_accounts(harness),
            ),
            Seed(
                "most-headroom-of-two-accounts",
                GuardFacts(readings=_five_and_seven_day(0.2)),
                None,
                lambda q: (
                    _read_usage(q, harness, f"{harness}-a", 0.8),
                    _read_usage(q, harness, f"{harness}-b", 0.86),
                ),
                config=_two_accounts(harness),
            ),
        )
    )


SEEDS = seeds("gemini")
READER_SEEDS = seeds("gemini") + seeds("claude")


def _seeded(tmp_path: Path, seed: Seed) -> tuple[Dispatcher, SQLiteJobQueue]:
    dispatcher, queue = setup(tmp_path, seed.config, seed.projects)
    dispatcher.refused_harnesses = seed.refused
    seed.write(queue)
    return dispatcher, queue


@pytest.mark.parametrize("seed", READER_SEEDS, ids=[f"{seed.harness}-{seed.name}" for seed in READER_SEEDS])
def test_the_reader_reads_each_guard_fact_from_the_database_and_config(tmp_path: Path, seed: Seed) -> None:
    dispatcher, _ = _seeded(tmp_path, seed)

    reader = dispatcher._guards(ticket(factory_config=ROUTED))

    assert reader is not None
    assert reader(seed.harness) == seed.facts


@pytest.mark.parametrize("seed", SEEDS, ids=[seed.name for seed in SEEDS])
def test_a_go_whose_build_draw_would_pick_gemini_records_the_seeded_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts], seed: Seed
) -> None:
    _shares(monkeypatch, build=1.0, review=0.0)
    dispatcher, queue = _seeded(tmp_path, seed)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    assert guard_reads == [seed.facts]
    with queue.connect() as connection:
        (detail,) = connection.execute(
            "SELECT detail FROM jobs WHERE ticket_id = '42' AND action = 'build'"
        ).fetchone()
    routing = json.loads(detail)["routing"]
    build = routing["sample"]["build"]
    assert build["skipped_reason"] == seed.skipped_reason
    assert build["picked"] is (seed.skipped_reason is None)
    expected = ("gemini", "codex") if seed.skipped_reason is None else ("claude", "codex")
    assert (routing["builder"], routing["reviewer"]) == expected


@pytest.mark.parametrize("harness", ["gemini", "claude"])
def test_builds_in_flight_leave_out_this_tickets_own_jobs(tmp_path: Path, harness: str) -> None:
    dispatcher, queue = setup(tmp_path)
    _job(queue, harness, "42", "build")
    _job(queue, harness, "42", "plan", repo="other/repo")

    reader = dispatcher._guards(ticket(factory_config=ROUTED))

    assert reader is not None and reader(harness) == GuardFacts(builds_in_flight=1)


def test_a_dispatcher_with_no_machines_config_makes_no_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=1.0, review=1.0)
    dispatcher, queue = unconfigured_setup(tmp_path)

    assert dispatcher._guards(ticket(factory_config=ROUTED)) is None
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    routing = _routing(queue, "build")
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert "sample" not in routing
    assert guard_reads == []


def _clear_sign_in_holds(queue: SQLiteJobQueue) -> None:
    with queue.connect() as connection:
        connection.execute(f"DELETE FROM {account_doctor.HOLDS}")


@pytest.fixture
def routed_samples(monkeypatch: pytest.MonkeyPatch) -> list[Sample | None]:
    samples: list[Sample | None] = []
    real = Dispatcher._routed

    def spied(self: Dispatcher, ticket: object) -> object:
        routed = real(self, ticket)
        samples.append(None if routed.router_picks is None else routed.router_picks.sample)
        return routed

    monkeypatch.setattr(Dispatcher, "_routed", spied)
    return samples


def test_the_draw_routed_makes_on_the_go_poll_is_stored_once_and_replayed_after_a_sign_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guard_reads: list[GuardFacts],
    routed_samples: list[Sample | None],
) -> None:
    _shares(monkeypatch, build=1.0, review=0.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    _sign_in_hold(queue)

    dispatcher.process(ticket(factory_config=ROUTED))

    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0

    _clear_sign_in_holds(queue)
    del routed_samples[:]
    dispatcher.process(ticket(go, factory_config=ROUTED))

    stored = _routing(queue, "build")
    drawn = [sample_json(sample) for sample in routed_samples if sample is not None]
    assert drawn and all(sample == stored["sample"] for sample in drawn)
    assert stored["builder"] == "gemini" and stored["sample"]["build"]["picked"] is True
    assert guard_reads[-1] == GuardFacts()

    _sign_in_hold(queue)
    reads = len(guard_reads)
    del routed_samples[:]
    dispatcher.process(ticket(go, factory_config=ROUTED))

    assert len(guard_reads) == reads
    assert routed_samples and all(sample_json(sample) == stored["sample"] for sample in routed_samples)
    assert _routing(queue, "build") == stored


def _handoff(
    comment_id: str, kind: str, bot: str, role: str, created_at: int, fields: str = "", body: str = ""
) -> object:
    return comment(
        comment_id,
        f"<!-- orch:v1 kind={kind} from={bot}-bot role={role} {fields}-->\n{body}{kind}.\n",
        author=f"{bot}-login",
        created_at=created_at,
    )


def _claimed(queue: SQLiteJobQueue, recipient: str, action: str, handoff: str) -> tuple[dict, dict]:
    job = queue.claim(recipient)
    assert job is not None and job.request.action == action
    queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)
    printed = json.loads(format_job(job))
    return json.loads(job.request.detail)["routing"], json.loads(printed["detail"])["routing"]


@pytest.mark.parametrize(
    ("build", "review", "builder", "reviewer"),
    [(1.0, 0.0, "gemini", "codex"), (0.0, 1.0, "claude", "gemini")],
    ids=["gemini-builder", "gemini-reviewer"],
)
def test_the_drawn_sample_is_stored_on_the_build_and_review_and_printed_by_orch_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guard_reads: list[GuardFacts],
    build: float,
    review: float,
    builder: str,
    reviewer: str,
) -> None:
    _shares(monkeypatch, build=build, review=review)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))

    stored_build, printed_build = _claimed(queue, builder, "build", "ready-1")
    ready = _handoff("ready-1", "ready", builder, "builder", 2, f"head={HEAD} ")
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))
    stored_review, printed_review = _claimed(queue, reviewer, "review", "verdict-1")

    sample = stored_build["sample"]
    drawn = "build" if builder == "gemini" else "review"
    assert sample[drawn]["harness"] == "gemini" and sample[drawn]["picked"] is True
    assert (stored_build["builder"], stored_build["reviewer"]) == (builder, reviewer)
    assert printed_build["sample"] == stored_review["sample"] == printed_review["sample"] == sample


def test_a_gemini_drawn_build_keeps_its_plan_and_fix_on_gemini_with_another_family_reviewing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_reads: list[GuardFacts]
) -> None:
    _shares(monkeypatch, build=1.0, review=0.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(state="planning"), author="grok-login")
    plan = _handoff("plan-1", "plan", "gemini", "builder", 2, "round=1/2 ac=met ", "Estimate: 40\n")
    ready = _handoff("ready-1", "ready", "gemini", "builder", 3, f"head={HEAD} ")
    verdict = _handoff(
        "verdict-1", "verdict", "codex", "reviewer", 4, f"round=1/3 head={HEAD} verdict=REVISE risk=high "
    )

    def poll(*comments: object) -> None:
        dispatcher.process(ticket(go, *comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    poll()
    planned, _ = _claimed(queue, "gemini", "plan", "plan-1")
    poll(plan)
    built, _ = _claimed(queue, "gemini", "build", "ready-1")
    poll(plan, ready)
    reviewed, _ = _claimed(queue, "codex", "review", "verdict-1")
    poll(plan, ready, verdict)
    fixed, _ = _claimed(queue, "gemini", "fix", "fix-1")

    assert [r["builder"] for r in (planned, built, fixed)] == ["gemini"] * 3
    assert planned["planner"] == "gemini"
    assert reviewed["reviewer"] in {"claude", "codex"}
    assert planned["sample"]["build"]["picked"] is True
    assert built["sample"] == reviewed["sample"] == fixed["sample"] == planned["sample"]


def test_a_fresh_draw_stores_the_gemini_model_of_each_roles_pool(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    sample = _routing(queue, "build")["sample"]
    for role in ("build", "review"):
        model = next(c.model for c in central_pool(central_routing(), role) if c.harness == "gemini")
        assert (sample[role]["model"], sample[role]["shares_version"], sample[role]["off"]) == (model, "defaults", [])


def _build_routing(queue: SQLiteJobQueue, ticket_id: str) -> dict:
    with queue.connect() as connection:
        (detail,) = connection.execute(
            "SELECT detail FROM jobs WHERE ticket_id = ? AND action = 'build'", (ticket_id,)
        ).fetchone()
    return json.loads(detail)["routing"]


def test_the_shipped_table_reads_only_gemini_guard_facts(
    tmp_path: Path, guard_harnesses: list[str]
) -> None:
    dispatcher, queue = setup(tmp_path)
    ids = [str(number) for number in range(42, 50)]

    for ticket_id in ids:
        go = comment(f"go-{ticket_id}", _go(), author="grok-login")
        dispatcher.process(ticket(go, factory_config=ROUTED, ticket_id=ticket_id))

    picked = {_build_routing(queue, ticket_id)["sample"]["build"]["picked"] for ticket_id in ids}
    assert False in picked
    assert guard_harnesses and set(guard_harnesses) == {"gemini"}


def _build_shares(monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...]) -> None:
    table = replace(central_routing(), shares={h: HarnessShares(build=1.0, review=0.0) for h in order})
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: table)


_HARD_SKIPS = {
    "refused": lambda dispatcher, queue, harness: setattr(dispatcher, "refused_harnesses", frozenset({harness})),
    "signed-out": lambda dispatcher, queue, harness: _sign_in_hold(queue, harness),
    "usage-held": lambda dispatcher, queue, harness: _limit(queue, harness, f"{harness}-default"),
}


@pytest.mark.parametrize("reason", sorted(_HARD_SKIPS))
@pytest.mark.parametrize(("drawn", "builder"), [("claude", "codex"), ("codex", "claude")])
def test_a_drawn_non_gemini_builder_skipped_by_a_guard_routes_to_another_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drawn: str, builder: str, reason: str
) -> None:
    _build_shares(monkeypatch, (drawn, builder))
    dispatcher, queue = setup(tmp_path)
    _HARD_SKIPS[reason](dispatcher, queue, drawn)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    routing = _routing(queue, "build")
    build = routing["sample"]["build"]
    assert (build["harness"], build["skipped_reason"], build["picked"]) == (drawn, reason, False)
    assert routing["builder"] == builder
    assert family_for(routing["reviewer"], None)[0] != family_for(builder, None)[0]


@pytest.mark.parametrize(("drawn", "other"), [("claude", "codex"), ("codex", "claude")])
def test_a_healthy_signed_in_claude_or_codex_draw_is_picked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drawn: str, other: str
) -> None:
    _build_shares(monkeypatch, (drawn, other))
    dispatcher, queue = setup(tmp_path)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    routing = _routing(queue, "build")
    build = routing["sample"]["build"]
    assert (build["harness"], build["skipped_reason"], build["picked"]) == (drawn, None, True)
    assert routing["builder"] == drawn


def _skipped(role: str, harness: str, reason: str) -> Draw:
    return replace(_draw(role, picked=False), harness=harness, skipped_reason=reason)


def test_a_fresh_review_draw_on_a_usage_held_gemini_still_falls_back_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0)
    dispatcher, queue = setup(tmp_path)
    dispatcher.refused_harnesses = frozenset({"codex", "cursor"})
    _limit(queue, "gemini", "gemini-default")

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    routing = _routing(queue, "build")
    assert routing["sample"]["review"]["skipped_reason"] == "usage-held"
    assert (routing["builder"], routing["reviewer"]) == ("claude", "gemini")
    with queue.connect() as connection:
        assert connection.execute("SELECT stuck FROM ticket_state").fetchone()[0] == 0


@pytest.mark.parametrize("reason", ["signed-out", "usage-held"])
def test_a_replayed_transient_review_skip_keeps_its_harness_as_the_re_pick_fallback(
    tmp_path: Path, guard_reads: list[GuardFacts], reason: str
) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.refused_harnesses = frozenset({"codex", "cursor"})
    sample = Sample(build=_draw("build", picked=False), review=_skipped("review", "gemini", reason))
    _seed_route(
        queue,
        {"builder": "claude", "builder_model": "claude-opus-5-5", "reviewer": "codex", "sample": sample_json(sample)},
    )
    go = comment("go-1", _go(), author="grok-login")

    routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
    again = _route_go(routed, {"kind": "go", "state": "building"}, dispatcher.refused_harnesses)

    assert routed.factory.reviewer_harness == "gemini"
    assert again is not None and again.factory.reviewer_harness == "gemini"
    assert guard_reads == []


@pytest.mark.parametrize("reason", ["refused", "signed-out", "usage-held"])
def test_an_unnamed_go_replay_under_a_factory_md_build_pin_ignores_the_stored_skip(
    tmp_path: Path, reason: str
) -> None:
    pinned = replace(factory(), routing=FactoryRouting(budget="medium", slots={"build": (("claude", None, None),)}))
    dispatcher, queue = setup(tmp_path)
    sample = Sample(build=_skipped("build", "claude", reason), review=None)
    _seed_route(
        queue,
        {"builder": "claude", "builder_model": "claude-opus-5-5", "reviewer": "codex", "sample": sample_json(sample)},
    )
    go = comment("go-1", _go(), author="grok-login")

    routed = dispatcher._routed(ticket(go, factory_config=pinned))
    again = _route_go(routed, {"kind": "go", "state": "building"})

    assert again is not None and again.factory.builder_harness == "claude"


_APPROVER = "alice"


def _change(tmp_path: Path, action: str, expect: int | None, value: object = None) -> int | None:
    outcome = routing_settings.change(
        tmp_path / "d.db",
        central_routing(),
        request_id=f"{action}-{expect}-{json.dumps(value, sort_keys=True)}",
        actor=_APPROVER,
        approver=_APPROVER,
        action=action,
        expect=expect,
        value=value,
        now=NOW,
    )
    assert (outcome.result, outcome.error) == ("applied", None)
    return outcome.new


def _override(**blocks: dict) -> dict:
    return {harness: {"difficulty": "any", **block} for harness, block in blocks.items()}


_CODEX_BUILDS = _override(codex={"build": 100}, claude={"review": 100})


@pytest.fixture
def live_reads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    reads: list[object] = []
    real = routing_settings.live_table

    def counted(connection: object, config: object) -> object:
        reads.append(real(connection, config))
        return reads[-1]

    monkeypatch.setattr(routing_settings, "live_table", counted)
    return reads


def _new_ticket(dispatcher: Dispatcher, queue: SQLiteJobQueue, ticket_id: str, config=ROUTED) -> dict:
    go = comment(f"go-{ticket_id}", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config, ticket_id=ticket_id))
    return _build_routing(queue, ticket_id)


def test_a_save_routes_the_next_new_ticket_and_a_reset_restores_the_defaults(
    tmp_path: Path, guard_harnesses: list[str], live_reads: list[object]
) -> None:
    dispatcher, queue = setup(tmp_path)

    version = _change(tmp_path, "save", None, _CODEX_BUILDS)
    saved = _new_ticket(dispatcher, queue, "42")

    assert (saved["builder"], saved["reviewer"]) == ("codex", "claude")
    build, review = saved["sample"]["build"], saved["sample"]["review"]
    assert (build["harness"], build["picked"], build["share"], build["shares_version"]) == ("codex", True, 1.0, version)
    assert (review["harness"], review["picked"], review["shares_version"]) == ("claude", True, version)
    assert build["off"] == ["claude", "cursor", "gemini"] and review["off"] == ["codex", "cursor", "gemini"]
    assert set(guard_harnesses) == {"codex", "claude"}
    reads = len(live_reads)
    assert reads >= 1

    assert _change(tmp_path, "reset", version) is None
    reset = _new_ticket(dispatcher, queue, "43")

    assert len(live_reads) > reads
    for role in ("build", "review"):
        drawn = reset["sample"][role]
        assert (drawn["harness"], drawn["shares_version"], drawn["off"]) == ("gemini", "defaults", [])
        assert {"seed", "draw", "share", "skipped_reason"} <= drawn.keys()
        assert drawn["seed"] == f"owner/repo#43:{role}"
    assert _build_routing(queue, "42") == saved


def _central_without(role: str, harness: str):
    config = central_routing()
    roles = {
        slot: tuple(c for c in pool if c.harness != harness) if slot.split(":")[0] == role else pool
        for slot, pool in config.roles.items()
    }
    return replace(config, roles=roles)


_GEMINI_REVIEWS = _override(claude={"build": 100}, codex={"review": 0}, gemini={"review": 100})


def test_a_reviewer_dropped_from_routing_yml_keeps_its_range_and_the_ticket_takes_the_list_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _GEMINI_REVIEWS)
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("review", "gemini"))

    routing = _new_ticket(dispatcher, queue, "42")

    review = routing["sample"]["review"]
    assert (review["harness"], review["share"], review["chance"], review["picked"]) == ("gemini", 1.0, 1.0, True)
    assert review["model"] is None
    assert routing["reviewer"] == "codex"


def test_a_builder_dropped_from_routing_yml_leaves_the_build_draw_and_the_others_rescale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(codex={"build": 50}, gemini={"build": 50}, claude={"review": 100}))
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("build", "gemini"))

    routing = _new_ticket(dispatcher, queue, "42")

    build = routing["sample"]["build"]
    assert (build["harness"], build["share"], build["chance"], build["picked"]) == ("codex", 0.5, 1.0, True)
    assert routing["builder"] == "codex"


def test_a_builder_drift_leaving_only_zero_shares_draws_nobody_and_takes_the_list_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(codex={"build": 0}, gemini={"build": 100}, claude={"review": 100}))
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("build", "gemini"))

    routing = _new_ticket(dispatcher, queue, "42")

    build = routing["sample"]["build"]
    assert (build["harness"], build["share"], build["chance"], build["picked"]) == ("codex", 0.0, 0.0, False)
    assert build["skipped_reason"] is None
    assert routing["builder"] == "codex"


def test_a_builder_drift_leaving_only_zero_shares_records_the_last_entrys_guard_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    reviews = {"build": 0, "review": 50}
    _change(tmp_path, "save", None, _override(claude=reviews, codex=reviews, gemini={"build": 100}))
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("build", "gemini"))
    _HARD_SKIPS["usage-held"](dispatcher, queue, "codex")

    routing = _new_ticket(dispatcher, queue, "43")

    build = routing["sample"]["build"]
    assert (build["harness"], build["share"], build["chance"], build["picked"]) == ("codex", 0.0, 0.0, False)
    assert build["skipped_reason"] == "usage-held"
    assert routing["builder"] == "claude"


def test_a_builder_drift_leaving_no_build_entry_on_queues_the_ticket_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(gemini={"build": 100}, claude={"review": 100}))
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("build", "gemini"))

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    with queue.connect() as connection:
        jobs = connection.execute("SELECT action, recipient, detail FROM jobs").fetchall()
    assert [(job["action"], job["recipient"]) for job in jobs] == [("stuck", "grok")]
    assert "no eligible candidate for role 'build' (toggled off:" in json.loads(jobs[0]["detail"])["detail"]


def test_a_guard_skipped_build_draw_leaves_every_review_chance_uncorrected(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    minor = {"build": 10, "review": 10}
    _change(tmp_path, "save", None, _override(claude={"build": 80, "review": 80}, codex=minor, gemini=minor))
    _HARD_SKIPS["usage-held"](dispatcher, queue, "claude")

    routing = _new_ticket(dispatcher, queue, "42")

    build = routing["sample"]["build"]
    assert (build["harness"], build["skipped_reason"]) == ("claude", "usage-held")
    assert routing["builder"] == "codex"
    review = routing["sample"]["review"]
    assert (review["harness"], review["share"], review["chance"]) == ("claude", 0.8, 0.8)


def test_a_reset_under_drift_draws_from_the_tracked_defaults_with_nobody_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    version = _change(tmp_path, "save", None, _GEMINI_REVIEWS)
    monkeypatch.setattr(helpers, "central_routing", lambda: _central_without("review", "gemini"))
    assert _change(tmp_path, "reset", version) is None

    routing = _new_ticket(dispatcher, queue, "42")

    for role in ("build", "review"):
        drawn = routing["sample"][role]
        assert (drawn["shares_version"], drawn["off"], drawn["share"]) == ("defaults", [], 0.5)


def test_a_routed_ticket_keeps_its_stored_route_and_sample_after_a_save(
    tmp_path: Path, guard_reads: list[GuardFacts], live_reads: list[object]
) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    ready = _handoff("ready-1", "ready", "gemini", "builder", 3, f"head={HEAD} ")
    verdict = _handoff(
        "verdict-1", "verdict", "codex", "reviewer", 4, f"round=1/3 head={HEAD} verdict=REVISE risk=high "
    )
    unnamed = comment("go-2", _go(), author="grok-login", created_at=5)

    def poll(*comments: object) -> None:
        dispatcher.process(ticket(go, *comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    poll()
    stored = _routing(queue, "build")
    assert (stored["builder"], stored["sample"]["build"]["shares_version"]) == ("gemini", "defaults")
    _change(tmp_path, "save", None, _CODEX_BUILDS)
    del live_reads[:]
    guards = len(guard_reads)

    poll()
    assert _routing(queue, "build") == stored
    routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
    assert routed.router_picks is not None and sample_json(routed.router_picks.sample) == stored["sample"]
    again = _route_go(routed, {"kind": "go", "state": "building"})
    assert again is not None and again.router_picks is not None
    assert (again.factory.builder_harness, again.factory.reviewer_harness) == (stored["builder"], stored["reviewer"])
    assert sample_json(again.router_picks.sample) == stored["sample"]
    poll(unnamed)
    built, _ = _claimed(queue, "gemini", "build", "ready-1")
    poll(unnamed, ready)
    reviewed, _ = _claimed(queue, stored["reviewer"], "review", "verdict-1")
    poll(unnamed, ready, verdict)
    fixed, _ = _claimed(queue, "gemini", "fix", "fix-1")

    for routing in (built, reviewed, fixed):
        assert (routing["builder"], routing["reviewer"]) == (stored["builder"], stored["reviewer"])
        assert {k: v for k, v in routing["sample"].items() if k != "fix"} == stored["sample"]
    assert "fix" not in built["sample"] and "fix" not in reviewed["sample"]
    fix = fixed["sample"]["fix"]
    assert (fix["shares_version"], fix["off"], fix["share"]) == ("defaults", [], 0.5)
    assert live_reads == []
    assert len(guard_reads) == guards + 1  # only the fix draw, which reads gemini's facts once


@pytest.mark.parametrize("reason", sorted(_HARD_SKIPS))
@pytest.mark.parametrize(
    ("drawn", "builder", "override"),
    [
        ("claude", "codex", _override(claude={"build": 100}, codex={"build": 0, "review": 50}, gemini={"review": 50})),
        ("codex", "claude", _override(codex={"build": 100}, claude={"build": 0, "review": 50}, gemini={"review": 50})),
        ("gemini", "claude", _override(gemini={"build": 100}, claude={"build": 0}, codex={"review": 100})),
    ],
    ids=["claude", "codex", "gemini"],
)
def test_a_saved_build_share_on_a_guarded_harness_records_the_skip(
    tmp_path: Path, drawn: str, builder: str, override: dict, reason: str
) -> None:
    dispatcher, queue = setup(tmp_path)
    version = _change(tmp_path, "save", None, override)
    _HARD_SKIPS[reason](dispatcher, queue, drawn)

    routing = _new_ticket(dispatcher, queue, "42")

    build = routing["sample"]["build"]
    assert (build["harness"], build["skipped_reason"], build["picked"]) == (drawn, reason, False)
    assert build["shares_version"] == version
    assert routing["builder"] == builder
    assert family_for(routing["reviewer"], None)[0] != family_for(builder, None)[0]


_GEMINI_PINNED = replace(
    factory(), routing=FactoryRouting(budget="medium", slots={"build": (("gemini", "gemini-4-neon", None),)})
)


def test_a_saved_gemini_review_share_loses_to_the_cross_family_rule_on_a_gemini_build(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    version = _change(
        tmp_path, "save", None, _override(claude={"build": 100}, gemini={"review": 100}, codex={"review": 0})
    )

    routing = _new_ticket(dispatcher, queue, "42", _GEMINI_PINNED)

    review = routing["sample"]["review"]
    assert (review["harness"], review["skipped_reason"], review["picked"]) == ("gemini", "same-family", False)
    assert review["shares_version"] == version
    assert routing["builder"] == "gemini" and routing["reviewer"] == "codex"


def test_a_save_leaving_only_the_builders_family_on_for_review_fails_closed(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(claude={"build": 100}, gemini={"review": 100}))

    with pytest.raises(RouteError) as raised:
        dispatcher._fresh_route(ticket(factory_config=_GEMINI_PINNED), None)

    assert isinstance(raised.value.__cause__, RoutingError)
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=_GEMINI_PINNED))
    with queue.connect() as connection:
        jobs = connection.execute("SELECT action, recipient, detail FROM jobs").fetchall()
    assert [(job["action"], job["recipient"]) for job in jobs] == [("stuck", "grok")]
    assert "no eligible candidate for role 'review'" in json.loads(jobs[0]["detail"])["detail"]


def test_a_legacy_pair_repo_reads_no_override_and_queues_todays_detail(
    tmp_path: Path, live_reads: list[object]
) -> None:
    today = _queued_build_detail(tmp_path / "today", _go())
    shared = tmp_path / "shared"
    shared.mkdir()
    dispatcher, queue = setup(shared)
    _change(shared, "save", None, _CODEX_BUILDS)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login")))

    build = queue.claim("claude")
    assert build is not None and json.loads(build.request.detail) == today
    assert "routing" not in today
    assert live_reads == []


def _jobs(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        rows = connection.execute("SELECT action, recipient FROM jobs ORDER BY created_at, rowid").fetchall()
    return [(row["action"], row["recipient"]) for row in rows]


def _without_codex(entry: tuple) -> tuple:
    return tuple(candidate for candidate in entry if candidate.harness != "codex")


def _tracked_build_pool_edited() -> tuple[object, object]:
    central = central_routing()
    return replace(central, roles={**central.roles, "build": _without_codex(central.roles["build"])}), ROUTED


def _small_build_pool_lacks_codex() -> tuple[object, object]:
    central = central_routing()
    small = central.budget_overrides["small"]
    edited = {**central.budget_overrides, "small": {**small, "build": _without_codex(small["build"])}}
    return replace(central, budget_overrides=edited), replace(factory(), routing=FactoryRouting(budget="small"))


@pytest.mark.parametrize("edited", [_tracked_build_pool_edited, _small_build_pool_lacks_codex])
def test_a_build_pool_with_no_harness_left_on_by_a_save_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: Callable[[], tuple[object, object]]
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(codex={"build": 100}, gemini={"review": 100}))
    config, factory_config = edited()
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: config)

    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=factory_config))

    assert _jobs(queue) == [("stuck", "grok")]


def test_an_outside_ready_starts_review_when_the_saved_build_pool_has_no_eligible_builder(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(gemini={"build": 100}, codex={"review": 100}))
    dispatcher.refused_harnesses = frozenset({"gemini"})

    dispatcher.process(_outside(_ready_comment()))

    assert _jobs(queue) == [("review", "codex")]
    assert _outcome(queue, "ready-1") == "queued-review"


def test_an_outside_ready_with_no_cross_family_reviewer_left_on_goes_stuck(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _CODEX_BUILDS)

    dispatcher.process(_outside(_ready_comment()))

    with queue.connect() as connection:
        jobs = connection.execute("SELECT action, recipient, detail FROM jobs").fetchall()
    assert [(job["action"], job["recipient"]) for job in jobs] == [("stuck", "grok")]
    assert "no eligible candidate for role 'review'" in json.loads(jobs[0]["detail"])["detail"]


@pytest.mark.parametrize(("named", "harness"), [("builder", "claude"), ("reviewer", "gemini")])
def test_a_named_go_reads_no_override_and_takes_no_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_reads: list[object], named: str, harness: str
) -> None:
    draws: list[object] = []
    real = helpers.draw
    monkeypatch.setattr(helpers, "draw", lambda *args, **kwargs: draws.append(args) or real(*args, **kwargs))
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _CODEX_BUILDS)

    dispatcher.process(
        ticket(comment("go-1", _go(f"{named}={harness} "), author="grok-login"), factory_config=ROUTED)
    )

    assert _routing(queue, "build")[named] == harness
    assert (live_reads, draws) == ([], [])


@pytest.mark.parametrize("reset", [False, True])
def test_an_unnamed_go_before_a_named_go_draws_from_the_live_shares(tmp_path: Path, reset: bool) -> None:
    dispatcher, queue = setup(tmp_path)
    version = _change(tmp_path, "save", None, _override(codex={"build": 100}, gemini={"review": 100}))
    if reset:
        version = _change(tmp_path, "reset", version)
    unnamed = comment("go-1", _go(), author="grok-login", created_at=1)
    named = comment("go-2", _go("builder=claude "), author="grok-login", created_at=2)

    dispatcher.process(ticket(unnamed, named, factory_config=ROUTED))

    with queue.connect() as connection:
        builds = connection.execute("SELECT source_comment_id, recipient, detail FROM jobs WHERE action = 'build'").fetchall()
    assert [(build["source_comment_id"], build["recipient"]) for build in builds] == [
        ("go-1", "gemini" if reset else "codex")
    ]
    sample = json.loads(builds[0]["detail"])["routing"]["sample"]
    assert sample["build"]["shares_version"] == ("defaults" if reset else version)
    assert _outcome(queue, "go-2") == "deduped-build"


# The fix draw (#2605): one draw per ticket, taken when its first fix job is queued.


def _revised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, build: float, review: float, fix: float
) -> tuple[Dispatcher, SQLiteJobQueue, Callable[..., None], object, tuple[object, ...]]:
    """A ticket built and reviewed under the shares, with the REVISE verdict not yet polled."""
    _shares(monkeypatch, build=build, review=review, fix=fix)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    builder, reviewer = ("claude", "gemini") if review else ("claude", "codex")

    def poll(*comments: object) -> None:
        dispatcher.process(ticket(go, *comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    poll()
    ready = _handoff("ready-1", "ready", builder, "builder", 2, f"head={HEAD} ")
    _claimed(queue, builder, "build", "ready-1")
    poll(ready)
    _claimed(queue, reviewer, "review", "verdict-1")
    verdict = _handoff(
        "verdict-1", "verdict", reviewer, "reviewer", 3, f"round=1/3 head={HEAD} verdict=REVISE risk=high "
    )
    return dispatcher, queue, poll, go, (ready, verdict)


def test_a_won_fix_draw_sends_the_fix_to_gemini_and_review_stays_cross_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue, poll, go, (ready, verdict) = _revised(tmp_path, monkeypatch, build=0.0, review=1.0, fix=1.0)
    stored = _build_routing(queue, "42")
    assert (stored["builder"], stored["reviewer"]) == ("claude", "gemini")

    poll(ready, verdict)

    fixed, _ = _claimed(queue, "gemini", "fix", "fix-1")
    assert fixed["builder"] == "gemini"
    assert fixed["reviewer"] in {"claude", "codex"}
    assert "reviewer_model" not in fixed or family_for(fixed["reviewer"], fixed["reviewer_model"])[0] != "google"
    fix = fixed["sample"]["fix"]
    assert (fix["harness"], fix["picked"], fix["seed"], fix["shares_version"]) == ("gemini", True, "owner/repo#42:fix", "defaults")
    assert {role: draw for role, draw in fixed["sample"].items() if role != "fix"} == stored["sample"]
    with queue.connect() as connection:
        (detail,) = connection.execute("SELECT detail FROM jobs WHERE action = 'fix'").fetchone()
    assert json.loads(detail)["reviewer_harness"] == fixed["reviewer"]

    routed = dispatcher._routed(ticket(go, ready, verdict, head=HEAD, factory_config=ROUTED))
    assert (routed.factory.builder_harness, routed.factory.reviewer_harness) == ("gemini", fixed["reviewer"])
    again = _route_go(routed, {"kind": "go", "state": "building"})
    assert again is not None and again.router_picks is not None
    assert again.factory.builder_harness == "gemini"
    assert again.factory.reviewer_harness in {"claude", "codex"}
    assert sample_json(again.router_picks.sample) == fixed["sample"]


def test_a_lost_fix_draw_is_stored_and_the_fix_stays_with_the_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue, poll, go, (ready, verdict) = _revised(tmp_path, monkeypatch, build=0.0, review=0.0, fix=0.001)

    poll(ready, verdict)

    fixed, _ = _claimed(queue, "claude", "fix", "fix-1")
    assert (fixed["builder"], fixed["reviewer"]) == ("claude", "codex")
    fix = fixed["sample"]["fix"]
    assert (fix["harness"], fix["picked"], fix["skipped_reason"]) == ("gemini", False, None)


def test_a_won_fix_draw_with_no_other_family_to_review_is_recorded_as_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helpers, "_review_pick", lambda *args, **kwargs: None)
    dispatcher, queue, poll, go, (ready, verdict) = _revised(tmp_path, monkeypatch, build=0.0, review=1.0, fix=1.0)

    poll(ready, verdict)

    fixed, _ = _claimed(queue, "claude", "fix", "fix-1")
    assert (fixed["builder"], fixed["reviewer"]) == ("claude", "gemini")
    fix = fixed["sample"]["fix"]
    assert (fix["picked"], fix["skipped_reason"]) == (False, "same-family")


def _fix_request(routing: dict | None = None) -> JobRequest:
    detail = {} if routing is None else {"routing": routing}
    return JobRequest(
        repo="owner/repo",
        ticket_id="42",
        action="fix",
        recipient="claude",
        source_comment_id="fix-1",
        timeout_seconds=5400,
        detail=json.dumps(detail),
    )


def test_a_dashboard_save_does_not_change_the_fix_draw(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    plain = dispatcher._routed(ticket(go, factory_config=ROUTED))
    _, request = dispatcher._apply_fix_share(plain, _fix_request())
    base = json.loads(request.detail)["routing"]["sample"]["fix"]

    version = None
    for override in (_CODEX_BUILDS, _override(claude={"build": 100}, codex={"review": 0}, gemini={"review": 100})):
        version = _change(tmp_path, "save", version, override)
        routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
        _, request = dispatcher._apply_fix_share(routed, _fix_request())
        fix = json.loads(request.detail)["routing"]["sample"]["fix"]
        assert (fix["share"], fix["chance"], fix["draw"], fix["shares_version"]) == (
            base["share"],
            base["chance"],
            base["draw"],
            "defaults",
        )
        assert base["share"] == 0.5


def test_a_harness_only_route_stores_the_lost_and_skipped_fix_draws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=0.001)
    dispatcher, queue = setup(tmp_path)
    _seed_route(queue, {"builder": "claude", "reviewer": "codex"})
    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    assert routed.router_picks is None

    _, request = dispatcher._apply_fix_share(routed, _fix_request({"builder": "claude", "reviewer": "codex"}))

    routing = json.loads(request.detail)["routing"]
    assert request.recipient == "claude"
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert routing["sample"]["fix"]["picked"] is False
    assert set(routing) == {"builder", "reviewer", "sample"}

    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    _, won = dispatcher._apply_fix_share(routed, _fix_request({"builder": "claude", "reviewer": "codex"}))
    assert won.recipient == "gemini"
    assert json.loads(won.detail)["routing"]["builder"] == "gemini"


def test_a_fix_draw_is_taken_once_and_replayed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    routed = dispatcher._routed(ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED))

    after, request = dispatcher._apply_fix_share(routed, _fix_request())
    _shares(monkeypatch, build=0.0, review=0.0, fix=0.001)
    same, again = dispatcher._apply_fix_share(after, request)

    assert (same, again) == (after, request)
    assert json.loads(again.detail)["routing"]["sample"]["fix"]["picked"] is True


def test_the_auto_retarget_rebase_fix_takes_the_fix_draw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _shares(monkeypatch, build=0.0, review=1.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    routed = dispatcher._routed(ticket(comment("go-1", _go(), author="grok-login"), head=HEAD, factory_config=ROUTED))
    assert (routed.factory.builder_harness, routed.factory.reviewer_harness) == ("claude", "gemini")
    queued: list[JobRequest] = []

    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        dispatcher._queue_rebase_fix(
            connection, routed, 1, RebaseStep("approved", HEAD, 1, onto_from="b" * 40), "retarget:x", queued.append
        )

    (request,) = queued
    routing = json.loads(request.detail)["routing"]
    assert request.recipient == routing["builder"] == "gemini"
    assert routing["reviewer"] in {"claude", "codex"}
    assert routing["sample"]["fix"]["picked"] is True
    assert json.loads(request.detail)["kind"] == "rebase"


def test_the_queue_clock_gives_each_job_its_own_created_at(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    for number in range(5):
        _seed_route(queue, {"builder": "claude", "reviewer": "codex"}) if number == 0 else queue.enqueue(
            JobRequest(
                repo="owner/repo",
                ticket_id="42",
                action="fix",
                recipient="claude",
                source_comment_id=f"c-{number}",
                timeout_seconds=5400,
                detail="{}",
            ),
            dedupe_key=f"k-{number}",
        )
    with queue.connect() as connection:
        stamps = [row[0] for row in connection.execute("SELECT created_at FROM jobs ORDER BY rowid")]
    assert stamps == sorted(set(stamps))


def test_a_won_fix_draw_picks_the_planner_again_when_the_route_had_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    _seed_route(queue, {"builder": "claude", "reviewer": "codex"})
    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    assert routed.router_picks is None

    after, request = dispatcher._apply_fix_share(routed, _fix_request({"builder": "claude", "reviewer": "codex"}))

    routing = json.loads(request.detail)["routing"]
    gemini = next(c for c in central_pool(central_routing(), "plan") if c.harness == "gemini")
    assert (request.recipient, routing["builder"], routing["planner"]) == ("gemini", "gemini", "gemini")
    assert routing["plan_model"] == gemini.model
    assert after.router_picks is not None and after.router_picks.planner is not None


def test_a_fix_route_reaches_the_polled_ticket_so_a_later_go_in_the_pass_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    routed = dispatcher._routed(ticket(go, factory_config=ROUTED))
    dispatcher._polled[("owner/repo", "42")] = routed

    dispatcher._apply_fix_share(routed, _fix_request())

    polled = dispatcher._polled[("owner/repo", "42")]
    assert polled.router_picks is not None and polled.router_picks.sample is not None
    fix = polled.router_picks.sample.fix
    assert fix is not None and fix.picked is True
    assert polled.factory.builder_harness == "gemini"
    again = _route_go(polled, {"kind": "go", "state": "building"})
    assert again is not None and again.router_picks is not None
    assert again.router_picks.sample is not None and again.router_picks.sample.fix == fix
    assert again.factory.builder_harness == "gemini"
    assert again.factory.reviewer_harness in {"claude", "codex"}


def test_a_lost_fix_draw_on_a_harness_only_route_reaches_the_polled_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=0.001)
    dispatcher, queue = setup(tmp_path)
    _seed_route(queue, {"builder": "claude", "reviewer": "codex"})
    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    dispatcher._polled[("owner/repo", "42")] = routed

    dispatcher._apply_fix_share(routed, _fix_request({"builder": "claude", "reviewer": "codex"}))

    picks = dispatcher._polled[("owner/repo", "42")].router_picks
    assert picks is not None and picks.sample is not None
    assert picks.sample.fix is not None and picks.sample.fix.picked is False


def test_the_auto_retarget_rebase_fix_restores_the_saved_route_before_the_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    lost = replace(_draw("fix", picked=False), skipped_reason="signed-out")
    _seed_route(
        queue,
        {
            "builder": "claude",
            "builder_model": "claude-opus-5-5",
            "reviewer": "codex",
            "reviewer_model": "gpt-6.2-astra",
            "sample": sample_json(Sample(None, None, lost)),
        },
    )
    dispatcher.feeder = SimpleNamespace(
        pending_retarget=lambda *args: object(), set_pending_retarget=lambda *args: None
    )
    row = {"workflow_state": "review", "generation": 1, "review_round": 1}
    monkeypatch.setattr(dispatcher, "_stack_rebase_row", lambda *args: row)
    unrouted = ticket(comment("go-1", _go(), author="grok-login"), head=HEAD, factory_config=ROUTED)
    assert unrouted.factory_md is None and unrouted.router_picks is None

    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        queued = dispatcher._stack_rebase_in_transaction(
            connection, unrouted, RetargetProof("b" * 40, HEAD, ("c" * 40,))
        )
        connection.commit()

    assert queued is not None
    with queue.connect() as connection:
        rows = connection.execute("SELECT recipient, detail FROM jobs WHERE action = 'fix'").fetchall()
    (job,) = rows
    routing = json.loads(job["detail"])["routing"]
    assert job["recipient"] == "claude"
    assert (routing["builder"], routing["reviewer"]) == ("claude", "codex")
    assert routing["sample"]["fix"]["picked"] is False
    assert routing["sample"]["fix"]["skipped_reason"] == "signed-out"
    assert _detail_routing(job["detail"]) is not None


def _later_go_keeps(dispatcher: Dispatcher, key: tuple[str, str], builder: str) -> None:
    """The polled ticket is the one the fix draw routed, and a later unnamed go keeps it."""
    polled = dispatcher._polled[key]
    assert polled.router_picks is not None and polled.router_picks.sample is not None
    fix = polled.router_picks.sample.fix
    assert fix is not None and fix.picked is True
    assert polled.factory.builder_harness == builder
    again = _route_go(polled, {"kind": "go", "state": "building"})
    assert again is not None and again.router_picks is not None
    assert again.router_picks.sample is not None and again.router_picks.sample.fix == fix
    assert again.factory.builder_harness == builder
    assert again.factory.reviewer_harness in {"claude", "codex"}


def test_an_explicit_rebase_fix_leaves_the_drawn_route_in_the_polled_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue, poll, go, (ready, verdict) = _revised(tmp_path, monkeypatch, build=0.0, review=1.0, fix=1.0)
    rebase = _handoff("rebase-1", "rebase", "grok", "orchestrator", 5)

    poll(ready, rebase)

    fixed, _ = _claimed(queue, "gemini", "fix", "fix-1")
    assert fixed["builder"] == "gemini" and fixed["sample"]["fix"]["picked"] is True
    _later_go_keeps(dispatcher, ("owner/repo", "42"), "gemini")


def test_the_auto_retarget_rebase_fix_leaves_the_drawn_route_in_the_polled_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    _claimed(queue, "claude", "build", "ready-1")
    key = ("owner/repo", "42")
    routed = dispatcher._routed(ticket(go, head=HEAD, factory_config=ROUTED))
    assert routed.factory.builder_harness == "claude"
    dispatcher._polled[key] = routed
    dispatcher.feeder = SimpleNamespace(
        stacked_parent_facts=lambda *args: None,
        pending_retarget=lambda *args: RetargetProof("b" * 40, HEAD, ("c" * 40,)),
        set_pending_retarget=lambda *args: None,
    )
    monkeypatch.setattr(
        dispatcher, "_stack_rebase_row", lambda *args: {"workflow_state": "review", "generation": 1, "review_round": 1}
    )

    advanced, held = dispatcher._advance_stack(routed)

    assert held is False
    assert (advanced.factory.builder_harness, advanced.router_picks.sample.fix.picked) == ("gemini", True)
    _later_go_keeps(dispatcher, key, "gemini")


@pytest.mark.parametrize("stale", ["routed", "harness-only"])
def test_any_later_store_of_the_pre_draw_ticket_keeps_the_drawn_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    key = ("owner/repo", "42")
    before = dispatcher._routed(ticket(go, factory_config=ROUTED))
    if stale == "harness-only":
        before = replace(before, router_picks=None)
    dispatcher._polled[key] = before

    dispatcher._apply_fix_share(before, _fix_request())
    dispatcher._polled[key] = before  # what t1, ready, merge-queue and rebase callers do

    _later_go_keeps(dispatcher, key, "gemini")


def test_a_ticket_whose_saved_route_is_invalid_queues_no_retarget_fix_and_keeps_it_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    _seed_route(queue, {"builder": "gemini", "reviewer": "gemini"})
    cleared: list[object] = []
    dispatcher.feeder = SimpleNamespace(
        pending_retarget=lambda *args: object(),
        set_pending_retarget=lambda *args: cleared.append(args),
    )
    monkeypatch.setattr(
        dispatcher, "_stack_rebase_row", lambda *args: {"workflow_state": "review", "generation": 1, "review_round": 1}
    )
    logged: list[str] = []
    dispatcher.log = logged.append
    unrouted = ticket(comment("go-1", _go(), author="grok-login"), head=HEAD, factory_config=ROUTED)

    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        queued = dispatcher._stack_rebase_in_transaction(
            connection, unrouted, RetargetProof("b" * 40, HEAD, ("c" * 40,))
        )
        connection.commit()

    assert queued is None
    assert cleared == []
    assert any("saved route is invalid" in line for line in logged)
    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs WHERE action = 'fix'").fetchone()[0] == 0


def test_the_stored_route_is_the_latest_job_when_created_at_ties(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    for index in range(40):
        pair = ("claude", "gemini") if index % 2 == 0 else ("gemini", "claude")
        _seed_route_job(queue, f"job-{index}", {"builder": pair[0], "reviewer": pair[1]})
        with queue.connect() as connection:
            connection.execute("UPDATE jobs SET created_at = 100.0")
            connection.commit()
    newest = ("gemini", "claude")  # index 39

    for _ in range(3):
        row = dispatcher._stored_route(ticket(factory_config=ROUTED))
        routing = json.loads(row["detail"])["routing"]
        assert (routing["builder"], routing["reviewer"]) == newest
        assert row["source_comment_id"] == "job-39"


def _seed_route_job(queue: SQLiteJobQueue, comment_id: str, routing: dict) -> None:
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="fix",
            recipient=str(routing["builder"]),
            source_comment_id=comment_id,
            timeout_seconds=5400,
            detail=json.dumps({"routing": routing}),
        ),
        dedupe_key=f"seed:{comment_id}",
    )


def test_the_auto_retarget_rebase_fix_restores_a_saved_builder_that_differs_from_factory_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=0.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    lost = replace(_draw("fix", picked=False), skipped_reason="signed-out")
    _seed_route(
        queue,
        {
            "builder": "gemini",
            "builder_model": "gemini-3-pro",
            "reviewer": "claude",
            "reviewer_model": "claude-opus-5-5",
            "sample": sample_json(Sample(_draw("build", picked=True), None, lost)),
        },
    )
    dispatcher.feeder = SimpleNamespace(
        pending_retarget=lambda *args: object(), set_pending_retarget=lambda *args: None
    )
    row = {"workflow_state": "review", "generation": 1, "review_round": 1}
    monkeypatch.setattr(dispatcher, "_stack_rebase_row", lambda *args: row)
    unrouted = ticket(comment("go-1", _go(), author="grok-login"), head=HEAD, factory_config=ROUTED)
    assert unrouted.factory.builder_harness != "gemini"

    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        queued = dispatcher._stack_rebase_in_transaction(
            connection, unrouted, RetargetProof("b" * 40, HEAD, ("c" * 40,))
        )
        connection.commit()

    assert queued is not None and queued.factory.builder_harness == "gemini"
    with queue.connect() as connection:
        (job,) = connection.execute("SELECT recipient, detail FROM jobs WHERE action = 'fix'").fetchall()
    routing = json.loads(job["detail"])["routing"]
    assert job["recipient"] == "gemini" and routing["builder"] == "gemini"
    assert routing["sample"]["fix"]["picked"] is False


def test_a_named_builder_after_a_fix_draw_is_not_reverted_by_the_remembered_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shares(monkeypatch, build=0.0, review=1.0, fix=1.0)
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    key = ("owner/repo", "42")
    before = dispatcher._routed(ticket(go, factory_config=ROUTED))
    dispatcher._polled[key] = before
    drawn, _ = dispatcher._apply_fix_share(before, _fix_request())
    assert drawn.factory.builder_harness == "gemini"

    named = _route_go(dispatcher._polled[key], {"kind": "go", "state": "building", "builder": "claude"})
    assert named is not None and named.factory.builder_harness == "claude"
    dispatcher._polled[key] = named

    assert dispatcher._polled[key].factory.builder_harness == "claude"
    assert dispatcher._polled[key].router_picks.sample.fix.picked is True
