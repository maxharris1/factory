"""Dispatcher constants shared across lib/dispatch modules."""

from __future__ import annotations

import re
from typing import Final, Literal, get_args


GITHUB_STATE_LABEL_PREFIX = "orch:state/"
# merged and done are absorbing (#108): no later write moves a ticket out.
FINISHED_STATES = ("merged", "done")
TERMINAL_STATES = frozenset({"merged", "done", "refused", "abandoned"})
CI_INFRA_WAIT = "ci-infra-wait"
CI_RERUN: Final = "ci-rerun"
CI_BASE_RED: Final = "ci-base-red"
CIHold = Literal["ci-rerun", "ci-base-red"]
OkReading = Literal["hold-ok", "hold-ok-other-head", "ok-no-hold", "rejected-hold-ok-author"]
OK_OUTCOMES: tuple[OkReading, ...] = get_args(OkReading)
OK_UNREAD: Final = "unread"
# #1419: states where an APPROVE already covers the head or the factory let go,
# so an ok-no-hold there needs no note.
OK_COVERED_STATES = ("awaiting-ok", "merge-queue", "updating", "handed-off")
OK_WITHOUT_APPROVE: Final = "ok-without-approve"
LOCAL_GATE_WAITING: Final = "local-gate-waiting"
LOCAL_GATE_UNFIXED: Final = "local-gate-failed"
PRE_READY_WAITING: Final = "pre-ready-waiting"
HEAD_CHECK_WAITS = {"pre_ready": PRE_READY_WAITING, "local_gate": LOCAL_GATE_WAITING}
CHECK_UNAVAILABLE_REASON = "check-unavailable"
CI_BEHIND_BASE_WORKFLOW: Final = "ci-behind-base-workflow"
CI_WAIT_REASONS = (
    "ci-pending", "approved-ci-pending", CI_RERUN, CI_INFRA_WAIT, CI_BASE_RED, LOCAL_GATE_WAITING,
    LOCAL_GATE_UNFIXED, PRE_READY_WAITING, CI_BEHIND_BASE_WORKFLOW,
)
CI_RERUN_SETTLE_SECONDS = 900.0
OWN_CLOSE_SETTLE_SECONDS = 60.0
CI_INFRA_WAIT_SECONDS = 1800.0
CI_STALE_SECONDS = 7200.0
CI_STALE_REASON = "ci-stale"
CI_PENDING_DIRTY = "ci-pending-dirty"
REVIEW_HELD_SECONDS = 21600.0
STACK_PARENT_CLOSED = "stack-parent-closed"
CI_INFRA_BLOCKED_REASON = "ci-infra-blocked"
# #615: how long a ready on a CI base waits with no check run and no commit
# status on its head before the ticket needs attention as ci-silent.
CI_SILENT_SECONDS = 600.0
CI_SILENT_REASON = "ci-silent"
CI_NEVER_STARTED = "ci-never-started"
UNANNOUNCED_AFTER_CAP = "unannounced-head-after-cap"
CI_RERUN_REFUSED = "ci-rerun-refused"
UNREGISTERED_REVIEW: Final = "unregistered-review"
MAIN_FIX_PROOF_UNAVAILABLE = "main-fix-proof-unavailable"
MAIN_FIX_PROOF_READ_ERROR_TRIGGER = "main-fix-proof-read-error"
ORCHESTRATOR = "grok-bot"
# #170: the kinds a worker bot's App login may post once the switch is on.
WORKER_KINDS = frozenset({"plan", "questions", "ready", "verdict", "stuck"})
_NOT_FINISHED = "COALESCE(workflow_state, '') NOT IN ('merged', 'done')"
# #108 (#42 N4): states where no bot is working and no person is waiting on
# the factory. Their tickets are read once every STOPPED_POLL_SECONDS.
STOPPED_STATES = ("handed-off", "capped", "blocked", "refused")
HANDED_OFF_EXTERNALLY = "handed-off-externally"
NOT_STARTED = (None, "intake", "refused", "questions")
SETTLE_CLEARS = {
    "stuck": 0,
    "stuck_reason": None,
    "stuck_source_comment_id": None,
    "stuck_wake_job_id": None,
    "paused_action": None,
    "paused_recipient": None,
    "paused_head": None,
    "paused_generation": None,
    "paused_question_id": None,
    "reopen_hold": None,
}
PAUSE_CLEARS = {
    "paused_action": None,
    "paused_recipient": None,
    "paused_head": None,
    "paused_generation": None,
    "paused_question_id": None,
    "paused_question_text": None,
    "paused_plan_text": None,
    "paused_evidence_state": None,
    "paused_qa_state": None,
}
# #130: an approved ticket on a finish_line: merge project stays watched,
# polled every cycle, until its PR merges or closes.
WATCHED_STATES = ("merge-queue", "updating")
UPDATE_FAILURES_TO_STOP = 2
# Base updates one ticket may need since its last retry, because the base kept
# moving, before it stops for its owner. Each costs a builder job and a CI run.
STALE_UPDATES_TO_STOP = 5
BASE_UNREAD_SECONDS = 1800.0
BASE_UNREAD_REASON = "base-unread"
UPDATE_READY_GRACE_SECONDS = 600.0
UPDATE_CI_WAIT_SECONDS = 1800.0
UPDATE_CI_WAIT_REASON = "update-ci-wait"
# #255: how long a ready on a conflicting PR waits for any check run on its
# head before the dispatcher queues a merge-only base update.
BASE_UPDATE_GRACE_SECONDS = 120.0
STOPPED_POLL_SECONDS = 300
MERGED_BEFORE_HANDOFF = "merged before handoff"
LINEAR_HANDOFF_QUERY = "orch:v1 kind=brief OR orch:v1 kind=go"
REVISE_ROUND_STATES = ("review", "awaiting-ok")
APPROVE_ROUND_STATES = (*REVISE_ROUND_STATES, "fixing", "merge-queue", "waiting-external", "ship")
FIX_REPLAY_STATES: frozenset[str] = frozenset({"building", "fixing", "awaiting-ok"})
GROK_WAKE_REASONS = (
    "blocked",
    "capped",
    "refused",
    "stuck",
    "unparsed",
    "ship-failed",
    "rejected",
    "stale",
    "done",
    "awaiting-ok",
    "go-not-from-approver",
    "qa-failed",
    "qa-env-failed",
    "qa-skill-drift",
    "qa-evidence-revise",
    "ci-rerun-refused",
    STACK_PARENT_CLOSED,
    CI_STALE_REASON,
    UPDATE_CI_WAIT_REASON,
    MAIN_FIX_PROOF_UNAVAILABLE,
)
GROK_WAKE_SKIP = frozenset({"done", "refused", "rejected", "unparsed", "stale"})
ORCHESTRATOR_COMMAND_KINDS = frozenset({"retry", "rebase", "answers", "go"})
SIZE_APPROVAL_STALE: Final = "size-approval-stale"
CORE_KINDS = ("go", "plan", "ready", "retry", "rebase")
REJECTED_QA_NO_SCENARIOS: Final = "rejected-qa-no-scenarios"
RETRY_REJECTION_NOTES = {
    "rejected-retry-author": (
        "a retry must come from grok-bot as orchestrator, and from a listed approver"
        " (approver_logins, or approver_linear_users on Linear) while that list is set"
    ),
    "rejected-retry-no-reason": "a retry needs Max's reason in the comment body",
    "rejected-retry-not-stuck": "the ticket is not stuck; nothing to retry",
    "rejected-retry-job-active": (
        "a job is already queued, running, or still releasing its slot for the ticket;"
        " nothing to retry"
    ),
    "rejected-retry-stopped": "the retry comment predates the approver stop",
    "rejected-retry-over-cap": (
        "the ticket has reached its review round cap; approve an extra round with go"
        " instead of retrying"
    ),
    "rejected-retry-no-head": "the ticket has no PR head for the replayed job",
    "rejected-retry-not-approved": (
        "the ticket no longer has an active merge-queue approval to update"
    ),
    "rejected-retry-not-conflicting": (
        "the current PR head no longer needs a conflict base update"
    ),
    "rejected-retry-already-repaired": (
        "the current PR head already has a conflict base update; push a new head before retrying"
    ),
    "rejected-retry-attempt-limit": (
        "ordinary QA reruns at this head are used up after two attempts; push a new head."
        " A primary recovery applies only if this head has not had one and the latest run"
        " is a held workspace refusal before attempt 3"
    ),
    REJECTED_QA_NO_SCENARIOS: (
        "the ticket has no live QA scenarios to run; add QA scenarios before re-running QA"
    ),
}
REBASE_REJECTION_NOTES = {
    "rejected-rebase-author": (
        "a rebase must come from grok-bot as orchestrator or from a login in approver_logins"
    ),
    "rejected-rebase-no-pr": "the ticket has no PR head to rebase",
    "rejected-rebase-state": (
        "the ticket is not in review, fixing, awaiting-ok, capped, handed-off,"
        " merge-queue or waiting-external; nothing to rebase"
    ),
    "rejected-rebase-job-active": (
        "a job is already queued or running for the ticket; nothing to rebase"
    ),
}
APPROVE_REJECTION_NOTES = {
    "rejected-approve-no-ac": (
        "verdict=APPROVE needs ac=met; the review is given back so the reviewer"
        " can post ac=met or verdict=REVISE with ac=unmet"
    ),
    "rejected-approve-ac-unmet": (
        "verdict=APPROVE with ac=unmet; the review is given back so the reviewer"
        " can post verdict=REVISE with ac=unmet"
    ),
    "rejected-approve-writer": (
        "the approving harness started writing this ticket before it reviewed it, so its"
        " approval does not count; the review goes to a harness that has not"
    ),
    "rejected-approve-open-blocking": (
        "verdict=APPROVE lists an open [blocking] item; the review is given back"
        " so the reviewer can post verdict=REVISE or close the item"
    ),
    "rejected-evidence-check-job": (
        "qa-evidence review jobs and check=qa-evidence verdicts must match at"
        " the job's head and round"
    ),
}
SETTLE_FAILURES_TO_WAKE = 3
STUCK_WAKE_FAILURE_LIMIT = 2
_QUESTIONS_HEADING = re.compile(
    r"(?:#{1,6}\s*)?(?:\*\*)?questions(?::\*\*|\*\*:?|:)?(?:\s+(?P<rest>.*))?",
    re.IGNORECASE,
)
_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_FENCE_OPEN = re.compile(r" {0,3}(?P<fence>`{3,}(?=[^`]*$)|~{3,})")
_NO_QUESTIONS = frozenset({"none", "n/a", "no questions"})


SHIP_ERROR_LIMIT = 240
POLL_ERROR_LIMIT = 500
POLL_ERROR_STREAK = 3
POLL_ERROR_RETENTION_SECONDS = 7 * 86400
PR_DIFF_RETRY_SECONDS = 600
HARNESS_WORK = "recipient NOT IN ('grok', 'qa')"
_UNVERIFIED_HANDOFF = f"""
    jobs.state = 'done' AND jobs.{HARNESS_WORK}
    AND jobs.handoff_comment_id IS NOT NULL
    AND jobs.finished_at IS NOT NULL AND jobs.finished_at < ?
    AND NOT EXISTS (
        SELECT 1 FROM job_events AS event
        WHERE event.job_id = jobs.id
          AND event.event IN ('handoff-verified', 'handoff-unverified')
    )
"""
_ABANDONED_JOB_DETAIL = "the ticket is abandoned; nothing more starts for it"
# #109: tickets out of the poll loop read per poll to verify a late handoff.
OFF_LOOP_VERIFY_READS = 5


POLL_ERROR_FRAMES = 10
POLL_ERROR_DETAIL_LIMIT = 4000
