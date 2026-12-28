from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_proof_placement as proof
from lib import venue_routing
from lib.device_pool import DevicePool
from lib.dispatch.helpers import _retry_detail, resolve_venue_payload, ticket_capabilities
from lib.factory_md import HostCapabilityRule
from lib.handoff import parse_comment
from lib.poll.errors import PollCycleError
from lib.queue import JobRequest, SQLiteJobQueue, job_venue
from lib.state_backup import RESTORED
from tests.test_dispatch_failover import ROUTED, _rig, exhaust, jobs
from tests.test_dispatch_failover import enqueue as failover_job
from tests.test_dispatcher import (
    GO, comment, factory, fail_twice_through_t6, queued_harness_jobs, retry, seed_state, setup, ticket,
)
from tests.test_pinned_placement import CONFIG, dispatcher_for, state
from tests.test_poll_tracked_read_cost import FACTORY, HELD_FACTORY, GitHub, Poller, Pull
from tests.test_retry_resume import REASON, _fix_running_on_pc
from tests.test_venue_queue_dispatch import _cloud_factory, _ticket

RULES = {"docker": HostCapabilityRule(("supabase/**",), 900)}
OPTED_IN = replace(factory(), capabilities=RULES)


def _needs(action: str = "build", kind: str | None = None, rules=RULES, **fields) -> dict[str, int]:
    fields.setdefault("issue_body", "")
    return ticket_capabilities(
        _ticket(factory=replace(_cloud_factory(), capabilities=rules), **fields), action=action, kind=kind
    )


@pytest.mark.parametrize("action", ["build", "fix"])
@pytest.mark.parametrize(
    "fields",
    [
        {"issue_body": "Touches: supabase/migrations/1.sql"},
        {"issue_body": "Touches: supabase/"},
        {"capability_files": ("lib/a.py", "supabase/config.toml")},
        {"capability_files": None},
    ],
    ids=["touches-file", "touches-directory", "changed-file", "unread-diff"],
)
def test_a_path_rule_stamps_builds_and_fixes(action: str, fields: dict) -> None:
    assert _needs(action, **fields) == {"docker": 900}


def test_a_ticket_can_add_a_requirement_but_never_remove_one() -> None:
    asked = {"issue_body": "Touches: lib/a.py\nRequires: docker"}
    assert _needs(rules={}, **asked) == {"docker": 1800}
    assert _needs(**asked) == {"docker": 900}
    assert _needs(issue_body="Touches: supabase/a.sql\nRequires: none") == {"docker": 900}


@pytest.mark.parametrize(
    ("action", "kind", "fields"),
    [
        ("build", None, {"issue_body": "Touches: lib/a.py", "capability_files": ("lib/a.py",)}),
        ("plan", None, {"issue_body": "Touches: supabase/a.sql"}),
        ("review", None, {"issue_body": "Requires: docker"}),
        ("fix", "merge-only", {"issue_body": "Touches: supabase/a.sql"}),
        ("fix", "rebase", {"issue_body": "Touches: supabase/a.sql"}),
        ("build", None, {"issue_body": "Touches: supabase/a.sql", "capability_files": None, "rules": {}}),
    ],
    ids=["other-paths", "plan", "review", "merge-only", "rebase", "not-opted-in"],
)
def test_other_work_needs_nothing(action: str, kind: str | None, fields: dict) -> None:
    assert _needs(action, kind, **fields) == {}


def _passed(pool: DevicePool, device: str, *, at: float) -> None:
    requirement = proof.host_requirement("docker", 900)
    with pool.queue.connect() as connection:
        proof.store(connection, proof.Receipt(
            repo=requirement.repo, harness="claude", account="claude-default", device=device,
            environment_digest=proof.environment_digest(
                pool.config, pool.config.device(device), "claude", "claude-default"
            ),
            probe_digest=requirement.probe_digest,
            capabilities={"docker": proof.CapabilityResult(proof.MEASURED, 0)}, observed_at=at,
        ))


def _dispatched(tmp_path: Path, body: str, config=OPTED_IN):
    dispatcher, queue = setup(tmp_path, [1000.0])
    asked = ticket(comment("go-1", GO.format(state="building"), author="grok-login"), factory_config=config)
    dispatcher.process(replace(asked, issue_body=body))
    (job,) = queued_harness_jobs(queue)
    return job, queue


@pytest.mark.parametrize(
    ("body", "config"),
    [("Touches: supabase/a.sql", OPTED_IN), ("Requires: docker", factory())],
    ids=["path-rule", "ticket-line"],
)
def test_a_dispatched_docker_build_lands_on_the_device_that_passed(tmp_path: Path, body: str, config) -> None:
    job, queue = _dispatched(tmp_path, body, config)
    assert job.request.action == "build"
    pool = DevicePool(queue, CONFIG)
    assert pool.claim("claude") is None
    _passed(pool, "pc", at=1000.0)
    claimed, placed = pool.claim("claude")
    assert (claimed.id, placed.device) == (job.id, "pc")


def test_a_dispatched_build_of_other_paths_carries_no_requirement(tmp_path: Path) -> None:
    job, queue = _dispatched(tmp_path, "Touches: lib/a.py")
    assert proof.JOB_CAPABILITIES not in json.loads(job.request.detail)
    assert DevicePool(queue, CONFIG).claim("claude")[0].id == job.id


def test_a_failover_keeps_the_requirement(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, _ = _rig(tmp_path, monkeypatch)
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    source = failover_job(queue, required_capabilities={"docker": 900})
    exhaust(dispatcher, queue, source, "refusal", now[0])
    dispatcher.reconcile_jobs()
    successor = jobs(queue)[-1]
    assert successor.request.recipient != "claude"
    assert proof.job_capabilities(successor.request.detail) == {"docker": 900}


def _polled(body: str, *comments, **fields):
    return replace(ticket(*comments, **fields), issue_body=body)


def test_a_failover_picks_up_a_requirement_the_ticket_gained(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, _ = _rig(tmp_path, monkeypatch)
    dispatcher._polled[("owner/repo", "42")] = _polled("Requires: docker", factory_config=ROUTED)
    source = failover_job(queue, "fix")
    exhaust(dispatcher, queue, source, "refusal", now[0])
    dispatcher.reconcile_jobs()
    successor = jobs(queue)[-1]
    assert (successor.state, successor.request.recipient) == ("queued", "gemini")
    assert proof.job_capabilities(successor.request.detail) == {"docker": 1800}
    assert DevicePool(queue, dispatcher.devices.config).claim("gemini") is None


def _replayed(tmp_path: Path, body: str, stored: dict[str, object] | None = None):
    dispatcher, queue = setup(tmp_path, [1000.0])
    _cloud_everything(tmp_path / "d.db", repo="owner/repo", ticket_id="42")
    seed_state(queue, state="building")
    fail_twice_through_t6(dispatcher, queue, action="build")
    with queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = json_patch(detail, ?) WHERE action = 'build'",
            (json.dumps({"venue": {"venue": "cloud", "held": False}, **(stored or {})}),),
        )
    dispatcher.process(_polled(body, retry(), factory_config=replace(factory(), qa=_cloud_factory().qa)))
    (replay,) = queued_harness_jobs(queue)
    assert json.loads(replay.request.detail)["retry_comment"] == "retry-1"
    return replay, queue


def test_a_replay_picks_up_a_requirement_the_ticket_gained_and_leaves_the_cloud(tmp_path: Path) -> None:
    replay, queue = _replayed(tmp_path, "Requires: docker")
    assert proof.job_capabilities(replay.request.detail) == {"docker": 1800}
    assert json.loads(replay.request.detail)["venue"]["reason"] == "missing-cloud-capability"
    assert queue.claim("claude", venue="cloud") is None
    pool = DevicePool(queue, CONFIG)
    assert pool.claim("claude") is None
    _passed(pool, "pc", at=1000.0)
    claimed, placed = pool.claim("claude")
    assert (claimed.id, placed.device) == (replay.id, "pc")


def test_a_replay_keeps_a_requirement_the_ticket_dropped(tmp_path: Path) -> None:
    replay, _ = _replayed(tmp_path, "", {"required_capabilities": {"docker": 900}})
    assert proof.job_capabilities(replay.request.detail) == {"docker": 900}
    assert job_venue(replay.request.detail) == "local"


def test_a_replay_that_needs_nothing_keeps_its_venue(tmp_path: Path) -> None:
    replay, queue = _replayed(tmp_path, "Touches: lib/a.py")
    detail = json.loads(replay.request.detail)
    assert detail["venue"]["reason"] == "repo-not-cloud-ready"
    assert proof.JOB_CAPABILITIES not in detail
    assert queue.claim("claude", venue="cloud").id == replay.id


def _requires(queue: SQLiteJobQueue, job_id: str) -> dict[str, float]:
    with queue.connect() as connection:
        (detail,) = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return proof.job_capabilities(detail)


def test_a_retry_of_a_stranded_job_picks_up_a_requirement_the_ticket_gained(tmp_path: Path) -> None:
    board, pr, _, job = _fix_running_on_pc(tmp_path, answers=False)
    board.post(pr, "retry-1", REASON, "grok-login")
    asked = replace(board.snapshot(pr), issue_body="Requires: docker")
    posted = pr.comments[-1]
    fields = parse_comment(posted.body).as_dict()
    assert board.dispatcher.retry.record(asked, posted, fields) == (True, "queued-retry-stranded")
    assert _requires(board.queue, job.id) == {"docker": 1800}


def test_a_step_queued_again_picks_up_a_requirement_the_ticket_gained(tmp_path: Path) -> None:
    job, queue = _dispatched(tmp_path, "Touches: lib/a.py")
    assert _requires(queue, job.id) == {}
    queue.cancel(job.id, RESTORED)
    dispatcher, _ = setup(tmp_path, [1000.0])
    go = comment("go-1", GO.format(state="building"), author="grok-login")
    dispatcher._requeue_unanswered_jobs(_polled("Requires: docker", go, factory_config=OPTED_IN))
    assert state(queue, job.id) == "queued"
    assert _requires(queue, job.id) == {"docker": 900}


def test_a_queued_job_moved_to_another_harness_picks_up_a_requirement_the_ticket_gained(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path, [1000.0])
    job = failover_job(queue)
    dispatcher.refused_harnesses = frozenset({"claude"})
    dispatcher._retarget_off_queued_jobs(
        _polled("Requires: docker", factory_config=replace(factory(), builder_harness="gemini"))
    )
    (moved,) = jobs(queue)
    assert (moved.id, moved.request.recipient) == (job.id, "gemini")
    assert _requires(queue, job.id) == {"docker": 1800}


def _cloud_everything(
    db: Path, policy: str = "cloud-only", *, repo: str = "maxharris1/factory", ticket_id: str = "7565"
) -> None:
    venue_routing.change_settings(
        db, request_id="save", actor="maxharris1", approver="maxharris1", action="save", expect=None,
        value={"policy": policy, "roles": {"build": 100}}, now=100.0,
    )
    venue_routing.set_ticket_override(
        db, request_id="override", actor="maxharris1", approver="maxharris1", repo=repo,
        ticket_id=ticket_id, override="cloud", now=101.0,
    )


@pytest.mark.parametrize("policy", ["cloud-only", "cloud-first-local-fallback"])
def test_a_cloud_override_cannot_send_a_docker_job_to_the_cloud(tmp_path: Path, policy: str) -> None:
    queue = SQLiteJobQueue(tmp_path / "d.db", clock=lambda: 200.0)
    _cloud_everything(tmp_path / "d.db", policy)
    with queue.connect() as connection:
        def venue(required):
            return resolve_venue_payload(
                _ticket(), action="build", connection=connection, required_capabilities=required
            )

        assert venue(())["venue"] == "cloud"
        refused = venue({"docker": 900})
    assert (refused["venue"], refused["reason"], refused["held"]) == ("local", "missing-cloud-capability", False)


@pytest.mark.parametrize("polled", [True, False], ids=["polled", "unpolled"])
def test_a_retry_keeps_its_requirement_and_stays_off_the_cloud(tmp_path: Path, polled: bool) -> None:
    dispatcher, _, queue = dispatcher_for(tmp_path, [200.0])
    _cloud_everything(tmp_path / "d.db")

    def retried(detail: dict):
        job = queue.enqueue(JobRequest(
            repo="maxharris1/factory", ticket_id="7565", action="build", recipient="claude",
            source_comment_id=str(len(detail)), timeout_seconds=60,
            detail=json.dumps({"venue": {"venue": "cloud", "held": False}, **detail}),
        ), dedupe_key=json.dumps(detail))
        request = replace(job.request, attempt=2, detail=_retry_detail(job))
        return dispatcher._refresh_retry_venue(request, _ticket() if polled else None)

    assert job_venue(retried({}).detail) == "cloud"
    docker = retried({"required_capabilities": {"docker": 900}})
    assert proof.job_capabilities(docker.detail) == {"docker": 900}
    assert json.loads(docker.detail)["venue"]["reason"] == "missing-cloud-capability"


def test_a_retry_picks_up_a_requirement_the_pr_gained(tmp_path: Path) -> None:
    dispatcher, _, queue = dispatcher_for(tmp_path, [200.0])
    job = queue.enqueue(JobRequest(
        repo="maxharris1/factory", ticket_id="7565", action="fix", recipient="claude", source_comment_id="1",
        timeout_seconds=60, detail="{}",
    ), dedupe_key="1")
    current = _ticket(
        factory=replace(_cloud_factory(), capabilities=RULES), capability_files=("supabase/migrations/1.sql",)
    )
    refreshed = dispatcher._refresh_retry_venue(job.request, current)
    assert proof.job_capabilities(refreshed.detail) == {"docker": 900}
    assert dispatcher._refresh_retry_venue(job.request, _ticket()) == job.request


def test_a_held_docker_job_outlives_its_queue_timeout_while_others_still_time_out(tmp_path: Path) -> None:
    now = [0.0]
    dispatcher, pool, queue = dispatcher_for(tmp_path, now)

    def enqueue(key: str, detail: str):
        return queue.enqueue(JobRequest(
            repo="owner/free", ticket_id=key, action="build", recipient="claude", source_comment_id=key,
            timeout_seconds=60, detail=detail,
        ), dedupe_key=key)

    held = enqueue("1", '{"required_capabilities":{"docker":900}}')
    plain = enqueue("2", "{}")
    now[0] = 61.0
    dispatcher.reconcile_jobs()
    assert (state(queue, held.id), state(queue, plain.id)) == ("queued", "failed")

    assert pool.claim("claude")[0].request.ticket_id == "2"
    for now[0] in (122.0, 400.0):
        dispatcher.reconcile_jobs()
        assert state(queue, held.id) == "queued"
    with queue.connect() as connection:
        flags = [tuple(row) for row in connection.execute("SELECT ticket_id, reason FROM needs_attention")]
    assert ("1", "capability-unqualified") in flags


CAPABLE = "capabilities:\n  docker:\n    paths: [lib/**]\n"
PLAIN_FACTORY = FACTORY.format(tickets="github", ship="merge")


OPTED_PLAIN = PLAIN_FACTORY.replace("skills: []\n", "skills: []\n" + CAPABLE)
OPTED_HELD = HELD_FACTORY.replace("skills: []\n", "skills: []\n" + CAPABLE)


@pytest.mark.parametrize(
    ("text", "files", "needs"),
    [
        (PLAIN_FACTORY, None, {}),
        (OPTED_PLAIN, None, {"docker": 1800}),
        (OPTED_HELD, ("lib/widget.py",), {"docker": 1800}),
    ],
    ids=["neither", "capabilities", "hold-and-capabilities"],
)
def test_a_capability_rule_matches_changed_files_for_no_extra_read(text, files, needs) -> None:
    github = GitHub(Pull(12, "a" * 40), factory=text)
    poller = Poller(github, "12")
    seen = 0
    for _ in range(2):
        polled = poller.cycle()["12"]
        assert polled.changed_files == files
        assert ticket_capabilities(polled, action="fix") == needs
        seen += github.calls["files", "12"]
    assert seen == 1
    assert poller.source.host_capabilities() == (frozenset({"docker"}) if "capabilities" in text else frozenset())


class Miscounted(Pull):
    """GitHub counts two changed files while its files endpoint lists one."""

    def rest(self) -> dict:
        return {**super().rest(), "changed_files": 2}

    def node(self, check_run_fields: list[str]) -> dict:
        return {**super().node(check_run_fields), "changedFiles": 2}


@pytest.mark.parametrize("text", [OPTED_PLAIN, OPTED_HELD], ids=["capabilities", "hold-and-capabilities"])
def test_a_contradicted_file_list_needs_docker_however_long_it_stays_so(text: str) -> None:
    text = text.replace("paths: [lib/**]", "paths: [supabase/**]")
    pull = Miscounted(12, "a" * 40)
    poller = Poller(GitHub(pull, factory=text), "12")
    wall = [1000.0]
    poller.source.wall = lambda: wall[0]

    def needs() -> dict[str, int]:
        poller.source.begin_cycle()
        (polled,) = poller.source.tracked_tickets(poller.refs)
        with contextlib.suppress(PollCycleError):
            poller.source.end_cycle()
        return ticket_capabilities(polled, action="fix")

    for wall[0] in (1000.0, 1599.0, 1601.0, 9000.0):
        assert needs() == {"docker": 1800}
    poller.github.pulls["12"] = Pull(12, "b" * 40)
    assert needs() == {}


def test_a_rule_added_to_a_hold_repo_reads_the_diff_again(tmp_path: Path) -> None:
    poller = Poller(GitHub(Pull(12, "a" * 40)), "12")
    for _ in range(3):
        polled = poller.cycle()["12"]
    assert polled.capability_files is None
    poller.github.factory = GitHub(factory=OPTED_HELD.replace("[lib/**]", "[supabase/**]")).factory
    poller.source._factory_cache.clear()
    assert ticket_capabilities(poller.cycle()["12"], action="fix") == {}


@pytest.mark.parametrize("action", ["build", "fix"])
def test_a_rule_that_matches_nothing_leaves_the_venue_alone(tmp_path: Path, action: str) -> None:
    queue = SQLiteJobQueue(tmp_path / "d.db", clock=lambda: 200.0)
    venue_routing.change_settings(
        tmp_path / "d.db", request_id="save", actor="maxharris1", approver="maxharris1", action="save",
        expect=None, value={"roles": {"build": 1, "fix": 1}}, now=100.0,
    )

    def venue(text: str):
        polled = Poller(GitHub(Pull(12, "a" * 40), factory=text), "12").cycle()["12"]
        polled = replace(polled, factory=replace(polled.factory, qa=_cloud_factory(("lib/**",)).qa))
        needs = ticket_capabilities(polled, action=action)
        assert needs == {}
        with queue.connect() as connection:
            return resolve_venue_payload(polled, action=action, connection=connection, required_capabilities=needs)

    unopted = venue(PLAIN_FACTORY)
    assert unopted["reason"] == "weighted-draw-local"
    assert venue(OPTED_PLAIN.replace("paths: [lib/**]", "paths: [supabase/**]")) == unopted
