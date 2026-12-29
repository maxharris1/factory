"""No merge write on a stale or unverified protected base."""
from dataclasses import replace

import pytest

from lib.protected_base import GRACE, WAIT, blocker
from tests.merge_queue_support import sha
from tests.test_merge_queue_stale_base import queue_of, reason
from tests.test_ready_ci_gate import needs_attention

BASE, HEAD = sha(42), sha(43)
PUSH = f"actions/runs?event=push&branch=main&head_sha={BASE}&per_page=100"
RULES = "rules/branches/main?per_page=100"


def checks(sha):
    return f"commits/{sha}/check-runs?filter=latest&per_page=100"


def evidence():
    response = {
        "branches/main": {"commit": {"sha": BASE}},
        RULES: [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "build"}]}}],
        PUSH: {"total_count": 1, "workflow_runs": [
            dict(head_sha=BASE, head_branch="main", event="push", status="completed", conclusion="success")
        ]},
    }
    for commit in BASE, HEAD:
        response[f"commits/{commit}/status?per_page=100"] = dict(sha=commit, total_count=0, statuses=[])
        response[checks(commit)] = dict(total_count=3, check_runs=[
            dict(head_sha=commit, name=name, status="completed", conclusion="success")
            for name in ("build", "test 1", "preview")
        ])
    return response


def check(data):
    return blocker(data.__getitem__, "main", HEAD, ("test *",))


def test_both_heads_pass_and_ordinary_optional_skip():
    data = evidence()
    data[checks(HEAD)]["check_runs"][-1]["conclusion"] = "skipped"
    assert check(data) is None


@pytest.mark.parametrize("revision", [BASE, HEAD])
@pytest.mark.parametrize("field,value", [
    ("head_sha", sha(9)), ("status", "in_progress"), ("conclusion", "skipped"),
    ("conclusion", "neutral"), ("conclusion", "failure"), ("name", "other"),
])
@pytest.mark.parametrize("index", [0, 1])
def test_unrelated_success_cannot_mask_required_job(revision, field, value, index):
    data = evidence()
    data[checks(revision)]["check_runs"][index][field] = value
    assert check(data)


@pytest.mark.parametrize("field,value", [
    ("head_sha", sha(99)), ("event", "pull_request"), ("status", "queued"),
    ("head_branch", "wrong"), ("conclusion", "failure"), ("conclusion", "skipped"),
])
def test_push_failure_blocks_green_pr(field, value):
    data = evidence()
    data[PUSH]["workflow_runs"][0][field] = value
    assert check(data)


def test_missing_and_truncated_push():
    data = evidence()
    data[PUSH]["workflow_runs"] = []
    with pytest.raises(ValueError):
        check(data)
    data[PUSH]["total_count"] = 0
    assert check(data)


def test_active_update_lock_wins():
    data = evidence()
    data[RULES].append({"type": "update"})
    assert "restriction" in check(data)


def test_base_moves_during_read():
    data = evidence()
    tips = iter([BASE, sha(3)])

    def read(path):
        return {"commit": {"sha": next(tips)}} if path == "branches/main" else data[path]

    assert "changed" in blocker(read, "main", HEAD, ())


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_dequeue_block_escalate_once_recheck_and_release(tmp_path):
    board, (pr,) = queue_of(tmp_path, "42")
    board.factory = replace(board.factory, ci_branches=("main",))
    board.actions.protected_base_wait = lambda *a, **kw: "base red"
    board.poll()
    assert reason(board, "42") == WAIT
    assert not board.actions.merges
    board.now[0] += GRACE
    board.poll()
    board.poll()
    assert len([r for r in needs_attention(board) if r[0] == WAIT]) == 1
    assert len(board.jobs("ci-stale")) == 1
    assert not board.actions.merges
    board.actions.protected_base_wait = lambda *a, **kw: None
    board.poll()
    assert board.actions.merges == [(True, pr.head)]
    assert not [r for r in needs_attention(board) if r[0] == WAIT]


def test_unreadable_evidence_stays_queued(tmp_path):
    board, _ = queue_of(tmp_path, "42")
    board.factory = replace(board.factory, ci_branches=("main",))

    def unread(*args, **kwargs):
        raise OSError("unavailable")

    board.actions.protected_base_wait = unread
    board.poll()
    assert reason(board, "42") == WAIT
    assert not board.actions.merges


def test_overtaking_member_also_rechecks_protection(tmp_path):
    board, (first, second) = queue_of(tmp_path, "1", "2")
    first.ci[first.head] = "pending"
    board.factory = replace(board.factory, ci_branches=("main",))
    board.actions.protected_base_wait = lambda *a, **kw: "branch update restriction active"
    board.poll()
    assert not board.actions.merges
    assert reason(board, second.number) == WAIT


def test_default_policy_does_not_need_push_workflows(tmp_path):
    board, (member,) = queue_of(tmp_path, "42")
    board.actions.protected_base_wait = lambda *a, **kw: "would block"
    board.poll()
    assert board.actions.merges == [(True, member.head)]


@pytest.mark.parametrize("state", ["pending", "failure", "error"])
def test_base_commit_status_still_blocks(state):
    data = evidence()
    data[f"commits/{BASE}/status?per_page=100"] = dict(
        sha=BASE, state=state, total_count=1, statuses=[dict(context="release", state=state)]
    )
    assert check(data)


def test_lock_arriving_during_read_stops_merge():
    data = evidence()
    policy = iter([data[RULES], [{"type": "update"}]])
    assert "restrictions" in blocker(lambda k: next(policy) if k == RULES else data[k], "main", HEAD, ())


@pytest.mark.parametrize("revision", [BASE, HEAD])
@pytest.mark.parametrize("source", ["ruleset", "classic"])
def test_required_check_respects_integration(revision, source):
    data = evidence()
    if source == "ruleset":
        data[RULES][0]["parameters"]["required_status_checks"][0]["integration_id"] = 15
    else:
        data["branches/main"]["protection"] = {
            "required_status_checks": {"checks": [dict(context="build", app_id=15)]}
        }
    for tip in BASE, HEAD:
        data[checks(tip)]["check_runs"][0]["app"] = {"id": 15}
    assert check(data) is None
    job = data[checks(revision)]["check_runs"][0]
    job["app"] = {"id": 34}
    assert check(data)
    del job["app"]
    assert check(data)


@pytest.mark.usefixtures("every_wake_reaches_grok")
@pytest.mark.parametrize("finish", ["ready-for-review", "merge"])
def test_external_approval_observes_protected_target(tmp_path, finish):
    from tests.test_merge_queue_gate import after_board, post_ok

    board = after_board(tmp_path)
    board.factory = replace(board.factory, finish_line=finish, ci_branches=("main",))
    calls = []
    board.actions.protected_base_wait = lambda *a, **kw: calls.append(kw) or "base red"
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    post_ok(board, pr)
    assert calls and calls[-1] == {"base": "main", "head": pr.head}
    assert not board.actions.fast_forwards
    board.now[0] += GRACE + 1
    board.poll()
    board.poll()
    assert not board.actions.fast_forwards
    assert reason(board, "42") == WAIT
    assert len([r for r in needs_attention(board) if r[0] == WAIT]) == 1
    assert len(board.jobs("ci-stale")) == 1
    board.actions.protected_base_wait = lambda *a, **kw: None
    board.poll()
    board.poll()
    assert board.actions.fast_forwards == [("main", pr.head)]
    assert not [r for r in needs_attention(board) if r[0] == WAIT]
