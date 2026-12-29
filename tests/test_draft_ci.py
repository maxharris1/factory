from dataclasses import replace

import pytest

from lib.dispatch.constants import CI_SILENT_SECONDS, CI_STALE_REASON
from lib.dispatch.types import CIResult, CheckRow, ci_required
from lib.draft_ci import draft_wait_cause, skips_draft_prs
from lib.factory_md import HoldConfig
from lib.project_drift import observe
from tests.merge_queue_support import Board, sha
from tests.test_ci_rerun import stale_rows
from tests.test_project_drift import AS_OF, FILES, _repo, _target
from tests.test_review_before_ci import built_with_ci_pending

SKIP = CheckRow("test (1)", "completed", "skipped")
NEUTRAL = CheckRow("optional", "completed", "neutral")
PASS = CheckRow("preview", "completed", "success")
WAIT = CIResult("pending", checks=(SKIP, NEUTRAL))


def waiting(tmp_path, draft=True, required=()):
    board = Board(tmp_path, ship="merge", hold=HoldConfig(label="held"))
    board.factory = replace(board.factory, start_before_ci=False, ci_required_checks=required)
    snapshot = board.snapshot

    def current(pr, *, fresh=False):
        return replace(snapshot(pr, fresh=fresh), draft=draft, pr_base="main")

    board.snapshot = current
    pr = built_with_ci_pending(board, sha(1))
    pr.labels = ("held",)
    pr.ci[pr.head] = WAIT
    board.ready(pr, pr.head)
    return board, pr


def test_draft_one_alert_then_same_head_recovers_with_hold(tmp_path):
    board, pr = waiting(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 2
    board.poll()
    assert stale_rows(board) == []
    board.now[0] += 2
    board.poll()
    board.poll()
    [(reason, detail)] = stale_rows(board)
    assert reason == CI_STALE_REASON
    for term in ("#42", pr.head[:12], "skipped or neutral", "Owner:", "Enable required checks"):
        assert term in detail
    assert len(board.jobs(reason)) == 1
    assert not board.jobs("review")
    pr.ci[pr.head] = CIResult("success", checks=(PASS,))
    board.poll()
    board.poll()
    assert stale_rows(board) == []
    assert len(board.jobs("review")) == 1
    assert pr.labels == ("held",) and not pr.merged


def test_superseding_head_clears_old_alert(tmp_path):
    board, pr = waiting(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert len(stale_rows(board)) == 1
    pr.push(sha(2), ci="pending")
    board.poll()
    assert stale_rows(board) == []
    assert len(board.jobs(CI_STALE_REASON)) == 1


@pytest.mark.parametrize("draft", [None, False])
def test_only_confirmed_drafts(tmp_path, draft):
    board, _ = waiting(tmp_path, draft=draft)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS + 1
    board.poll()
    assert not stale_rows(board)


@pytest.mark.parametrize("checks,cause", [((PASS,), "not reported"), ((SKIP, PASS), "skipped or neutral")])
def test_unrelated_success_does_not_hide_required_glob(tmp_path, checks, cause):
    required = ("test (*)",)
    board, pr = waiting(tmp_path, required=required)
    pr.ci[pr.head] = ci_required(CIResult("success", checks=checks), required)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert cause in stale_rows(board)[0][1]


@pytest.mark.parametrize("result", [
    replace(WAIT, checks=(SKIP, PASS)), replace(WAIT, observation_complete=False),
    replace(WAIT, checks=(SKIP, CheckRow("unit", "in_progress"))),
    replace(WAIT, checks=(replace(SKIP, run_status="queued"),)),
    replace(WAIT, statuses=(CheckRow("deploy", "queued"),)),
    replace(WAIT, workflow_runs_error="unavailable"), replace(WAIT, unsettled=("approval",)),
    replace(WAIT, pending=("unseen",)), replace(WAIT, status="success"),
])
def test_no_false_alarm(result):
    assert draft_wait_cause(result, ()) is None


WORKFLOW = """on: [pull_request, push]
jobs:
  build:
    if: ${{ !github.event.pull_request.draft || github.event_name == 'push' }}
    runs-on: ubuntu-latest
  test:
    needs: build
    runs-on: ubuntu-latest
"""


def test_project_drift_checks_workflows_at_trusted_revision(tmp_path):
    tmp_path = tmp_path / "repo"
    path = ".github/workflows/check.yml"
    rev = _repo(tmp_path, {**FILES, path: WORKFLOW})
    (tmp_path / path).write_text("on: push")
    result = observe(_target("shop", tmp_path, rev), AS_OF)
    assert [(f.kind, f.subject) for f in result.findings] == [("draft-ci", path)]


@pytest.mark.parametrize("source", [
    WORKFLOW.replace("[pull_request, push]", "push"),
    WORKFLOW.replace("needs: build", "if: always()"),
    WORKFLOW.replace("!github", "github"),
    WORKFLOW.replace("needs: build", "needs: []"),
    "on: [",
])
def test_do_not_infer_unrelated_draft_guards(source):
    assert not skips_draft_prs(source)


@pytest.mark.parametrize("status,checks,alert", [
    (PASS, (), True),
    (CheckRow("deploy", "completed", "pending"), (SKIP,), False),
])
def test_required_check_diagnostics_keep_commit_statuses(tmp_path, status, checks, alert):
    required = ("test (*)",)
    board, pr = waiting(tmp_path, required=required)
    raw = CIResult("success" if alert else "pending", checks=checks, statuses=(status,))
    normalized = ci_required(raw, required)
    assert normalized.status == "pending"
    pr.ci[pr.head] = normalized
    board.poll()
    board.now[0] += CI_SILENT_SECONDS + 1
    board.poll()
    board.poll()
    assert len(stale_rows(board)) == int(alert)
    assert not board.jobs("review") and not pr.merged
