"""The one writer of ticket_state.workflow_state and its ticket_transitions log."""

from __future__ import annotations

import functools
import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

from lib.attention import DEDUPE_DROPPED, LINEAR_BRANCH_HELD
from lib.dispatch.ci_recovery import (
    INACTIVE_CI_STATES,
    active_ci_incidents,
    ci_incident_ends_in_state,
    resolve_ci_incidents,
    retire_main_fix_proof_unavailable,
)
from lib.dispatch.constants import (
    CHECK_UNAVAILABLE_REASON,
    CI_BASE_RED,
    CI_INFRA_BLOCKED_REASON,
    CI_SILENT_REASON,
    CI_STALE_REASON,
    OK_COVERED_STATES,
    OK_WITHOUT_APPROVE,
    TERMINAL_STATES,
    UNREGISTERED_REVIEW,
    UPDATE_CI_WAIT_REASON,
)


TRANSITIONS_JSON = Path(__file__).resolve().parents[2] / "model" / "transitions.json"


@functools.lru_cache(maxsize=1)
def load_model_states() -> frozenset[str]:
    data = json.loads(TRANSITIONS_JSON.read_text(encoding="utf-8"))
    return frozenset(data["states"])


@functools.lru_cache(maxsize=1)
def load_model_transitions() -> frozenset[tuple[str, str]]:
    data = json.loads(TRANSITIONS_JSON.read_text(encoding="utf-8"))
    return frozenset((pair[0], pair[1]) for pair in data["transitions"])


# Option B supplement (#4233#issuecomment-7556211109): edges emitted by live
# dispatcher callers not yet exported in model/transitions.json.
_UNMODELED_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    # lib/dispatch/holds.py:474
    (("awaiting-ok",), ("building",), ("hold-changes",)),
    # lib/dispatch/holds.py:284
    (("review", "merge-queue", "waiting-external"), ("awaiting-ok",), ("hold-gate",)),
    # lib/dispatch/holds.py:369
    (("building", "ship"), ("fixing",), ("held-base-update",)),
    # lib/dispatch/ship.py:279,305
    (("awaiting-ok", "building", "merge-queue", "waiting-external"), ("ship",), ("ship-intent", "ship-hold", "ship-capped")),
    # lib/dispatch/ship.py:672
    (("building",), ("handed-off",), ("handoff-reconcile",)),
    # lib/dispatch/ship.py:683
    (("building", "review"), ("merge-queue", "waiting-external", "handed-off"), ("ship-state",)),
    (("awaiting-ok", "merge-queue"), ("waiting-external",), ("ship-state",)),
    (("merge-queue",), ("handed-off",), ("ship-state",)),
    (("waiting-external",), ("merge-queue",), ("ship-state",)),
    # lib/dispatch/ship.py:896
    (("ship",), ("fixing",), ("ship-discard",)),
    # lib/dispatch/plan.py:372,403 (enters stuck) and lib/dispatch/retry.py:325,511,596
    (("stuck",), ("plan-check", "waiting-max"), ("retry",)),
    (
        (
            "building", "review", "fixing", "awaiting-ok", "waiting-external",
            "ship", "capped", "blocked", "handed-off", "waiting-max", "stuck",
        ),
        ("planning",),
        ("retry",),
    ),
    (
        (
            "planning", "review", "fixing", "awaiting-ok", "waiting-external",
            "ship", "capped", "blocked", "handed-off", "stuck",
        ),
        ("building",),
        ("retry",),
    ),
    (("planning", "plan-check", "waiting-external", "stuck"), ("review",), ("retry",)),
    (("planning", "plan-check", "building", "ship", "blocked", "stuck"), ("fixing",), ("retry",)),
    (
        (
            "planning", "plan-check", "building", "review",
            "updating", "merge-queue", "waiting-external",
            "capped", "blocked", "handed-off", "waiting-max", "stuck",
        ),
        ("awaiting-ok",),
        ("retry",),
    ),
    (
        (
            "planning", "plan-check", "building", "review", "fixing",
            "awaiting-ok", "ship",
            "capped", "blocked", "handed-off",
        ),
        ("updating",),
        ("retry",),
    ),
    (
        (
            "planning", "plan-check", "building", "review", "waiting-external",
            "capped", "blocked", "handed-off", "waiting-max", "stuck",
        ),
        ("merge-queue",),
        ("retry",),
    ),
    (
        (
            "planning", "plan-check", "building", "review",
            "awaiting-ok", "merge-queue",
            "capped", "blocked", "handed-off", "waiting-max", "stuck",
        ),
        ("waiting-external",),
        ("retry",),
    ),
    # lib/dispatch/questions.py:313
    (
        (
            "intake", "refused", "planning", "merge-queue", "waiting-external",
            "ship", "capped", "handed-off", "post-merge", "stuck",
        ),
        ("waiting-max",),
        ("t5-questions",),
    ),
    # lib/dispatch/questions.py:543,664
    (
        ("waiting-max",),
        (
            "intake", "planning", "plan-check", "awaiting-ok", "merge-queue",
            "waiting-external", "ship", "capped", "blocked", "stuck",
        ),
        ("t5-ci-handoff-answers", "t5-answers"),
    ),
    # lib/dispatch/qa.py:1174
    (("merge-queue", "waiting-external"), ("waiting-max",), ("waiting-max-qa",)),
    (("waiting-max",), ("awaiting-ok", "merge-queue", "waiting-external"), ("qa-waived",)),
    # lib/dispatch/merge_queue.py:303
    (("merge-queue",), ("waiting-external",), ("update-settled",)),
    (("waiting-external",), ("merge-queue",), ("update-settled",)),
    # lib/dispatch/merge_queue.py:1313
    (("intake", "questions", "refused", "post-merge"), ("abandoned",), ("closed-unmerged",)),
    # lib/dispatch/core.py:560
    (
        (
            "intake", "refused", "review", "fixing",
            "waiting-external", "awaiting-ok", "ship", "capped", "blocked", "post-merge", "stuck",
        ),
        ("planning", "building"),
        ("set-state",),
    ),
    (("building", "waiting-max"), ("planning",), ("set-state",)),
    (("planning",), ("building",), ("set-state",)),
    (("intake", "questions", "refused", "waiting-external", "post-merge"), ("review",), ("set-state",)),
    (("building", "ship"), ("fixing",), ("set-state",)),
    # lib/dispatch/rebase.py _queue_port_recovery
    (("intake", "building", "questions", "refused", "ship"), ("fixing",), ("rebase-queued",)),
    (("building", "stuck"), ("plan-check",), ("set-state",)),
    # lib/dispatch/tracking.py:106
    (("intake", "questions", "refused", "abandoned"), ("done",), ("terminal",)),
    (
        (
            "intake", "questions", "refused", "abandoned", "planning", "plan-check",
            "building", "review", "updating", "merge-queue",
            "handed-off-externally", "post-merge",
        ),
        ("handed-off",),
        ("terminal",),
    ),
    # lib/dispatch/tracking.py:223
    (("intake", "questions", "refused", "abandoned", "done", "post-merge"), ("merged",), ("enter-merged",)),
    # lib/dispatch/jobs.py:235
    (("intake", "questions", "refused", "post-merge"), ("abandoned",), ("t5-abandoned",)),
    # lib/dispatch/jobs.py:283
    (
        ("planning", "plan-check", "building", "review", "updating", "merge-queue", "post-merge"),
        ("handed-off",),
        ("answers-handoff",),
    ),
    # lib/dispatch/linear_states.py:367
    (("post-merge",), ("abandoned",), ("linear-canceled",)),
    # lib/dispatch/merge_queue.py _leave_queue_uncovered
    (("merge-queue", "waiting-external"), ("capped",), ("uncovered-head",)),
    (("waiting-external",), ("review",), ("uncovered-head",)),
    # lib/dispatch/verdict/t3.py:297,394 and lib/dispatch/verdict/repeat.py:497
    (("merge-queue", "waiting-external", "ship"), ("capped",), ("t3",)),
    (("ship",), ("fixing",), ("t3",)),
    (("merge-queue", "waiting-external", "ship"), ("waiting-max",), ("t3-unsat", "t3-repeat")),
)


def _build_unmodeled_transitions() -> Mapping[tuple[str, str], frozenset[str]]:
    merged: dict[tuple[str, str], set[str]] = {}
    for from_states, to_states, sources in _UNMODELED_RULES:
        for from_state in from_states:
            for to_state in to_states:
                merged.setdefault((from_state, to_state), set()).update(sources)
    return MappingProxyType({edge: frozenset(sources) for edge, sources in merged.items()})


UNMODELED_DISPATCH_TRANSITIONS: Mapping[tuple[str, str], frozenset[str]] = (
    _build_unmodeled_transitions()
)


def is_allowed_transition(
    from_state: str,
    to_state: str,
    *,
    source: str | None = None,
) -> bool:
    """Return whether (from_state, to_state) is allowed by the TLC model or source supplement."""
    edge = (from_state, to_state)
    if edge in load_model_transitions():
        return True
    if source is None:
        return False
    return source in UNMODELED_DISPATCH_TRANSITIONS.get(edge, ())


def record_handoff_approval(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    comment_id: str,
    approved_head: str,
    review_round: int,
) -> None:
    connection.execute(
        """
        INSERT INTO handoff_approvals (
            repo, ticket_id, comment_id, approved_head, review_round
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (repo, ticket_id) DO UPDATE SET
            comment_id = excluded.comment_id,
            approved_head = excluded.approved_head,
            review_round = excluded.review_round
        """,
        (repo.lower(), ticket_id, comment_id, approved_head, review_round),
    )


def write_workflow_state(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    state: str,
    *,
    source: str,
    at: float,
    also: Mapping[str, object] | None = None,
    guard: str | None = None,
    guard_args: Sequence[object] = (),
    insert: Mapping[str, object] | None = None,
) -> bool:
    started_tx = not connection.in_transaction
    if started_tx:
        connection.execute("BEGIN IMMEDIATE")
    key = (repo.lower(), ticket_id)
    row = connection.execute(
        "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
        key,
    ).fetchone()
    if row is None and insert is None:
        return False
    if (
        row is not None
        and guard is not None
        and connection.execute(
            f"SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ? AND ({guard})",
            (*key, *guard_args),
        ).fetchone()
        is None
    ):
        return False
    prior = None if row is None else row[0]
    if (
        prior is not None
        and prior != state
        and not is_allowed_transition(prior, state, source=source)
    ):
        if started_tx:
            connection.rollback()
        raise ValueError(
            f"disallowed workflow transition {prior!r} -> {state!r} (source={source!r})"
        )
    cleared_stop = False
    if state in INACTIVE_CI_STATES:
        incidents = [
            incident for incident in active_ci_incidents(connection, key)
            if ci_incident_ends_in_state(incident, state)
        ]
        cleared_stop = resolve_ci_incidents(connection, key, incidents, at)
    if row is None:
        assert insert is not None
        columns = {**insert, "workflow_state": state}
        connection.execute(
            f"""
            INSERT INTO ticket_state (repo, ticket_id, {", ".join(columns)})
            VALUES (?, ?, {", ".join("?" for _ in columns)})
            """,
            (*key, *columns.values()),
        )
    else:
        updates = {"workflow_state": state, **(also or {})}
        if "paused_question_id" in updates:
            updates.setdefault("paused_ci_state", None)
            updates.setdefault("paused_evidence_state", None)
            updates.setdefault("paused_qa_state", None)
        if cleared_stop and "external_from_stuck" in updates:
            updates["external_from_stuck"] = 0
        written = connection.execute(
            f"""
            UPDATE ticket_state SET {", ".join(f"{name} = ?" for name in updates)}
            WHERE repo = ? AND ticket_id = ?
            """,
            (*updates.values(), *key),
        ).rowcount
        if not written:
            return False
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'handoff_approvals'"
        ).fetchone()
        is not None
    ):
        connection.execute(
            "DELETE FROM handoff_approvals WHERE repo = ? AND ticket_id = ?",
            key,
        )
    if prior == "merge-queue" and state != "merge-queue" and "queue_hold_head" not in (also or {}):
        if any(
            str(col[1]) == "queue_hold_head"
            for col in connection.execute("PRAGMA table_info(ticket_state)").fetchall()
        ):
            connection.execute(
                "UPDATE ticket_state SET queue_hold_head = NULL WHERE repo = ? AND ticket_id = ?",
                key,
            )
    if state in TERMINAL_STATES:
        connection.execute("DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ?", key)
        connection.execute("DELETE FROM ci_silence WHERE repo = ? AND ticket_id = ?", key)
        connection.execute("DELETE FROM ci_stale WHERE repo = ? AND ticket_id = ?", key)
        connection.execute(
            "DELETE FROM ci_reruns WHERE repo = ? AND ticket_id = ? AND outcome = ?",
            (*key, CI_BASE_RED),
        )
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason IN (?, ?, ?, ?, ?)",
            (
                *key, CHECK_UNAVAILABLE_REASON, CI_SILENT_REASON, CI_INFRA_BLOCKED_REASON, CI_STALE_REASON,
                LINEAR_BRANCH_HELD,
            ),
        )
        retire_main_fix_proof_unavailable(connection, key, at, reason=f"ticket-{state}")
    if state in TERMINAL_STATES or state in OK_COVERED_STATES:
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (*key, OK_WITHOUT_APPROVE),
        )
    if prior != state:
        if prior == "updating":
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, UPDATE_CI_WAIT_REASON),
            )
        if prior == "review":
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, UNREGISTERED_REVIEW),
            )
        if prior is not None:
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, DEDUPE_DROPPED),
            )
        connection.execute(
            """
            INSERT INTO ticket_transitions (
                repo, ticket_id, from_state, to_state, at, source
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*key, prior, state, at, source),
        )
    return True
