"""Integration tests for CDW-03: queue venue filter, device_pool guard, dispatch stamp, and trace."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import health, trace, venue_routing
from lib.device_pool import DevicePool
from lib.dispatch.core import DispatcherBase
from lib.dispatch.detail import DetailMixin, resolve_venue_payload
from lib.dispatch.jobs import JobsMixin
from lib.factory_md import FactoryConfig, QaConfig, QaLane, QaRunner
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, QueueError, SQLiteJobQueue, claim_order, job_venue, venue_held
from lib.update_check import RebaseScope
from lib.wait import QueuedWork


def _machines(*, slot_max: int = 4) -> MachinesConfig:
    return MachinesConfig(
        orch_host="pc",
        devices=(
            Device(
                name="pc",
                local=True,
                tailscale_name=None,
                slot_max=slot_max,
                harnesses={"claude": "claude-bot", "codex": "codex-bot"},
                workdir_root="/home/{bot}/factory-work",
                ssh_alias=None,
                factory_root="/home/{bot}/factory",
            ),
        ),
    )


def _cloud_factory(paths: tuple[str, ...] = ("lib/dashboard_pages/**",)) -> FactoryConfig:
    return FactoryConfig(
        base_branch="main",
        tickets="github",
        builder_harness="claude",
        builder_model=None,
        reviewer_harness="codex",
        reviewer_model=None,
        rounds_low=1,
        rounds_high=3,
        verify="none",
        ship="handoff",
        skills=(),
        qa=QaConfig(
            runners=(QaRunner(name="claude-cloud", environment="factory-qa"),),
            lane=QaLane(boot="python3 app.py", base_url="http://127.0.0.1:8787/"),
            profile="none",
            paths=paths,
        ),
    )


def _ticket(
    *,
    repo: str = "maxharris1/factory",
    ticket_id: str = "7565",
    factory: FactoryConfig | None = None,
    issue_body: str = "Touches: lib/dashboard_pages/story.py\n",
    brief_comment: SimpleNamespace | None = None,
    changed_files: tuple[str, ...] = (),
    capability_files: tuple[str, ...] | None = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        repo=repo,
        ticket_id=ticket_id,
        ticket_url=f"https://github.com/{repo}/issues/{ticket_id}",
        source_issue=int(ticket_id) if ticket_id.isdigit() else None,
        brief=None,
        factory=factory if factory is not None else _cloud_factory(),
        factory_md=None,
        brief_comment=brief_comment,
        issue_body=issue_body,
        pr_body=None,
        pr_number=7569,
        git_branch_name="feat/test",
        risk="low",
        grok_bot="grok-bot",
        current_head="a" * 40,
        changed_lines=10,
        changed_files=changed_files,
        capability_files=capability_files,
        comments=(),
        brief_text=None,
        brief_url=None,
        stack=None,
        stacked_on=None,
        no_ci_base=None,
    )


def test_job_venue_and_venue_held_parse_inline_detail_safely() -> None:
    assert job_venue(None) == "local"
    assert job_venue("") == "local"
    assert job_venue("not-json") == "local"
    assert job_venue(json.dumps({"action": "build"})) == "local"
    assert job_venue(json.dumps({"venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}})) == "cloud"
    assert job_venue(json.dumps({"venue": "cloud"})) == "cloud"
    assert job_venue(json.dumps({"venue": {"venue": "local"}})) == "local"

    assert venue_held(None) is False
    assert venue_held(json.dumps({"venue": {"venue": "cloud", "held": False}})) is False
    assert venue_held(json.dumps({"venue": {"venue": "cloud", "held": True}})) is True


def test_claim_order_queue_claim_device_pool_and_queued_work_separate_venues(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100.0)

    cloud_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="1",
            action="plan",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=3600,
            detail=json.dumps(
                {
                    "brief_text": "x" * 2048,
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud", "held": False},
                }
            ),
        ),
        dedupe_key="k-cloud",
    )
    held_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="2",
            action="build",
            recipient="claude",
            source_comment_id="c-2",
            timeout_seconds=3600,
            detail=json.dumps({"venue": {"venue": "cloud", "reason": "cloud-held-unavailable", "held": True}}),
        ),
        dedupe_key="k-held",
    )

    # P0 #2: QueuedWork must ignore cloud and held jobs so idle local waiters do not thrash writes.
    now = [100.0]
    work = QueuedWork(queue, "claude", clock=lambda: now[0])
    assert work.claim_now() is True  # initial idle claim always runs once
    now[0] = 101.0
    assert work.claim_now() is False  # next 1s tick sees zero local queued jobs -> skips write lock
    assert work.arrived() is False

    # P2 #5: orch health._jobs must also exclude cloud and held jobs from local NoWaiter checks.
    health_queued, _ = health._jobs(db)
    assert health_queued == []

    # Invalid venue arguments must raise QueueError rather than silently starving.
    with pytest.raises(QueueError, match="unknown venue"):
        queue.claim("claude", venue="Cloud")  # type: ignore[arg-type]
    with queue.connect() as conn, pytest.raises(QueueError, match="unknown venue"):
        claim_order(conn, "claude", now=100.0, venue="remote")  # type: ignore[arg-type]

    # Enqueue a legacy local job (with spilled plan_text) and verify separation everywhere.
    legacy_local = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="3",
            action="build",
            recipient="claude",
            source_comment_id="c-3",
            timeout_seconds=3600,
            detail=json.dumps({"action": "build", "plan_text": "y" * 2048}),
        ),
        dedupe_key="k-local",
    )
    assert work.arrived() is True
    assert work.claim_now() is True
    health_queued_after, _ = health._jobs(db)
    assert health_queued_after == [(legacy_local.id, "claude")]

    with queue.connect() as conn:
        local_ids = [c.id for c in claim_order(conn, "claude", now=100.0, venue="local")]
        cloud_ids = [c.id for c in claim_order(conn, "claude", now=100.0, venue="cloud")]
        all_ids = [c.id for c in claim_order(conn, "claude", now=100.0)]

    assert local_ids == [legacy_local.id]
    assert cloud_ids == [cloud_job.id]
    assert held_job.id not in local_ids
    assert held_job.id not in cloud_ids
    assert held_job.id not in all_ids
    assert set(all_ids) == {cloud_job.id, legacy_local.id}

    # DevicePool.claim must claim only local jobs and never pick up cloud/held jobs.
    pool = DevicePool(queue, _machines())
    claimed = pool.claim("claude")
    assert claimed is not None
    assert claimed[0].id == legacy_local.id
    assert pool.claim("claude") is None

    # Queue.claim(..., venue="cloud") claims only the cloud job (preserving spilled brief_text).
    cloud_claimed = queue.claim("claude", venue="cloud")
    assert cloud_claimed is not None
    assert cloud_claimed.id == cloud_job.id
    assert queue.claim("claude", venue="cloud") is None
    assert queue.claim("claude") is None


def test_venue_payload_defaults_to_none_then_stamps_guards_and_overflows(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100.0)
    brief = SimpleNamespace(
        body=(
            "<!-- orch:v1 kind=brief ticket=7565 -->\n"
            "UI change.\n\n"
            "Touches: lib/dashboard_pages/accounts.py\n"
        )
    )
    t = _ticket(issue_body="", brief_comment=brief)

    # Before any live save or per-ticket override, detail["venue"] is omitted (byte-identical default).
    with queue.connect() as conn:
        assert resolve_venue_payload(t, action="plan", connection=conn) is None

    # Save 100% cloud for plan, build, and review (review must still fail closed).
    saved = venue_routing.change_settings(
        db,
        request_id="save-1",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"plan": 100, "build": 100, "review": 100}},
        now=101.0,
    )
    assert saved.result == "applied"

    with queue.connect() as conn:
        plan_payload = resolve_venue_payload(t, action="plan", connection=conn)
        assert plan_payload is not None
        assert plan_payload["venue"] == "cloud"
        assert plan_payload["reason"] == "prefer-cloud-path"

        # P1 #4: ticket.changed_files also triggers prefer-cloud-path matching.
        changed_only = _ticket(issue_body="", changed_files=("lib/dashboard_pages/story.py",))
        changed_payload = resolve_venue_payload(changed_only, action="build", connection=conn)
        assert changed_payload is not None
        assert changed_payload["venue"] == "cloud"
        assert changed_payload["reason"] == "prefer-cloud-path"

        # Maintenance actions always fail closed to local, including rebase & merge-only fixes.
        for kwargs in (
            {"action": "update-from-main"},
            {"action": "fix", "is_rebase": True},
            {"action": "fix", "kind": "rebase"},
            {"action": "fix", "kind": "merge-only"},
        ):
            maint_payload = resolve_venue_payload(t, connection=conn, **kwargs)
            assert maint_payload is not None
            assert maint_payload["venue"] == "local", kwargs
            assert maint_payload["reason"] == "maintenance-local", kwargs

        # Review fails closed to local while cross_family_cloud_review_ready=False.
        review_payload = resolve_venue_payload(t, action="review", connection=conn)
        assert review_payload is not None
        assert review_payload["venue"] == "local"
        assert review_payload["reason"] == "review-cross-family-not-ready"

    # Record a cloud build job on the ticket and verify fix inherits cloud venue.
    queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="build",
            recipient="claude",
            source_comment_id="c-b1",
            timeout_seconds=3600,
            detail=json.dumps({"venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="build-1",
    )
    with queue.connect() as conn:
        fix_payload = resolve_venue_payload(t, action="fix", connection=conn)
        assert fix_payload is not None
        assert fix_payload["venue"] == "cloud"
        assert fix_payload["reason"] == "inherited-build-venue"

    # Per-ticket override flips build to local immediately, while cloud override still cannot
    # move rebase/merge-only maintenance off local.
    venue_routing.set_ticket_override(
        db,
        request_id="ov-local",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="local",
        now=102.0,
    )
    with queue.connect() as conn:
        overridden = resolve_venue_payload(t, action="build", connection=conn)
        assert overridden is not None
        assert overridden["venue"] == "local"
        assert overridden["reason"] == "ticket-override-local"

    venue_routing.set_ticket_override(
        db,
        request_id="ov-cloud",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="cloud",
        now=103.0,
    )
    with queue.connect() as conn:
        rebase_under_cloud_override = resolve_venue_payload(
            t, action="fix", is_rebase=True, connection=conn
        )
        assert rebase_under_cloud_override is not None
        assert rebase_under_cloud_override["venue"] == "local"
        assert rebase_under_cloud_override["reason"] == "maintenance-local"


def test_job_detail_review_rebase_scope_and_local_first_overflow(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100.0)
    machines = _machines(slot_max=1)
    pool = DevicePool(queue, machines)

    class _DetailHarness(DetailMixin, JobsMixin, DispatcherBase):
        def __init__(self, q: SQLiteJobQueue, m: MachinesConfig, p: DevicePool) -> None:
            self.queue = q
            self.devices = SimpleNamespace(pool=p, config=m)
            self.wake_routes = {}
            self.refused_harnesses = frozenset()
            self._polled = {}
            self.log = None

        def _connect(self) -> sqlite3.Connection:
            return self.queue.connect()

        def _head(self) -> str | None:
            return None

        def _break_glass(self, _ticket: SimpleNamespace) -> bool:
            return False

        def _decisions(self, _ticket: SimpleNamespace, _conn: sqlite3.Connection | None) -> list[dict]:
            return []

        def _add_role_context(self, *_args: object, **_kwargs: object) -> None:
            return None

    harness = _DetailHarness(queue, machines, pool)
    backend_ticket = _ticket(issue_body="Backend change.\n")

    # P0 regression: calling _job_detail(..., connection=conn) inside an open BEGIN IMMEDIATE
    # with a real DevicePool attached must NOT self-deadlock on a second connection (both at 0%
    # default and under local-first-cloud-overflow).
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        default_detail = json.loads(
            harness._job_detail(backend_ticket, action="build", head="a" * 40, connection=conn)
        )
        conn.commit()
    assert "venue" not in default_detail

    saved = venue_routing.change_settings(
        db,
        request_id="save-overflow",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"policy": "local-first-cloud-overflow", "roles": {"build": 100, "review": 100}},
        now=101.0,
    )
    assert saved.result == "applied"

    # P0 #1: action="review" with RebaseScope context is a review, NOT a maintenance rebase job.
    review_ticket = _ticket(issue_body="Backend change.\n")
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        review_raw = harness._job_detail(
            review_ticket,
            action="review",
            head="a" * 40,
            round_number=2,
            cap=3,
            rebase=RebaseScope(
                last_reviewed_head="b" * 40,
                reviewed_base="c" * 40,
                base="d" * 40,
            ),
            connection=conn,
        )
        conn.commit()
    review_detail = json.loads(review_raw)
    assert review_detail["venue"]["venue"] == "local"
    assert review_detail["venue"]["reason"] == "review-cross-family-not-ready"

    # P1 #4: local-first-cloud-overflow stays local while slots are free, overflows when saturated,
    # even when called inside an open BEGIN IMMEDIATE transaction with a real DevicePool.
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        free_detail = json.loads(
            harness._job_detail(backend_ticket, action="build", head="a" * 40, connection=conn)
        )
        conn.commit()
    assert free_detail["venue"]["venue"] == "local"
    assert free_detail["venue"]["reason"] == "local-capacity-available"

    # Saturate the single local slot.
    queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="99",
            action="build",
            recipient="claude",
            source_comment_id="c-fill",
            timeout_seconds=3600,
            detail=json.dumps({"action": "build"}),
        ),
        dedupe_key="fill-slot-1",
    )
    assert pool.claim("claude") is not None

    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        overflow_detail = json.loads(
            harness._job_detail(backend_ticket, action="build", head="a" * 40, connection=conn)
        )
        conn.commit()
    assert overflow_detail["venue"]["venue"] == "cloud"
    assert overflow_detail["venue"]["reason"] == "local-overflow-cloud"


def test_local_dispatch_guards_and_t6_retry_venue_refresh(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100.0)
    venue_routing.change_settings(
        db,
        request_id="save-100",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"build": 100}},
        now=100.0,
    )
    cloud_detail = json.dumps(
        {
            "action": "build",
            "routing": {"builder": "claude", "reviewer": "codex"},
            "venue": {"venue": "cloud", "reason": "weighted-draw-cloud", "held": False},
        }
    )
    cloud_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="build",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=3600,
            detail=cloud_detail,
        ),
        dedupe_key="cloud-guard-1",
    )

    class _DummyDispatcher(JobsMixin, DispatcherBase):
        def __init__(self, q: SQLiteJobQueue) -> None:
            self.queue = q
            self.devices = SimpleNamespace(pool=None, config=_machines())
            self.wake_routes = {}
            self.refused_harnesses = frozenset({"claude"})
            self._polled = {}
            self.log = None

        def _connect(self) -> sqlite3.Connection:
            return self.queue.connect()

        def _head(self) -> str | None:
            return None

    dummy = _DummyDispatcher(queue)
    assert dummy._failover_exhausted(cloud_job, _machines(), 100.0) is False
    assert dummy._retarget_disabled_retry(cloud_job, cloud_job.request, None) == cloud_job.request
    assert dummy._no_free_slot(_machines())(cloud_job) is False
    assert dummy._account_held()(cloud_job) is False

    # _retarget_off_queued_jobs skips cloud jobs even when builder_harness changed to codex.
    ticket = _ticket(
        factory=FactoryConfig(
            base_branch="main",
            tickets="github",
            builder_harness="codex",
            builder_model=None,
            reviewer_harness="claude",
            reviewer_model=None,
            rounds_low=1,
            rounds_high=3,
            verify="none",
            ship="handoff",
            skills=(),
        )
    )
    dummy._retarget_off_queued_jobs(ticket)
    with queue.connect() as conn:
        row = conn.execute("SELECT recipient FROM jobs WHERE id = ?", (cloud_job.id,)).fetchone()
    assert row is not None
    assert row["recipient"] == "claude"

    # P1 #3: When operator dials build down to 0% or sets ticket_override="local",
    # _refresh_retry_venue updates attempt 2 off stale attempt-1 venue="cloud" (both polled and unpolled).
    venue_routing.change_settings(
        db,
        request_id="dial-zero",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=1,
        value={"roles": {"build": 0}},
        now=101.0,
    )
    refreshed_unpolled = dummy._refresh_retry_venue(cloud_job.request, None)
    assert job_venue(refreshed_unpolled.detail) == "local"
    assert json.loads(refreshed_unpolled.detail or "{}")["venue"]["reason"] == "weighted-draw-local"

    refreshed_polled = dummy._refresh_retry_venue(cloud_job.request, _ticket())
    assert job_venue(refreshed_polled.detail) == "local"

    # Even if build is dialed back to 100%, a per-ticket local override keeps retry local.
    venue_routing.change_settings(
        db,
        request_id="dial-100-again",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=2,
        value={"roles": {"build": 100}},
        now=102.0,
    )
    venue_routing.set_ticket_override(
        db,
        request_id="override-local-retry",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="local",
        now=103.0,
    )
    refreshed_override = dummy._refresh_retry_venue(cloud_job.request, _ticket())
    assert job_venue(refreshed_override.detail) == "local"
    assert json.loads(refreshed_override.detail or "{}")["venue"]["reason"] == "ticket-override-local"


def test_trace_attempts_reports_venue_and_reason_with_spilled_detail(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(db, clock=lambda: now[0])
    plan_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c-p1",
            timeout_seconds=3600,
            detail=json.dumps(
                {
                    "brief_text": "z" * 4096,
                    "venue": {"venue": "cloud", "reason": "prefer-cloud-path"},
                }
            ),
        ),
        dedupe_key="plan-cloud",
    )
    now[0] = 101.0
    review_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="review",
            recipient="codex",
            source_comment_id="c-r1",
            timeout_seconds=3600,
            detail=json.dumps({"action": "review"}),
        ),
        dedupe_key="review-legacy",
    )

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2

    rows = {row.job_id: row for row in trace.attempts(db, "maxharris1/factory", "7565")}
    assert len(rows) == 2
    assert (rows[plan_job.id].venue, rows[plan_job.id].venue_reason) == ("cloud", "prefer-cloud-path")
    assert (rows[review_job.id].venue, rows[review_job.id].venue_reason) == (None, None)


@pytest.mark.parametrize("action", ["plan", "build", "fix"])
@pytest.mark.parametrize("attempt", [1, 2])
def test_unclaimed_cloud_recipient_reaches_local_waiter(tmp_path, action, attempt):
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    # A retry may replay an old detail, even after the original planner changed.
    venue = venue_routing.resolve_venue(
        venue_routing.VenueRequest(
            repo="team/repo", ticket_id="42", role=action, action=action, repo_cloud_ready=True,
        ),
        venue_routing.parse_settings({"roles": {action: 100}}),
    ).to_job_detail()
    assert venue["venue"] == "cloud"
    request = JobRequest(
        repo="team/repo", ticket_id="42", action=action, recipient="gemini",
        source_comment_id="c-1", timeout_seconds=7200, attempt=attempt,
        detail=json.dumps({"venue": venue, "plan_mode": "full", "resume": attempt == 2}),
    )
    job = queue.enqueue(request, dedupe_key="original")
    assert queue.enqueue(request, dedupe_key="original").id == job.id
    data = json.loads(job.request.detail)
    assert data["plan_mode"] == "full" and data["resume"] == (attempt == 2)
    assert data["venue"] == {
        **venue, "venue": "local", "reason": "cloud-recipient-unsupported", "fallback_from": "cloud",
    }
    assert queue.claim("gemini", venue="cloud") is None
    claimed = queue.claim("gemini", venue="local")
    assert claimed and claimed.id == job.id and claimed.request.attempt == attempt
    assert queue.claim("gemini", venue="local") is None


@pytest.mark.parametrize("policy,held", [
    ("cloud-only", False), ("cloud-first-local-fallback", True), ("unrecognized", False),
])
def test_unclaimed_cloud_recipient_respects_cloud_only_and_holds(tmp_path, policy, held):
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    detail = json.dumps({"venue": {"venue": "cloud", "policy": policy, "held": held}})
    job = queue.enqueue(JobRequest(
        repo="team/repo", ticket_id="42", action="plan", recipient="gemini",
        source_comment_id="c-1", timeout_seconds=7200, detail=detail,
    ), dedupe_key="strict")
    assert job_venue(job.request.detail) == "cloud" and venue_held(job.request.detail)
    assert queue.claim("gemini", venue="local") is None
    assert queue.claim("gemini", venue="cloud") is None


@pytest.mark.parametrize("recipient", ["claude", "cursor", "codex"])
def test_cloud_dev_worker_recipients_keep_existing_route(tmp_path, recipient):
    from lib.cloud_dev import DEV_RECIPIENTS

    assert recipient in DEV_RECIPIENTS
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    detail = json.dumps({"venue": {"venue": "cloud", "policy": "cloud-first-local-fallback"}})
    job = queue.enqueue(JobRequest(
        repo="team/repo", ticket_id="42", action="plan", recipient=recipient,
        source_comment_id="c-1", timeout_seconds=7200, detail=detail,
    ), dedupe_key="supported")
    assert job.request.detail == detail
    assert queue.claim(recipient, venue="local") is None
    claimed = queue.claim(recipient, venue="cloud")
    assert claimed and claimed.id == job.id
