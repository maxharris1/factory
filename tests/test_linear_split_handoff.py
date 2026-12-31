import json
import os
import stat
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from lib import max_actions as actions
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


BRANCH = "Max/eng-101-store-private-linear-split-receipt"
RELATION = "01952a24-1000-7000-8000-008cb026f201"


@pytest.fixture
def receipt():
    return actions.LinearSplitReceipt(
        repo="Example/Factory", parent_ticket_id="ENG-100", plan_comment_id="comment-9",
        fingerprint="ab12" * 16, decision_id="decision-10", actor="linear:owner",
        children=(
            actions.LinearSplitChildReceipt("part-1", "ENG-101", BRANCH, "created"),
            actions.LinearSplitChildReceipt("part-2", "ENG-102", "team/fix", "adopted"),
        ),
        blockers=(
            actions.LinearSplitBlockerReceipt("ENG-101", "ENG-102", "added", (RELATION, "rel-2")),
            actions.LinearSplitBlockerReceipt("ENG-98", "ENG-101", "present"),
            actions.LinearSplitBlockerReceipt("ENG-102", "part-3", "missing"),
        ),
        stopped="part-3 failed token=private",
    )


def test_split_receipt_is_private_and_stable(tmp_path, monkeypatch, receipt):
    root = tmp_path / "receipts"
    store = actions.LinearSplitReceiptStore(root)
    key = receipt.receipt_key
    assert store.read(key) is None
    assert not root.exists()
    opens = []
    real_open = os.open

    def observe(path, flags, mode=0o777, **kwargs):
        if flags & os.O_CREAT:
            opens.append((flags, mode))
        return real_open(path, flags, mode, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe)
        path = store.write(receipt)
    [(flags, mode)] = opens
    assert flags & os.O_EXCL and flags & os.O_NOFOLLOW and mode == 0o600
    assert path == root / f"split-{key}.json"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.read(key) == receipt
    content = path.read_bytes()
    assert json.loads(content) == receipt.as_dict()
    rendered = receipt.render()
    assert rendered.endswith("\n")
    assert rendered.splitlines() == [
        f"split: Example/Factory ENG-100 plan=comment-9 fingerprint={receipt.fingerprint} "
        "decision=decision-10 actor=linear:owner",
        "stopped: part-3 failed token=[redacted]",
        f"child: part-1 ENG-101 branch={BRANCH} status=created",
        "child: part-2 ENG-102 branch=team/fix status=adopted",
        f"blocker: ENG-101 -> ENG-102 status=added relations={RELATION},rel-2",
        "blocker: ENG-98 -> ENG-101 status=present relations=none",
        "blocker: ENG-102 -> part-3 status=missing relations=none",
    ]

    inode = path.stat().st_ino
    assert store.write(actions.LinearSplitReceipt.from_dict(json.loads(content))) == path
    assert list(root.iterdir()) == [path]
    assert path.stat().st_ino == inode
    assert path.read_bytes() == content
    assert store.read(key) == receipt
    assert store.read(key).render() == rendered


@pytest.mark.parametrize("sensitive", [
    "lin_api_" + "A" * 24, "ghp_" + "B" * 36, "user@example.org", "https://internal.invalid/path",
    "token=hidden", "token%253Dhidden", r"token\u003dhidden", "Authorization%3A%20Bearer%20hidden",
    "prefix_xai-" + "C" * 24, "%78ai-" + "D" * 24, "-----BEGIN%20PRIVATE%20KEY-----hidden",
])
def test_split_receipt_redacts_on_render_only(receipt, sensitive):
    child, safe = receipt.children
    edge = replace(receipt.blockers[0], relation_ids=(sensitive, RELATION))
    private = replace(
        receipt, actor=f"linear:{sensitive}", plan_comment_id=sensitive, decision_id=sensitive,
        children=(replace(child, branch=f"team/{sensitive}"), safe), blockers=(edge,),
        stopped=f"failure {sensitive}",
    )
    rendered = private.render()
    assert sensitive not in rendered and "hidden" not in rendered
    assert "[redacted" in rendered and RELATION in rendered and safe.branch in rendered
    assert private.as_dict()["children"][0]["branch"] == f"team/{sensitive}"


def test_split_receipt_redacts_free_text(receipt):
    armor = "-----BEGIN " + "PRIVATE KEY-----"
    for reason in ("Authorization: Bearer hidden", armor + "hidden", "hidden12" * 6):
        assert "hidden" not in replace(receipt, stopped=reason).render()


def test_split_receipt_updates_atomically(tmp_path, receipt, monkeypatch):
    store = actions.LinearSplitReceiptStore(tmp_path / "store")
    key = receipt.receipt_key
    complete = replace(receipt, stopped=None, blockers=receipt.blockers[:2])
    assert complete.receipt_key == replace(receipt, repo=receipt.repo.lower()).receipt_key == key
    assert replace(receipt, plan_comment_id="other").receipt_key != key
    with store.locked(key):
        path = store.write(receipt)
        files = set(path.parent.iterdir())

        def interrupt(*args, **kwargs):
            assert store.read(key) == receipt
            raise OSError("interrupted")

        with monkeypatch.context() as patch, pytest.raises(actions.ReceiptStoreError):
            patch.setattr(os, "replace", interrupt)
            store.write(complete)
        assert set(path.parent.iterdir()) == files
        assert store.read(key) == receipt
        assert store.write(complete) == path
        assert store.read(key) == complete


def test_split_receipt_under_setgid_parent(tmp_path, receipt):
    tmp_path.chmod(0o2750)
    root = tmp_path / "receipts"
    store = actions.LinearSplitReceiptStore(root)
    path = store.write(receipt)
    assert stat.S_IMODE(root.stat().st_mode) & ~stat.S_ISGID == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.read(receipt.receipt_key) == receipt


def test_split_receipt_shares_setgid_operator_directory(tmp_path, receipt):
    root = tmp_path / "receipts"
    binding = actions.ActionBinding(
        receipt.repo, receipt.parent_ticket_id, "pre-pr-linear", None, "waiting-max", "plan-size", "12345", "split",
    )
    operator = actions.PrivateReceiptStore(root)
    pending = actions.OperatorActionReceipt(binding, "max", "req_1234567890abcdef", 1700000000, "pending", None, None)
    operator.write(pending)
    root.chmod(0o2700)
    store = actions.LinearSplitReceiptStore(root)
    with store.locked(receipt.receipt_key):
        store.write(receipt)
        assert store.read(receipt.receipt_key) == receipt
    assert stat.S_IMODE(root.stat().st_mode) == 0o2700
    assert operator.read(binding.binding_key) == pending


@pytest.mark.parametrize("mode", [0o2750, 0o1700])
def test_split_receipt_rejects_other_directory_modes(tmp_path, receipt, mode):
    tmp_path.chmod(mode)
    store = actions.LinearSplitReceiptStore(tmp_path)
    with pytest.raises(actions.ReceiptStoreError):
        store.write(receipt)


def test_split_receipt_refuses_missing_parent(tmp_path, receipt):
    with pytest.raises(actions.ReceiptStoreError):
        actions.LinearSplitReceiptStore(tmp_path / "absent" / "store").write(receipt)


@pytest.mark.parametrize("unsafe", ["root-link", "root-mode", "file-link", "file-mode",
                                    "foreign-root", "foreign-file", "fifo", "directory"])
def test_split_receipt_refuses_unsafe_paths(tmp_path, receipt, monkeypatch, unsafe):
    root = tmp_path / "store"
    store = actions.LinearSplitReceiptStore(root)
    path = store.write(receipt)
    uid = os.geteuid()
    if unsafe == "root-link":
        link = tmp_path / "link"
        link.symlink_to(root)
        store = actions.LinearSplitReceiptStore(link)
    elif unsafe == "root-mode":
        root.chmod(0o750)
    elif unsafe == "file-mode":
        path.chmod(0o644)
    elif unsafe == "file-link":
        target = path.rename(tmp_path / "moved")
        path.symlink_to(target)
    elif unsafe == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    elif unsafe == "directory":
        path.unlink()
        path.mkdir(mode=0o700)
    for operation in (lambda: store.read(receipt.receipt_key), lambda: store.write(receipt)):
        if unsafe.startswith("foreign"):
            owners = iter([uid, uid + 1] if unsafe == "foreign-file" else [uid + 1])
            monkeypatch.setattr(os, "geteuid", lambda: next(owners))
        with pytest.raises(actions.ReceiptStoreError):
            operation()


def test_split_receipt_refuses_unsafe_lock(tmp_path, receipt):
    store = actions.LinearSplitReceiptStore(tmp_path)
    key = receipt.receipt_key
    lock = tmp_path / f".split-{key}.lock"
    with store.locked(key):
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    lock.chmod(0o644)
    with pytest.raises(actions.ReceiptStoreError), store.locked(key):
        pytest.fail("locked a readable file")
    lock.unlink()
    lock.symlink_to(store.write(receipt))
    with pytest.raises(actions.ReceiptStoreError), store.locked(key):
        pytest.fail("followed a symlink")


def test_split_receipt_rejects_invalid_content_and_keys(tmp_path, receipt):
    store = actions.LinearSplitReceiptStore(tmp_path / "store")
    path = store.write(receipt)
    other = replace(receipt, fingerprint="0" * 64)
    for content in (b"{", b"x" * 65537, json.dumps(other.as_dict()).encode(),
                    json.dumps(dict(receipt.as_dict(), receipt_key=other.receipt_key)).encode()):
        path.write_bytes(content)
        with pytest.raises(actions.ReceiptStoreError):
            store.read(receipt.receipt_key)
    with pytest.raises(actions.ReceiptStoreError):
        store.write(replace(receipt, stopped="x" * 65537))
    with pytest.raises(actions.ReceiptStoreError):
        store.read("../other")
    with pytest.raises(actions.ReceiptStoreError), store.locked("../other"):
        pytest.fail("acquired invalid lock")


def test_split_receipt_validates_schema_and_rows(receipt):
    data = receipt.as_dict()
    child, edge = data["children"][0], data["blockers"][0]
    for invalid in (
        dict(data, schema="unknown"), dict(data, extra=None), dict(data, actor="two\nlines"),
        dict(data, stopped=0), dict(data, children=None), dict(data, blockers=[edge, edge]),
        dict(data, children=[child, dict(child, part_id="part-4")]),
        dict(data, children=[child, dict(child, issue_key="ENG-999")]),
        dict(data, children=[dict(child, branch="bad branch")]),
        dict(data, children=[dict(child, status="pending")]),
        dict(data, blockers=[dict(edge, relation_ids=[])]),
        dict(data, blockers=[dict(edge, relation_ids=["id", "id"])]),
        dict(data, blockers=[dict(edge, status="missing")]),
        dict(data, blockers=[dict(edge, relation_ids="id")]),
    ):
        with pytest.raises(ValueError):
            actions.LinearSplitReceipt.from_dict(invalid)
