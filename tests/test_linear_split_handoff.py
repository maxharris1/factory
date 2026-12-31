import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from lib.dispatch import plan
from lib.dispatch.constants import SIZE_APPROVAL_STALE
from lib.queue import JobRequest, SQLiteJobQueue, ensure_ticket_state_table
from tests.test_approver_credential import MAX
from tests.test_dispatcher import GO, job_count
from tests.test_plan_size import APPROVALS, SplitFlow, estimated, plan_header, size_wakes

FINGERPRINT = "a" * 64
OTHER = "b" * 64


def parked(tmp_path: Path, tickets: str = "linear") -> SplitFlow:
    flow = SplitFlow(tmp_path, tickets=tickets)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"
    return flow


def claim(flow: SplitFlow, fingerprint: str = FINGERPRINT, comment: str = "500", decision: str = "first") -> str:
    with flow.queue.connect() as connection:
        result = plan.claim_linear_split_decision(
            connection,
            flow.snapshot(),
            plan_comment_id=comment,
            fingerprint=fingerprint,
            decided_by=MAX,
            decision_id=decision,
            now=flow.now[0],
        )
        assert not connection.in_transaction
        return result


def decisions(flow: SplitFlow) -> list[tuple]:
    with flow.queue.connect() as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_split_decisions'").fetchone():
            return []
        rows = connection.execute(
            "SELECT fingerprint, decision_id, state, created_at, updated_at FROM linear_split_decisions"
        )
        return [tuple(row) for row in rows]


@APPROVALS
@pytest.mark.parametrize("case", ["no-row", "row"])
def test_normal_resume_is_never_split_consent_ledger(tmp_path: Path, case: str, author: str, body: str) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        hold = plan.parked_linear_plan(connection, flow.snapshot())
    assert hold == plan.ParkedLinearPlan("500", estimated(760).strip(), 1)
    if case == "row":
        assert claim(flow) == "claimed"
        before = decisions(flow)
        assert flow.say("501", body, author) == SIZE_APPROVAL_STALE
        with flow.queue.connect() as connection:
            assert flow.dispatcher.plan.size_approval_refused(connection, flow.snapshot(), "501")
        assert flow.restart_and_replay("501") == SIZE_APPROVAL_STALE
        assert flow.state()["workflow_state"] == "waiting-max"
        assert job_count(flow.queue, "build") == 0
        assert len(size_wakes(flow)) == 1
        assert decisions(flow) == before
        assert claim(flow) == "partial"
    else:
        assert flow.say("501", body, author) == "resumed-build"
        assert flow.state()["workflow_state"] == "building"
        assert flow.claim("build").request.generation == hold.generation
        with flow.queue.connect() as connection:
            assert plan.parked_linear_plan(connection, flow.snapshot()) is None
        assert claim(flow) == "not-parked"
        assert decisions(flow) == []


def test_github_size_hold_is_not_a_linear_plan(tmp_path: Path) -> None:
    flow = parked(tmp_path, "github")
    with flow.queue.connect() as connection:
        assert plan.parked_linear_plan(connection, flow.snapshot()) is None
    assert claim(flow) == "not-parked"


def test_stopped_plan_is_not_a_live_size_hold(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, tickets="linear")
    job = flow.claim("plan")
    assert flow.say("500", plan_header("ac=met") + estimated(760), "claude-login") == "waiting-max-size"
    assert flow.queue.stop(job.id, actor=MAX).outcome == "stopped"
    with flow.queue.connect() as connection:
        hold = plan.parked_linear_plan(connection, flow.snapshot())
    assert (hold, claim(flow)) == (None, "not-parked")
    assert decisions(flow) == []


@pytest.mark.parametrize("with_state", [False, True], ids=["queue-only", "no-plan-events"])
@pytest.mark.parametrize("operation", ["read", "claim"])
def test_queue_without_dispatch_state_has_no_hold(tmp_path: Path, with_state: bool, operation: str) -> None:
    ticket = SplitFlow(tmp_path, tickets="linear").snapshot()
    queue = SQLiteJobQueue(tmp_path / "fresh.db", clock=lambda: 1000)
    with queue.connect() as connection:
        if with_state:
            ensure_ticket_state_table(connection)
        if operation == "read":
            assert plan.parked_linear_plan(connection, ticket) is None
        else:
            assert plan.claim_linear_split_decision(
                connection, ticket, plan_comment_id="500", fingerprint=FINGERPRINT,
                decided_by=MAX, decision_id="first", now=1000,
            ) == "not-parked"
        assert not connection.in_transaction
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_split_decisions'").fetchone()


def test_decision_for_another_plan_does_not_block_resume(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow) == "claimed"
    with flow.queue.connect() as connection:
        connection.execute("UPDATE linear_split_decisions SET plan_comment_id = '499'")
    before = decisions(flow)
    assert flow.say("501", GO.format(state="building"), MAX) == "resumed-build"
    assert decisions(flow) == before


def test_decision_ledger_claims_once_and_refuses_competitors(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE action = 'clarify' AND recipient = 'grok' AND state = 'queued'"
        ).fetchone()
    first = flow.now[0]
    assert claim(flow) == "claimed"
    assert decisions(flow) == [(FINGERPRINT, "first", "claimed", first, first)]
    flow.now[0] += 10
    assert claim(flow, decision="retry") == "partial"
    replayed = decisions(flow)
    assert replayed == [(FINGERPRINT, "first", "partial", first, flow.now[0])]
    flow.now[0] += 10
    assert claim(flow, OTHER, decision="rival") == "competing-decision"
    assert decisions(flow) == replayed


def test_failed_claim_rolls_back_and_releases_the_lock(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        plan._ensure_split_decisions(connection)
        connection.execute(
            """
            CREATE TEMP TRIGGER fail_claim AFTER INSERT ON linear_split_decisions
            BEGIN SELECT RAISE(FAIL, 'write failed'); END
            """
        )
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        with pytest.raises(sqlite3.IntegrityError, match="write failed"):
            plan.claim_linear_split_decision(
                connection, flow.snapshot(), plan_comment_id="500", fingerprint=FINGERPRINT,
                decided_by=MAX, decision_id="failed", now=flow.now[0],
            )
        assert statements[0] == "BEGIN IMMEDIATE"
        assert not connection.in_transaction
        assert claim(flow) == "claimed"


def test_concurrent_claims_have_one_winner(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    start = Barrier(2)

    def compete(fingerprint: str) -> str:
        start.wait(timeout=5)
        return claim(flow, fingerprint)

    candidates = [FINGERPRINT, OTHER]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(compete, candidates))
    assert sorted(results) == ["claimed", "competing-decision"]
    [winner] = decisions(flow)
    assert winner[0] == candidates[results.index("claimed")]


@pytest.mark.parametrize("state", ["queued", "running"])
def test_active_harness_work_blocks_claim(tmp_path: Path, state: str) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE action = 'plan'", (state,))
    assert claim(flow) == "active-work"
    assert decisions(flow) == []


@pytest.mark.parametrize("state", ["queued", "running"])
@pytest.mark.parametrize(
    "work",
    [
        JobRequest("Owner/Repo", "42", "qa", "qa", "200", 600),
        JobRequest(
            "Owner/Repo", "42", "review", "codex", "200", 600, detail='{"source":"qa-evidence","qa_gate":"report"}',
        ),
    ],
    ids=["qa", "report-review"],
)
def test_qa_and_report_reviews_block_claim_until_done(tmp_path: Path, work: JobRequest, state: str) -> None:
    flow = parked(tmp_path)
    job = flow.queue.enqueue(work, dedupe_key="earlier-ready")
    if state == "running":
        assert flow.queue.claim(work.recipient) is not None
    assert claim(flow) == "active-work"
    assert decisions(flow) == []
    if state == "running":
        flow.queue.finish(job.id, owner=work.recipient, handoff_comment_id="501")
        assert claim(flow) == "claimed"


def test_only_the_newest_parked_size_plan_can_be_claimed(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow, comment="499") == "not-parked"
    with flow.queue.connect() as connection:
        connection.execute("INSERT INTO plan_events VALUES ('owner/repo', '42', 'newer', 'queued-plan-build')")
    assert claim(flow) == "superseded"
    with flow.queue.connect() as connection:
        connection.execute("UPDATE plan_events SET outcome = 'auto-split' WHERE comment_id = '500'")
    assert claim(flow) == "not-parked"
    assert decisions(flow) == []


def test_claim_requires_a_lowercase_sha256(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    for invalid in ("A" * 64, "g" * 64, "a" * 63, "a" * 65):
        with pytest.raises(ValueError, match="fingerprint"):
            claim(flow, invalid)
    assert decisions(flow) == []
