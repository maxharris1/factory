import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import account_doctor, lane_limit, routing_settings, usage_readings
from lib.dispatch import helpers
from lib.dispatch.helpers import _route_go, _ticket_facts
from lib.dispatch.types import RouteError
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


def _table(*, build: float, review: float):
    return replace(central_routing(), shares={"gemini": HarnessShares(build=build, review=review)})


NOW = 1_800_000_000.0
BOX = Device("box", 4, {"claude": "claude-bot", "codex": "codex-bot", "gemini": "gemini-bot"}, local=True)
ONE_GEMINI_DEVICE = MachinesConfig(devices=(BOX,))
TRUSTED = {**TRUSTED_LOGINS, "github": {**TRUSTED_LOGINS["github"], "gemini-login": {"gemini-bot"}}}


def setup(
    tmp_path: Path,
    config: MachinesConfig = ONE_GEMINI_DEVICE,
    projects: tuple[Project, ...] = (),
) -> tuple[Dispatcher, SQLiteJobQueue]:
    path = tmp_path / "d.db"
    queue = SQLiteJobQueue(path, clock=lambda: NOW)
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


def _shares(monkeypatch: pytest.MonkeyPatch, *, build: float, review: float) -> None:
    table = _table(build=build, review=review)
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
        hardness=Hardness("high", False, 0, None, 1.25) if role == "build" else None,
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
    from lib.dispatch import helpers as dispatch_helpers

    _shares(monkeypatch, build=0.5, review=0.25)
    base_central = dispatch_helpers.central_routing()
    assert base_central is not None
    inherited = replace(base_central, roles={**base_central.roles, "build": "inherit"})
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: inherited)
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
    model = next(c.model for c in central_pool(central_routing(), "build") if c.harness == "gemini")
    build = sample["build"]
    assert (build["model"], build["shares_version"], build["off"]) == (model, "defaults", [])
    assert "review" not in sample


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


def test_an_unnamed_go_repicks_a_refused_builder_from_factory_md_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_central = central_routing()
    assert base_central is not None
    inherited = replace(base_central, roles={**base_central.roles, "build": "inherit", "review": "inherit"})
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: inherited)
    pinned = replace(
        factory(),
        routing=FactoryRouting(
            budget="medium",
            slots={
                "build": (("claude", None, None), ("gemini", None, None)),
                "review": (("codex", None, None),),
            },
        ),
    )
    dispatcher, queue = setup(tmp_path)
    first = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(first, factory_config=pinned))
    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    dispatcher.refused_harnesses = frozenset({"claude"})
    second = comment("go-2", _go(), author="grok-login", created_at=2)
    dispatcher.process(ticket(first, second, factory_config=pinned))

    assert _outcome(queue, "go-2") == "queued-build"
    new_build = queue.claim("gemini")
    assert new_build is not None and new_build.request.action == "build"
    routing = json.loads(new_build.request.detail)["routing"]
    assert (routing["builder"], routing["reviewer"]) == ("gemini", "codex")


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


def _pair_mix(builder: tuple[str, str, str], reviewer: tuple[str, str, str]) -> dict:
    picks = {"build": builder, "review": reviewer}
    return {
        "shares": _override(**{pick[0]: {role: 100} for role, pick in picks.items()}),
        "pools": {
            role: [{"harness": harness, "model": model, "effort": effort}]
            for role, (harness, model, effort) in picks.items()
        },
    }


@pytest.fixture
def live_reads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    reads: list[object] = []
    real = routing_settings.live_routing

    def counted(connection: object, config: object) -> object:
        reads.append(real(connection, config))
        return reads[-1]

    monkeypatch.setattr(routing_settings, "live_routing", counted)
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
    drawn = reset["sample"]["build"]
    assert (drawn["harness"], drawn["shares_version"], drawn["off"]) == ("gemini", "defaults", [])
    assert {"seed", "draw", "share", "skipped_reason"} <= drawn.keys()
    assert drawn["seed"] == "owner/repo#43:build"
    assert "review" not in reset["sample"]
    assert _build_routing(queue, "42") == saved


@pytest.mark.parametrize("config", [ROUTED, factory()])
def test_pool_only_save_keeps_default_sampling_and_new_pool_order(tmp_path: Path, config) -> None:
    dispatcher, queue = setup(tmp_path)
    baseline = _new_ticket(dispatcher, queue, "42")
    pool = [
        {"harness": "codex", "model": "gpt-custom", "effort": "medium"},
        {"harness": "claude", "model": "claude-opus-5-5", "effort": "high"},
        {"harness": "gemini", "model": "gemini-4-neon", "effort": "high"},
    ]
    version = _change(tmp_path, "save", None, {"shares": None, "pools": {"build": pool}})
    for ticket_id in ("43", "44", "45", "46"):
        routed = _new_ticket(dispatcher, queue, ticket_id, config=config)
        drawn = routed["sample"]["build"]
        assert drawn["share"] == baseline["sample"]["build"]["share"] == 0.25
        assert drawn["chance"] == baseline["sample"]["build"]["chance"]
        assert drawn["shares_version"] == version
        assert drawn["off"] == []
        assert routed["builder"] == ("gemini" if drawn["picked"] else "codex")
        assert "review" not in routed["sample"]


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

    drawn = routing["sample"]["build"]
    assert (drawn["shares_version"], drawn["off"], drawn["share"]) == ("defaults", [], 0.25)
    assert "review" not in routing["sample"]


def test_an_undrawn_saved_route_without_repo_routing_keeps_the_stored_triples(tmp_path: Path) -> None:
    dispatcher, queue = unconfigured_setup(tmp_path)
    first = _pair_mix(("claude", "claude-first", "high"), ("codex", "gpt-first", "high"))
    version = _change(tmp_path, "save", None, first)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go))
    original = _routing(queue, "build")
    assert "sample" not in original

    second = _pair_mix(("claude", "claude-next", "xhigh"), ("codex", "gpt-next", "medium"))
    _change(tmp_path, "save", version, second)
    routed = dispatcher._routed(ticket(go))
    replay = _route_go(routed, {"kind": "go", "state": "building"})
    assert replay is not None
    assert replay.router_picks == routed.router_picks
    assert replay.factory.builder_model == "claude-first"
    assert replay.factory.reviewer_model == "gpt-first"


def test_removing_a_builder_from_the_saved_pool_retargets_its_unclaimed_job(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    first = _pair_mix(("claude", "claude-first", "high"), ("codex", "gpt-first", "high"))
    version = _change(tmp_path, "save", None, first)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))
    original = _routing(queue, "build")

    second = _pair_mix(("gemini", "gemini-next", "xhigh"), ("codex", "gpt-next", "medium"))
    _change(tmp_path, "save", version, second)
    dispatcher.process(ticket(go, factory_config=ROUTED))

    assert queue.claim("claude") is None
    updated, _ = _claimed(queue, "gemini", "build", "ready-1")
    assert (updated["builder_model"], updated["builder_effort"]) == ("gemini-next", "xhigh")
    assert (updated["reviewer_model"], updated["reviewer_effort"]) == ("gpt-first", "high")
    assert updated["sample"] == original["sample"]


def test_a_routed_ticket_keeps_its_stored_route_and_sample_after_a_save(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    ready = _handoff("ready-1", "ready", "gemini", "builder", 3, f"head={HEAD} ")
    verdict = _handoff(
        "verdict-1", "verdict", "codex", "reviewer", 4, f"round=1/3 head={HEAD} verdict=REVISE risk=high "
    )
    unnamed = comment("go-2", _go(), author="grok-login", created_at=5)

    def poll(*comments: object) -> None:
        dispatcher.process(ticket(go, *comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    first = _change(tmp_path, "save", None, _pair_mix(
        ("gemini", "gemini-build-first", "medium"), ("codex", "gpt-review-first", "xhigh")
    ))
    poll()
    stored = _routing(queue, "build")
    assert (stored["builder"], stored["builder_model"], stored["builder_effort"]) == (
        "gemini", "gemini-build-first", "medium"
    )
    assert (stored["reviewer"], stored["reviewer_model"], stored["reviewer_effort"]) == (
        "codex", "gpt-review-first", "xhigh"
    )
    assert {draw["shares_version"] for draw in stored["sample"].values()} == {first}
    mix = _pair_mix(
        ("codex", "gpt-build-second", "xhigh"), ("claude", "claude-review-second", "medium")
    )
    mix["shares"]["gemini"] = {"build": 0, "difficulty": "any"}
    mix["shares"]["codex"]["review"] = 0
    mix["pools"]["build"].append({"harness": "gemini", "model": "gemini-build-second", "effort": "high"})
    mix["pools"]["review"].append({"harness": "codex", "model": "gpt-review-second", "effort": "high"})
    second = _change(tmp_path, "save", first, mix)
    dispatcher, queue = setup(tmp_path)

    poll()
    assert _routing(queue, "build") == stored
    poll(unnamed)
    built, _ = _claimed(queue, "gemini", "build", "ready-1")
    poll(unnamed, ready)
    reviewed, _ = _claimed(queue, stored["reviewer"], "review", "verdict-1")
    poll(unnamed, ready, verdict)
    fixed, _ = _claimed(queue, "gemini", "fix", "fix-1")

    assert built == reviewed == fixed == stored

    new = _new_ticket(dispatcher, queue, "43")
    assert (new["builder"], new["builder_model"], new["builder_effort"]) == (
        "codex", "gpt-build-second", "xhigh"
    )
    assert (new["reviewer"], new["reviewer_model"], new["reviewer_effort"]) == (
        "claude", "claude-review-second", "medium"
    )
    assert {draw["shares_version"] for draw in new["sample"].values()} == {second}


def test_a_routed_ticket_keeps_its_stored_route_and_sample_after_a_save_keeping_its_harnesses_on(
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
    # Save a new split that keeps gemini ON for builds and codex ON for reviews.
    _change(
        tmp_path,
        "save",
        None,
        _override(codex={"build": 70, "review": 90}, gemini={"build": 30, "review": 10}),
    )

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
        assert routing["sample"] == stored["sample"]


def test_turning_a_harness_off_retargets_queued_jobs_and_fails_over_fix_and_review(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    # Start a claude-built / codex-reviewed ticket before claude is turned off.
    _change(tmp_path, "save", None, _override(claude={"build": 100}, codex={"review": 100}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    built_job = queue.claim("claude")
    assert built_job is not None and built_job.request.action == "build"
    queue.finish(built_job.id, owner="claude", handoff_comment_id="ready-1")

    # Now turn claude completely OFF (codex 70/90, gemini 30/10).
    _change(
        tmp_path,
        "save",
        1,
        _override(codex={"build": 70, "review": 90}, gemini={"build": 30, "review": 10}),
    )
    # Claude's ready for the already-finished build is still accepted!
    ready = _handoff("ready-1", "ready", "claude", "builder", 3, f"head={HEAD} ")
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))
    review_job = queue.claim("codex")
    assert review_job is not None and review_job.request.action == "review"
    queue.finish(review_job.id, owner="codex", handoff_comment_id="verdict-1")

    # Codex posts REVISE -> fix must fail over from turned-off claude to gemini (outside codex's family).
    verdict = _handoff(
        "verdict-1", "verdict", "codex", "reviewer", 4, f"round=1/3 head={HEAD} verdict=REVISE risk=high "
    )
    dispatcher.process(
        ticket(go, ready, verdict, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED)
    )
    assert queue.claim("claude") is None
    fix_job = queue.claim("gemini")
    assert fix_job is not None and fix_job.request.action == "fix"
    fix_routing = json.loads(fix_job.request.detail)["routing"]
    assert (fix_routing["builder"], fix_routing["reviewer"]) == ("gemini", "codex")


def test_queued_jobs_on_a_turned_off_harness_retarget_in_place_on_next_poll(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    _change(tmp_path, "save", None, _override(claude={"build": 100}, codex={"review": 100}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    # Build is still queued (unclaimed) on claude. Turn claude OFF in settings.
    _change(
        tmp_path,
        "save",
        1,
        _override(codex={"build": 70, "review": 90}, gemini={"build": 30, "review": 10}),
    )
    dispatcher.process(ticket(go, factory_config=ROUTED))

    assert queue.claim("claude") is None
    retargeted = queue.claim("gemini") or queue.claim("codex")
    assert retargeted is not None and retargeted.request.action == "build"
    with queue.connect() as connection:
        events = [
            row["event"]
            for row in connection.execute(
                "SELECT event FROM job_events WHERE job_id = ? ORDER BY id", (retargeted.id,)
            ).fetchall()
        ]
    assert "rerouted" in events


def test_missed_review_draw_prefers_positive_share_healthy_reviewer_over_zero_share_held_claude(
    tmp_path: Path,
) -> None:
    # Reproduces factory#2869 / #2891: codex builds, codex 90% review, gemini 10% review,
    # claude at review: 0 and usage-held (< 5% headroom). Even when gemini's draw misses,
    # fallback must pick gemini, never claude.
    dispatcher, queue = setup(tmp_path)
    _change(
        tmp_path,
        "save",
        None,
        _override(
            claude={"review": 0},
            codex={"build": 70, "review": 90},
            cursor={"build": 0, "review": 0},
            gemini={"build": 30, "review": 10},
        ),
    )
    _HARD_SKIPS["usage-held"](dispatcher, queue, "claude")

    # Try several ticket ids so we definitely hit ones where codex builds and gemini's 14.3% draw misses.
    missed_review_count = 0
    for number in range(2860, 2900):
        routing = _new_ticket(dispatcher, queue, str(number))
        assert routing["builder"] != "claude"
        assert routing["reviewer"] != "claude"
        if routing["builder"] == "codex" and not routing["sample"]["review"]["picked"]:
            missed_review_count += 1
            assert routing["reviewer"] == "gemini"
    assert missed_review_count > 0


def test_review_never_runs_in_the_actual_builders_family_when_prospective_builder_fails_over(
    tmp_path: Path,
) -> None:
    # f-1: Claude finishes build; settings then switch to codex build 100% / claude review 100%.
    # Even though prospective fix builder is codex, Claude built HEAD so no self-review may queue.
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    _change(tmp_path, "save", None, _override(claude={"build": 100, "review": 0}, codex={"review": 100}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    _claimed(queue, "claude", "build", "ready-1")

    _change(tmp_path, "save", 1, _override(codex={"build": 100}, claude={"review": 100}))
    ready = _handoff("ready-1", "ready", "claude", "builder", 3, f"head={HEAD} ")
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    with queue.connect() as connection:
        reviews = connection.execute("SELECT recipient, state FROM jobs WHERE action = 'review'").fetchall()
    assert reviews == []


def test_live_review_enablement_replaces_historical_off_set_when_repicking_reviewer(tmp_path: Path) -> None:
    # f-2: Save 1 enables only codex review (gemini off); Claude finishes build.
    # Save 2 enables only gemini review (codex off); ready-1 must queue gemini, not codex.
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    _change(tmp_path, "save", None, _override(claude={"build": 100}, codex={"review": 100}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    _claimed(queue, "claude", "build", "ready-1")

    _change(tmp_path, "save", 1, _override(claude={"build": 100}, gemini={"review": 100}))
    ready = _handoff("ready-1", "ready", "claude", "builder", 3, f"head={HEAD} ")
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    assert queue.claim("codex") is None
    review = queue.claim("gemini")
    assert review is not None and review.request.action == "review"


@pytest.mark.parametrize("reason", ["usage-held", "signed-out"])
def test_held_or_signed_out_stored_reviewer_fails_over_to_healthy_alternate(
    tmp_path: Path, reason: str
) -> None:
    # f-3: Stored review draw picked codex (99%), gemini 1%. Before ready-1, codex becomes
    # usage-held or signed-out while gemini is healthy; review must queue on gemini.
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(), author="grok-login")
    _change(tmp_path, "save", None, _override(claude={"build": 100}, codex={"review": 99}, gemini={"review": 1}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    _claimed(queue, "claude", "build", "ready-1")

    _HARD_SKIPS[reason](dispatcher, queue, "codex")
    ready = _handoff("ready-1", "ready", "claude", "builder", 3, f"head={HEAD} ")
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))

    assert queue.claim("codex") is None
    review = queue.claim("gemini")
    assert review is not None and review.request.action == "review"


def test_named_go_keeps_its_explicit_pair_across_subsequent_polls_under_saved_settings(
    tmp_path: Path,
) -> None:
    # f-4: Explicit named go (builder=claude reviewer=codex) must stay on claude across polls
    # even when saved settings have codex build 100% / gemini review 100%.
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(codex={"build": 100}, gemini={"review": 100}))
    go = comment("go-1", _go("builder=claude reviewer=codex "), author="grok-login")

    dispatcher.process(ticket(go, factory_config=ROUTED))
    dispatcher.process(ticket(go, factory_config=ROUTED))

    assert queue.claim("codex") is None
    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    assert json.loads(build.request.detail)["routing"]["reviewer"] == "codex"


def test_first_save_retargets_unclaimed_legacy_build_and_routes_finished_legacy_review(
    tmp_path: Path,
) -> None:
    # f-5a: Unclaimed legacy build (no routing block, no detail.routing) retargets in place on first save.
    d1 = tmp_path / "unclaimed"
    d1.mkdir()
    dispatcher, queue = setup(d1)
    go = comment("go-1", _go(), author="grok-login")
    dispatcher.process(ticket(go))
    with queue.connect() as connection:
        original_id = connection.execute("SELECT id FROM jobs WHERE action = 'build'").fetchone()["id"]

    _change(d1, "save", None, _override(gemini={"build": 100}, codex={"review": 100}))
    dispatcher.process(ticket(go))

    assert queue.claim("claude") is None
    retargeted = queue.claim("gemini")
    assert retargeted is not None and retargeted.id == original_id
    with queue.connect() as connection:
        events = [
            row["event"]
            for row in connection.execute("SELECT event FROM job_events WHERE job_id = ?", (original_id,)).fetchall()
        ]
    assert "rerouted" in events

    # f-5b: Finished legacy claude build applies live saved review settings (gemini-only) on ready-1.
    d2 = tmp_path / "finished"
    d2.mkdir()
    dispatcher2, queue2 = setup(d2)
    dispatcher2.process(ticket(go))
    built = queue2.claim("claude")
    assert built is not None and built.request.action == "build"
    queue2.finish(built.id, owner="claude", handoff_comment_id="ready-1")

    _change(d2, "save", None, _override(claude={"build": 100}, gemini={"review": 100}))
    ready = _handoff("ready-1", "ready", "claude", "builder", 3, f"head={HEAD} ")
    dispatcher2.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}))

    assert queue2.claim("codex") is None
    review = queue2.claim("gemini")
    assert review is not None and review.request.action == "review"


def test_plan_to_build_enqueue_uses_failed_over_builder_recipient(tmp_path: Path) -> None:
    # f-6: Claude finishes plan-1; settings then switch to gemini build 100% / codex review 100%.
    # Processing plan-1 must enqueue the new build directly for gemini (not claude).
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(state="planning"), author="grok-login")
    _change(tmp_path, "save", None, _override(claude={"build": 100}, codex={"review": 100}))
    dispatcher.process(ticket(go, factory_config=ROUTED))
    _claimed(queue, "claude", "plan", "plan-1")

    _change(tmp_path, "save", 1, _override(gemini={"build": 100}, codex={"review": 100}))
    plan = _handoff("plan-1", "plan", "claude", "builder", 2, "round=1/2 ac=met ", "Estimate: 40\n")
    dispatcher.process(ticket(go, plan, factory_config=ROUTED))

    assert queue.claim("claude") is None
    build = queue.claim("gemini")
    assert build is not None and build.request.action == "build"
    assert json.loads(build.request.detail)["routing"]["builder"] == "gemini"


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


def test_a_saved_gemini_review_share_loses_to_the_cross_family_rule_on_a_gemini_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    version = _change(
        tmp_path, "save", None, _override(claude={"build": 100}, gemini={"review": 100}, codex={"review": 0})
    )
    base_central = central_routing()
    assert base_central is not None
    inherited = replace(base_central, roles={**base_central.roles, "build": "inherit"})
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: inherited)

    routing = _new_ticket(dispatcher, queue, "42", _GEMINI_PINNED)

    review = routing["sample"]["review"]
    assert (review["harness"], review["skipped_reason"], review["picked"]) == ("gemini", "same-family", False)
    assert review["shares_version"] == version
    assert routing["builder"] == "gemini" and routing["reviewer"] == "codex"


def test_a_save_leaving_only_the_builders_family_on_for_review_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _override(claude={"build": 100}, gemini={"review": 100}))
    base_central = central_routing()
    assert base_central is not None
    inherited = replace(base_central, roles={**base_central.roles, "build": "inherit"})
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: inherited)

    with pytest.raises(RouteError) as raised:
        dispatcher._fresh_route(ticket(factory_config=_GEMINI_PINNED), None)

    assert isinstance(raised.value.__cause__, RoutingError)
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login"), factory_config=_GEMINI_PINNED))
    with queue.connect() as connection:
        jobs = connection.execute("SELECT action, recipient, detail FROM jobs").fetchall()
    assert [(job["action"], job["recipient"]) for job in jobs] == [("stuck", "grok")]
    assert "no eligible candidate for role 'review'" in json.loads(jobs[0]["detail"])["detail"]


def test_a_saved_override_overrides_a_legacy_pair_repos_factory_md_preference(
    tmp_path: Path,
) -> None:
    dispatcher, queue = setup(tmp_path)
    _change(tmp_path, "save", None, _CODEX_BUILDS)

    # factory() has builder=claude, reviewer=codex and NO routing: block.
    # Saved factory settings override that preference.
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login")))

    assert queue.claim("claude") is None
    build = queue.claim("codex")
    assert build is not None and build.request.action == "build"
    routing = json.loads(build.request.detail)["routing"]
    assert (routing["builder"], routing["reviewer"]) == ("codex", "claude")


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


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize(
    ("named", "harness", "file_model", "file_effort"),
    [("builder", "claude", "claude-opus-5-5", "medium"),
     ("reviewer", "gemini", "gemini-4-neon", "high")],
)
def test_a_named_go_honors_the_pin_and_takes_no_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_reads: list[object],
    present: bool, named: str, harness: str, file_model: str, file_effort: str,
) -> None:
    draws: list[object] = []
    real = helpers.draw
    monkeypatch.setattr(helpers, "draw", lambda *args, **kwargs: draws.append(args) or real(*args, **kwargs))
    dispatcher, queue = setup(tmp_path)
    mix = _pair_mix(("codex", "gpt-build-sampled", "xhigh"), ("claude", "claude-review-sampled", "high"))
    role = "build" if named == "builder" else "review"
    model = f"{harness}-pinned"
    if present:
        mix["pools"][role].append({"harness": harness, "model": model, "effort": "xhigh"})
    _change(tmp_path, "save", None, mix)

    dispatcher.process(
        ticket(comment("go-1", _go(f"{named}={harness} "), author="grok-login"), factory_config=ROUTED)
    )

    routed = _routing(queue, "build")
    assert routed[named] == harness
    assert (routed[f"{named}_model"], routed[f"{named}_effort"]) == (
        (model, "xhigh") if present else (file_model, file_effort)
    )
    assert len(live_reads) == 1 and draws == []


def test_a_named_go_uses_the_saved_full_plan_on_the_pinned_builder(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    mix = _pair_mix(("gemini", "gemini-build-sampled", "high"), ("claude", "claude-review-sampled", "high"))
    mix["pools"]["build"].append({"harness": "codex", "model": "gpt-build-pinned", "effort": "xhigh"})
    mix["pools"]["plan"] = [{"harness": "codex", "model": "gpt-plan-pinned", "effort": "xhigh"}]
    _change(tmp_path, "save", None, mix)
    go = comment("go-1", _go("builder=codex reviewer=claude ", state="planning"), author="grok-login")

    dispatcher.process(ticket(go, factory_config=ROUTED))

    routed = _routing(queue, "plan")
    assert (routed["builder"], routed["builder_model"], routed["builder_effort"]) == (
        "codex", "gpt-build-pinned", "xhigh"
    )
    assert (routed["planner"], routed["plan_model"], routed["plan_effort"]) == (
        "codex", "gpt-plan-pinned", "xhigh"
    )
    assert "sample" not in routed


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
