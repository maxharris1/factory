"""Integration tests for CDW-03: queue venue filter, device_pool guard, dispatch stamp, and trace."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from lib import trace, venue_routing
from lib.device_pool import DevicePool
from lib.dispatch.core import DispatcherBase
from lib.dispatch.detail import resolve_venue_payload
from lib.dispatch.jobs import JobsMixin
from lib.factory_md import FactoryConfig, QaConfig, QaLane, QaRunner
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, SQLiteJobQueue, claim_order, job_venue, venue_held


def _machines() -> MachinesConfig:
    return MachinesConfig(
        orch_host="pc",
        devices=(
            Device(
                name="pc",
                local=True,
                tailscale_name=None,
                slot_max=4,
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
) -> SimpleNamespace:
    return SimpleNamespace(
        repo=repo,
        ticket_id=ticket_id,
        factory=factory if factory is not None else _cloud_factory(),
        brief_comment=brief_comment,
        issue_body=issue_body,
        pr_body=None,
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


def test_claim_order_queue_claim_and_device_pool_separate_local_cloud_and_held_jobs(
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
            detail=json.dumps({"venue": {"venue": "cloud", "reason": "weighted-draw-cloud", "held": False}}),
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
    legacy_local = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="3",
            action="build",
            recipient="claude",
            source_comment_id="c-3",
            timeout_seconds=3600,
            detail=json.dumps({"action": "build"}),
        ),
        dedupe_key="k-local",
    )

    with queue.connect() as conn:
        local_ids = [c.id for c in claim_order(conn, "claude", now=100.0, venue="local")]
        cloud_ids = [c.id for c in claim_order(conn, "claude", now=100.0, venue="cloud")]
        all_ids = [c.id for c in claim_order(conn, "claude", now=100.0)]

    assert local_ids == [legacy_local.id]
    assert cloud_ids == [cloud_job.id]
    # Held jobs are never claimable regardless of venue filter.
    assert held_job.id not in local_ids
    assert held_job.id not in cloud_ids
    assert held_job.id not in all_ids
    assert set(all_ids) == {cloud_job.id, legacy_local.id}

    # DevicePool.claim must claim only local jobs and never pick up cloud/held jobs.
    pool = DevicePool(queue, _machines())
    claimed = pool.claim("claude")
    assert claimed is not None
    assert claimed[0].id == legacy_local.id
    # Only cloud & held remain queued -> DevicePool claims nothing further.
    assert pool.claim("claude") is None

    # Queue.claim(..., venue="cloud") claims only the cloud job and leaves the held job queued.
    cloud_claimed = queue.claim("claude", venue="cloud")
    assert cloud_claimed is not None
    assert cloud_claimed.id == cloud_job.id
    assert queue.claim("claude", venue="cloud") is None
    assert queue.claim("claude") is None


def test_venue_payload_defaults_to_none_then_stamps_and_guards_maintenance(tmp_path: Path) -> None:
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

    # Save 100% cloud for plan and build, plus 100% for review (which must still fail closed).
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


def test_local_dispatch_guards_do_not_failover_or_retarget_cloud_jobs(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100.0)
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


def test_trace_attempts_reports_venue_and_reason(tmp_path: Path) -> None:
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
            detail=json.dumps({"venue": {"venue": "cloud", "reason": "prefer-cloud-path"}}),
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
