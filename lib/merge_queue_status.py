"""The dispatcher's queue membership and its last observations for Mission Control.

External base waits are observations only. Only ticket_state and needs_attention determine membership. Observations
are disposable, never authorize a merge, and contain no log or comment text.
detail names the workflow runs or checks a CI_BLOCKED wait needs a person for.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence

from lib import epoch, protected_base
from lib.dispatch.constants import STACK_PARENT_CLOSED, UPDATE_CI_WAIT_SECONDS
from lib.dispatch.types import CI_STATUSES, TrackedTicket

MEMBER = f"""
    workflow_state IN ('merge-queue', 'updating', 'waiting-external')
    AND approved_head IS NOT NULL
    AND stuck = 0
    AND NOT EXISTS (
        SELECT 1 FROM needs_attention AS hold
        WHERE hold.repo = ticket_state.repo AND hold.ticket_id = ticket_state.ticket_id
            AND hold.reason = '{STACK_PARENT_CLOSED}'
    )
"""
ORDER = "repo, approved_at, ticket_id"

Key = tuple[str, str]

CI_BLOCKED = ("ci-unread", "ci-stuck")
DETAIL_LIMIT = 300

# Codes from queue decisions, never the free text used for the poll log.
WAITS = {
    "turn": "Waiting for a turn",
    "poll": "Awaiting next poll",
    "unread": "PR unavailable",
    "error": "Poll failed · retrying",
    "base-mismatch": "Check target branch",
    "stack": "Waiting for stack retarget",
    "update": "Waiting for base update",
    "updating": "Updating base",
    "base-ci": "Merge held · check base protection and CI",
    "base-unread": "Base branch unreadable · retrying",
    "mergeability": "Checking mergeability",
    "ci": "Waiting for CI",
    "ci-unread": "GitHub token needs Actions: read",
    "ci-stuck": "CI needs a person",
    "ci-rerun": "Waiting for CI rerun",
    "local-gate": "Local gate not passed",
    "local-gate-failed": "Local gate failed",
    "ci-base-red": "CI failing on base",
    "ci-failed": "CI failed",
    "head-check": "Waiting for the check before review",
    "approval": "New commit needs review",
    "qa": "Waiting for QA",
    "qa-blocked": "QA blocked",
    "evidence": "Reviewing QA evidence",
    "gate-config": "Fix factory.md qa or hold",
    "external": "Waiting for approver",
    "held": "Approval on hold",
    "hold-unread": "Checking hold",
    "overlap": "May share files with first PR",
    "retry": "Retrying merge",
    "disabled": "Automatic merge disabled",
}
BASE = {
    "dirty": "Conflict", "behind": "Behind", "workflow": "CI changed", "mergeable": "Mergeable",
    "checking": "Checking", "blocked": "Blocked", "unknown": "Unknown",
}
UPDATE_STEPS = {
    "queued": "Base update queued", "claimed": "Base update claimed", "running": "Updating base",
    "stale": "Update heartbeat stale", "dead": "Update runner stopped",
}


def _facts(ticket: TrackedTicket | None) -> tuple[str | None, str, str]:
    if ticket is None or not ticket.current_head:
        return None, "unknown", "unknown"
    result = ticket.ci.get(ticket.current_head)
    ci = result.status if result else "missing"
    if ticket.mergeable_state in ("dirty", "behind", "blocked"):
        base = ticket.mergeable_state
    elif result and any(change.kind == "base-workflow" for change in result.stale):
        base = "workflow"
    elif ticket.mergeable is None:
        base = "checking"
    else:
        base = "mergeable" if ticket.mergeable else "blocked"
    return ticket.current_head, ci, base


def record(
    connection: sqlite3.Connection, members: Sequence[sqlite3.Row],
    tickets: Mapping[Key, TrackedTicket], waits: Mapping[Key, str], now: float,
    *, external: Mapping[Key, tuple[str, str]] | None = None,
) -> None:
    """External ships can wait on a protected base without joining the queue."""
    blocked = {key: value for key, value in (external or {}).items()
               if key in tickets and tickets[key].current_head == value[1] and not tickets[key].merged}
    updates = []
    for row in members:
        key = (row["repo"], row["ticket_id"])
        reason = protected_base.WAIT if key in blocked else waits.get(key)
        head, ci, base = _facts(None if reason in ("error", "unread", "base-mismatch") else tickets.get(key))
        if reason is None:
            if head is None:
                reason = "unread"
            elif row["workflow_state"] == "updating":
                reason = "ci" if head != row["update_from_head"] and ci == "pending" else "updating"
            elif row["queue_hold_head"] == head:
                reason = "held"
            elif row["workflow_state"] == "waiting-external":
                reason = "external"
            elif base in ("dirty", "behind", "workflow"):
                reason = "update"
            elif ci == "failure":
                reason = "ci-failed"
            elif ci in ("pending", "missing"):
                reason = "ci"
            else:
                reason = "turn"
        detail = None
        read = tickets[key].ci.get(head) if reason in CI_BLOCKED and head is not None else None
        if read is not None:
            waits_for = ", ".join(read.unsettled)
            detail = "".join(char if char.isprintable() else " " for char in waits_for)[:DETAIL_LIMIT]
        updates.append((*key, row["approve_comment_id"], row["approved_head"], row["workflow_state"],
                        head, ci, base, reason, now, now, detail))
    for key in blocked.keys() - {(row["repo"], row["ticket_id"]) for row in members}:
        approval, approved = blocked[key]
        updates.append((*key, approval, approved, "waiting-external", *_facts(tickets[key]),
                        protected_base.WAIT, now, now, None))
    connection.executemany(
        """
        INSERT INTO merge_queue_observations
            (repo, ticket_id, approval, approved, state, head, ci, base, reason, since, observed_at,
             detail)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (repo, ticket_id) DO UPDATE SET
            approval = excluded.approval, approved = excluded.approved, state = excluded.state,
            head = excluded.head, ci = excluded.ci, base = excluded.base, reason = excluded.reason,
            since = CASE WHEN approval IS excluded.approval AND approved = excluded.approved
                         AND head IS excluded.head
                         AND reason = excluded.reason AND state = excluded.state
                         THEN since ELSE excluded.since END,
            observed_at = excluded.observed_at, detail = excluded.detail
        """, updates,
    )
    orphans = connection.execute(f"""
        SELECT repo, ticket_id FROM merge_queue_observations AS obs WHERE NOT EXISTS (
            SELECT 1 FROM ticket_state
            WHERE ticket_state.repo = obs.repo AND ticket_state.ticket_id = obs.ticket_id AND {MEMBER}
        )
    """).fetchall()
    connection.executemany(
        "DELETE FROM merge_queue_observations WHERE repo = ? AND ticket_id = ?",
        [tuple(key) for key in orphans if tuple(key) not in blocked],
    )


def blocked_ci(connection: sqlite3.Connection, key: Key, head: str | None) -> tuple[str, str] | None:
    """The last queue read's CI wait that only a person can end, and what it needs."""
    row = connection.execute(
        "SELECT reason, detail FROM merge_queue_observations WHERE repo = ? AND ticket_id = ? AND head = ?",
        (*key, head),
    ).fetchone()
    return (row["reason"], row["detail"] or "") if row is not None and row["reason"] in CI_BLOCKED else None


def attach(
    connection: sqlite3.Connection, tables: set[str], columns: set[str],
    tickets: list[tuple[dict, Key]], updates: Mapping[Key, dict], now: float,
) -> None:
    """Attach the real position before UI filtering, including on older, pre-observation databases."""
    if not {"approved_head", "approved_at", "approve_comment_id", "update_failures"} <= columns:
        return
    if "needs_attention" not in tables:
        return
    observations = {}
    if "merge_queue_observations" in tables:
        observations = {
            (row["repo"], row["ticket_id"]): row
            for row in connection.execute("SELECT * FROM merge_queue_observations")
        }
    rows = connection.execute(f"""
        SELECT repo, ticket_id, approved_head, approved_at, approve_comment_id, workflow_state, update_failures
        FROM ticket_state WHERE {MEMBER} ORDER BY {ORDER}
    """).fetchall()
    by_key = {key: ticket for ticket, key in tickets}
    sizes = Counter(row["repo"] for row in rows)
    positions: Counter[str] = Counter()
    for row in rows:
        repo = row["repo"]
        key = (repo, row["ticket_id"])
        positions[repo] += 1
        ticket = by_key.get(key)
        if ticket is None:
            continue
        obs = observations.get(key)
        if obs and (obs["approval"], obs["approved"], obs["state"]) != (
            row["approve_comment_id"], row["approved_head"], row["workflow_state"]
        ):
            obs = None
        reason = obs["reason"] if obs and obs["reason"] in WAITS else "poll"
        if not obs:
            if row["workflow_state"] == "updating":
                reason = "updating"
            elif row["workflow_state"] == "waiting-external":
                reason = "external"
            elif ticket.get("waiting_on"):
                reason = "held"
        label = WAITS[reason]
        if reason == "held" and ticket.get("waiting_on"):
            label = f"Waiting for {ticket['waiting_on']}"
        if reason == "ci-stuck" and obs and obs["detail"]:
            label = f"{label}: {obs['detail']}"
        if reason == "updating":
            job = updates.get(key)
            if job:
                step = UPDATE_STEPS.get(job.get("job_state", "queued"), WAITS[reason])
                label = f"{step} · {job['recipient']}"
            else:
                label = "Waiting for update result"
        approved = epoch.cell(row["approved_at"])
        since = epoch.cell(obs["since"]) if obs else None
        wait = max(0, int(now - since)) if since is not None else None
        ticket["merge_queue"] = {
            "position": positions[repo], "size": sizes[repo],
            "age_seconds": max(0, int(now - approved)) if approved is not None else None,
            "wait_seconds": wait,
            "long_wait": wait is not None and wait >= UPDATE_CI_WAIT_SECONDS,
            "observed_at": epoch.cell(obs["observed_at"]) if obs else None,
            "reason": reason, "label": label,
            "ci": obs["ci"] if obs and obs["ci"] in (*CI_STATUSES, "missing") else "unknown",
            "base": BASE.get(obs["base"], "Unknown") if obs else "Unknown",
            "update_failures": int(row["update_failures"] or 0),
        }
