"""Module functions shared by the dispatcher's mixins: trust, rounds, handoff text, states."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import zlib
from collections.abc import Callable, Collection, Iterable, Mapping
from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal

from lib import exposure, live_settings, venue_routing
from lib.device_pool import free_slots, placement_blocked, slots_in_use
from lib.dispatch.constants import (
    OWN_CLOSE_SETTLE_SECONDS,
    _FENCE_OPEN,
    _LIST_MARKER,
    _NO_QUESTIONS,
    _QUESTIONS_HEADING,
)
from lib.dispatch.types import (
    CIResult,
    Comment,
    FailedCheck,
    RoundGrant,
    RouterPicks,
    ShipError,
    TrackedTicket,
)
from lib.factory_md import DEFAULT_CAPABILITY_MAX_AGE_SECONDS, FactoryConfig, family_findings
from lib.feeder_gates import (
    GateLines,
    is_source_issue_closed_reason,
    matches_at_or_under,
    parse_gate_lines,
)
from lib.handoff import HandoffError, matching_head as _matching_head, parse_comment, repeat_id
from lib.queue import RECIPIENTS, Job, job_venue
from lib.role_router import (
    Candidate,
    Draw,
    DrawRole,
    GuardFacts,
    HarnessShares,
    KNOWN_HARNESSES,
    RoutingConfig,
    RoutingError,
    Sample,
    ShareTable,
    SlotSource,
    TicketFacts,
    _skip_reason,
    build_role_for_ticket_type,
    central_routing,
    draw,
    family_for,
    parse_sample,
    resolve_slot,
    sample_json,
    slot_pool,
)
from lib.schema import HARNESSES
from lib.ticket_type import ticket_type_of


def _spread(repo: str, ticket_id: str) -> int:
    return zlib.crc32(f"{str(repo).lower()}#{ticket_id}".encode())


def _scope(repo: str, ticket_id: str) -> str:
    return f"{repo.lower()}\x1f{ticket_id}"


def _evidence_check_dedupe_key(
    repo: str, ticket_id: str, head: str, review_round: int, report_id: str
) -> str:
    return f"review:{_scope(repo, ticket_id)}:{head}:r{review_round}:qa-{report_id}"


def _is_evidence_check_approve(fields: Mapping[str, str]) -> bool:
    return (
        fields.get("kind") == "verdict"
        and fields.get("verdict") == "APPROVE"
        and fields.get("check") == "qa-evidence"
    )


def _is_nonblocking_evidence_verdict(
    ticket: TrackedTicket, fields: Mapping[str, str]
) -> bool:
    return (
        fields.get("kind") == "verdict"
        and fields.get("check") == "qa-evidence"
        and (ticket.factory.qa is None or ticket.factory.qa.gate != "block")
    )


def _is_report_evidence_job(action: str, detail: str | None) -> bool:
    return (
        action == "review"
        and _detail_field(detail, "source") == "qa-evidence"
        and _detail_field(detail, "qa_gate") == "report"
    )


def _evidence_job_owns_handoff(
    connection: sqlite3.Connection, repo: str, ticket_id: str, comment_id: str
) -> bool:
    rows = connection.execute(
        """
        SELECT detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ?
          AND action = 'review' AND handoff_comment_id = ?
        """,
        (repo.lower(), ticket_id, comment_id),
    ).fetchall()
    return any(_detail_field(row["detail"], "source") == "qa-evidence" for row in rows)


def _evidence_job_mismatch(job: sqlite3.Row | None, fields: Mapping[str, str]) -> bool:
    is_evidence_verdict = fields.get("check") == "qa-evidence"
    is_evidence_job = job is not None and _detail_field(job["detail"], "source") == "qa-evidence"
    if is_evidence_verdict != is_evidence_job:
        return True
    if not is_evidence_verdict:
        return False
    assert job is not None
    job_round = _detail_round_number(job["detail"])
    return (
        _matching_head(fields.get("head") or "", job["head"]) is None
        or job_round is None
        or _round_number(fields.get("round")) != job_round
    )


def _retire_superseded_approves(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    revise_comment: Comment,
    round_number: int,
    now: float,
) -> None:
    repo = ticket.repo.lower()
    revise_order = _comment_order(revise_comment)
    revise_head = parse_comment(revise_comment.body).as_dict().get("head") or ticket.current_head or ""
    for item in ticket.comments:
        if _comment_order(item) >= revise_order:
            continue
        try:
            fields = parse_comment(item.body).as_dict()
        except HandoffError:
            continue
        if (
            fields.get("kind") == "verdict"
            and fields.get("verdict") == "APPROVE"
            and fields.get("check") != "qa-evidence"
            and _round_number(fields.get("round")) == round_number
        ):
            outcome = "superseded-approve"
            connection.execute(
                "DELETE FROM ship_holds WHERE repo = ? AND ticket_id = ? AND approve_comment_id = ?",
                (repo, ticket.ticket_id, item.id),
            )
        elif (
            fields.get("kind") == "ready"
            and _matching_head(fields.get("head") or "", revise_head) is not None
        ):
            outcome = "stale-ready-verdict"
        else:
            continue
        connection.execute(
            """
            INSERT OR IGNORE INTO handled_comments (
                repo, ticket_id, comment_id, outcome
            ) VALUES (?, ?, ?, ?)
            """,
            (repo, ticket.ticket_id, item.id, outcome),
        )
        connection.execute(
            "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
            (repo, ticket.ticket_id, item.id),
        )
        connection.execute(
            "INSERT OR IGNORE INTO handled_times VALUES (?, ?, ?, ?)",
            (repo, ticket.ticket_id, item.id, now),
        )


def grant_open(
    connection: sqlite3.Connection, ticket: TrackedTicket, grant: RoundGrant, open_stop: str | None
) -> bool:
    if grant.released_by == "engine" and grant.trigger.id != open_stop:
        return False
    return (
        connection.execute(
            "SELECT 1 FROM review_events WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
            (ticket.repo.lower(), ticket.ticket_id, grant.key),
        ).fetchone()
        is None
    )


def action_pull_number(ticket: TrackedTicket) -> str | None:
    number = ticket.pr_number
    if number is None and ticket.factory.tickets == "github":
        number = ticket.ticket_id
    return number


def source_issue_closed(connection: sqlite3.Connection, ticket: TrackedTicket) -> bool:
    """Whether the feeder retired this ticket's row because its issue closed under the open PR."""
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'feeder_items'"
    ).fetchone():
        return False
    row = connection.execute(
        """
        SELECT waiting_reason FROM feeder_items
        WHERE repo = ? AND ticket_id = ? AND tracker = 'github' AND state = 'abandoned'
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    return row is not None and is_source_issue_closed_reason(row["waiting_reason"] or "")


def own_close_at_head(
    connection: sqlite3.Connection, ticket: TrackedTicket
) -> tuple[str, float | None] | None:
    row = connection.execute(
        "SELECT own_close_head, own_close_step, own_close_at FROM ticket_state "
        "WHERE repo = ? AND ticket_id = ?",
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    if row is None or row[0] is None or _matching_head(row[0], ticket.current_head) is None:
        return None
    binding = _ci_restart_matches(connection, ticket.repo, ticket.ticket_id, str(row[0]))
    if binding and not any(_pull_matches(pull, ticket) for _stored, _phase, pull in binding):
        return None
    return row[1], row[2]


def own_close_holds(record: tuple[str, float | None] | None, now: float) -> bool:
    if record is None:
        return False
    step, at = record
    return step == "closing" or (at is not None and now - at < OWN_CLOSE_SETTLE_SECONDS)


def _ci_restart_matches(
    connection: sqlite3.Connection, repo: str, ticket_id: str, head: str
) -> list[tuple[str, str, str | None]]:
    rows = connection.execute(
        "SELECT head, phase, pull FROM ci_head_restart WHERE repo = ? AND ticket_id = ?",
        (repo.lower(), ticket_id),
    ).fetchall()
    return [
        (str(row[0]), str(row[1]), None if row[2] is None else str(row[2]))
        for row in rows
        if _matching_head(str(row[0]), head) is not None
    ]


def _pull_matches(pull: str | None, ticket: TrackedTicket) -> bool:
    number = action_pull_number(ticket)
    return pull is None or number is None or pull == number


def restart_owned_by_other_pull(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> bool:
    matches = _ci_restart_matches(connection, ticket.repo, ticket.ticket_id, head)
    if not matches:
        return False
    return not any(_pull_matches(pull, ticket) for _stored, _phase, pull in matches)


def ci_restart_phase(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> str | None:
    phases = [
        phase
        for _stored, phase, pull in _ci_restart_matches(
            connection, ticket.repo, ticket.ticket_id, head
        )
        if _pull_matches(pull, ticket)
    ]
    if not phases:
        return None
    if "reopened" in phases:
        return "reopened"
    if "closed" in phases:
        return "closed"
    return phases[0]


def unlanded_close_heads(
    connection: sqlite3.Connection, ticket: TrackedTicket
) -> list[str]:
    rows = connection.execute(
        """
        SELECT head, landed, pull FROM ci_head_restart
        WHERE repo = ? AND ticket_id = ? AND phase = 'closing'
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchall()
    heads: list[str] = []
    for row in rows:
        if row[1] != 0:
            continue
        pull = None if row[2] is None else str(row[2])
        if not _pull_matches(pull, ticket):
            continue
        heads.append(str(row[0]))
    return heads


def clear_restart_landed(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> None:
    repo = ticket.repo.lower()
    for stored, phase, _pull in _ci_restart_matches(connection, repo, ticket.ticket_id, head):
        if phase != "closing":
            continue
        connection.execute(
            """
            UPDATE ci_head_restart SET landed = NULL
            WHERE repo = ? AND ticket_id = ? AND head = ? AND phase = 'closing'
            """,
            (repo, ticket.ticket_id, stored),
        )
    connection.commit()


def note_close_missed(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> None:
    repo = ticket.repo.lower()
    for stored, phase, _pull in _ci_restart_matches(connection, repo, ticket.ticket_id, head):
        if phase != "closing":
            continue
        connection.execute(
            """
            UPDATE ci_head_restart SET landed = 0
            WHERE repo = ? AND ticket_id = ? AND head = ? AND phase = 'closing'
            """,
            (repo, ticket.ticket_id, stored),
        )
    connection.commit()


def preserve_finished_own_close(
    connection: sqlite3.Connection, repo: str, ticket_id: str, at: float
) -> None:
    row = connection.execute(
        """
        SELECT own_close_head, own_close_step, own_close_at FROM ticket_state
        WHERE repo = ? AND ticket_id = ?
        """,
        (repo.lower(), ticket_id),
    ).fetchone()
    if row is None or row[0] is None or row[1] != "reopened":
        return
    head = str(row[0])
    when = float(row[2]) if row[2] is not None else at
    matched = _ci_restart_matches(connection, repo, ticket_id, head)
    if any(phase == "reopened" for _stored, phase, _pull in matched):
        return
    if not matched:
        connection.execute(
            """
            INSERT INTO ci_head_restart (repo, ticket_id, head, phase, at)
            VALUES (?, ?, ?, 'reopened', ?)
            """,
            (repo.lower(), ticket_id, head, when),
        )
        return
    for stored, _phase, _pull in matched:
        connection.execute(
            """
            UPDATE ci_head_restart SET phase = 'reopened', at = ?
            WHERE repo = ? AND ticket_id = ? AND head = ? AND phase != 'reopened'
            """,
            (when, repo.lower(), ticket_id, stored),
        )


def preserve_finished_own_closes(connection: sqlite3.Connection, at: float) -> None:
    rows = connection.execute(
        """
        SELECT repo, ticket_id FROM ticket_state
        WHERE own_close_step = 'reopened' AND own_close_head IS NOT NULL
        """
    ).fetchall()
    for row in rows:
        preserve_finished_own_close(connection, str(row[0]), str(row[1]), at)


def record_own_close(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str, step: str, at: float,
    *,
    silence_restart: bool = False,
) -> bool:
    repo = ticket.repo.lower()
    pull = action_pull_number(ticket)
    preserve_finished_own_close(connection, repo, ticket.ticket_id, at)
    matched = _ci_restart_matches(connection, repo, ticket.ticket_id, head)
    if restart_owned_by_other_pull(connection, ticket, head) or any(
        phase == "reopened" for _stored, phase, _pull in matched
    ):
        connection.commit()
        return False
    exists = connection.execute(
        "SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ?",
        (repo, ticket.ticket_id),
    ).fetchone()
    if exists is None:
        connection.execute(
            """
            INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, generation)
            VALUES (?, ?, 0, 0, 1)
            """,
            (repo, ticket.ticket_id),
        )
    connection.execute(
        """
        UPDATE ticket_state
        SET own_close_head = ?, own_close_step = ?, own_close_at = ?
        WHERE repo = ? AND ticket_id = ?
        """,
        (head, step, at, repo, ticket.ticket_id),
    )
    if not matched:
        connection.execute(
            """
            INSERT INTO ci_head_restart (repo, ticket_id, head, phase, at, pull, post_reopen_state)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo, ticket.ticket_id, head, step, at, pull,
                None if silence_restart and step == "closing" else "resolved",
            ),
        )
    else:
        for stored, _phase, bound_pull in matched:
            recovery = None
            if step == "reopened":
                eligible = (
                    pull is not None
                    and bound_pull == pull
                    and stored == head == ticket.current_head
                    and _is_full_sha(head)
                    and ticket.pr_base is not None
                    and ticket.no_ci_base is None
                    and _base_mismatch(ticket) is None
                )
                observation = eligible and connection.execute(
                    """
                    SELECT 1 FROM ci_silence
                    WHERE repo = ? AND ticket_id = ? AND head = ? AND since < ?
                    """,
                    (repo, ticket.ticket_id, head, at),
                ).fetchone() is not None
                recovery = "waiting" if observation else "resolved"
            connection.execute(
                """
                UPDATE ci_head_restart SET phase = ?, at = ?, pull = COALESCE(?, pull),
                    post_reopen_state = COALESCE(post_reopen_state, ?)
                WHERE repo = ? AND ticket_id = ? AND head = ?
                """,
                (step, at, pull, recovery, repo, ticket.ticket_id, stored),
            )
    connection.commit()
    return True


def superseded_closing_head(
    connection: sqlite3.Connection, ticket: TrackedTicket
) -> str | None:
    if action_pull_number(ticket) is None:
        return None
    row = connection.execute(
        """
        SELECT own_close_head, own_close_step FROM ticket_state
        WHERE repo = ? AND ticket_id = ?
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    if row is None or row[1] != "closing" or row[0] is None:
        return None
    head = str(row[0])
    if not restart_owned_by_other_pull(connection, ticket, head):
        return None
    return head


def release_superseded_closing_hold(
    connection: sqlite3.Connection, ticket: TrackedTicket
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    head = superseded_closing_head(connection, ticket)
    if head is None:
        connection.rollback()
        return
    updated = connection.execute(
        """
        UPDATE ticket_state
        SET own_close_head = NULL, own_close_step = NULL, own_close_at = NULL
        WHERE repo = ? AND ticket_id = ?
          AND own_close_step = 'closing'
          AND own_close_head = ?
        """,
        (ticket.repo.lower(), ticket.ticket_id, head),
    ).rowcount
    if updated != 1:
        connection.rollback()
        return
    connection.commit()


def retire_unclosed_restart(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> None:
    repo = ticket.repo.lower()
    matched = _ci_restart_matches(connection, repo, ticket.ticket_id, head)
    if not matched or any(phase != "closing" for _stored, phase, _pull in matched):
        return
    for stored, _phase, _pull in matched:
        connection.execute(
            """
            DELETE FROM ci_head_restart
            WHERE repo = ? AND ticket_id = ? AND head = ? AND phase = 'closing'
            """,
            (repo, ticket.ticket_id, stored),
        )
    row = connection.execute(
        """
        SELECT own_close_head, own_close_step FROM ticket_state
        WHERE repo = ? AND ticket_id = ?
        """,
        (repo, ticket.ticket_id),
    ).fetchone()
    if (
        row is not None
        and row[1] == "closing"
        and row[0] is not None
        and _matching_head(str(row[0]), head) is not None
    ):
        connection.execute(
            """
            UPDATE ticket_state
            SET own_close_head = NULL, own_close_step = NULL, own_close_at = NULL
            WHERE repo = ? AND ticket_id = ?
            """,
            (repo, ticket.ticket_id),
        )
    connection.commit()


def mark_ci_restart_closed(
    connection: sqlite3.Connection, ticket: TrackedTicket, head: str
) -> None:
    repo = ticket.repo.lower()
    for stored, phase, _pull in _ci_restart_matches(connection, repo, ticket.ticket_id, head):
        if phase != "closing":
            continue
        connection.execute(
            """
            UPDATE ci_head_restart SET phase = 'closed', landed = 1
            WHERE repo = ? AND ticket_id = ? AND head = ? AND phase = 'closing'
            """,
            (repo, ticket.ticket_id, stored),
        )
    connection.commit()


def _base_update_key(ticket: TrackedTicket, head: str) -> str:
    return f"base-update:{_scope(ticket.repo, ticket.ticket_id)}:{head}"


def trusted_bots(
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    author: str,
) -> frozenset[str]:
    """The bots a comment author may speak for: GitHub logins from
    trusted_logins, `linear:<id>` authors from trusted_linear_users."""
    tracker = "linear" if author.startswith("linear:") else "github"
    return frozenset(trusted_logins.get(tracker, {}).get(author, frozenset()))


def _normalize_trusted_logins(
    value: Mapping[str, object],
) -> dict[str, dict[str, frozenset[str]]]:
    normalized: dict[str, dict[str, frozenset[str]]] = {}
    if not all(key in ("github", "linear") for key in value):
        raise ValueError("trusted_logins must be keyed by tracker")
    for tracker, entries in value.items():
        if not isinstance(entries, Mapping):
            raise ValueError("trusted_logins tracker entries must be mappings")
        normalized[tracker] = {}
        for login, bots in entries.items():
            if not isinstance(login, str) or not isinstance(
                bots, (set, frozenset, tuple, list)
            ):
                raise ValueError("trusted_logins entries must be bot sets")
            normalized[tracker][login] = frozenset(str(bot) for bot in bots)
    return normalized


def _grok_logical_key(job: Job) -> str:
    request = job.request
    return (
        f"{_scope(request.repo, request.ticket_id)}"
        f"\x1f{request.action}\x1f{request.source_comment_id}"
    )


# Verdict outcomes that took the verdict's action (#80, Codex PR #82 r2
# F2.3): a fix job queued, the review capped, a re-review queued, or a ship
# begun or done. Only these make a later identical verdict a duplicate.
ACTED_VERDICT_OUTCOMES = frozenset(
    {
        "queued-review-fix",
        "capped-review",
        "blocked-review",
        "queued-patch-review",
        "merged",
        "merge-confirmed",
        "handed-off",
        "handed-off-reconciled",
        "merge-queue",
        "waiting-external",
        "ship-unconfirmed",
        "ship-failed",
        "held-base-update",
    }
)


QUESTIONS_OUTCOMES = frozenset(
    {"no-questions", "waiting-max", "already-waiting-max", "rejected-questions-author"}
)


def _answering_outcome(outcome: str) -> bool:
    return not (
        outcome in QUESTIONS_OUTCOMES
        or outcome.startswith("failed-questions-")
        or outcome == "woke-grok-unparsed"
    )


def _acted_verdict(outcome: str | None) -> bool:
    return outcome is not None and (
        outcome in ACTED_VERDICT_OUTCOMES
        or outcome.startswith("ship-already-completed-")
    )


def _accepted_approve(outcome: str | None) -> bool:
    return _acted_verdict(outcome) or outcome in ("approve-ci-red-fix", "approve-ci-base-update")


def _round_number(value: object) -> int | None:
    """The N of a round field "N/CAP" (or "N"), or None."""
    if not isinstance(value, str):
        return None
    head = value.split("/", 1)[0].strip()
    return int(head) if head.isdigit() else None


# _posted_handoff: a ready whose head T2 could not yet check against the PR.
_HANDOFF_UNREAD = object()

_NO_READ_SINCE_FAILURE = object()

# The result kinds that settle each failed harness job, so T6 never retries it (#193).
_SETTLING_KINDS = {
    "review": ("verdict", "questions"),
    "plan": ("plan", "questions"),
    "build": ("ready", "questions"),
    "fix": ("ready", "questions"),
    "update-from-main": ("ready", "questions"),
}

_REGISTERING_ACTIONS = {
    "ready": ("build", "fix", "update-from-main"),
    "verdict": ("review",),
}

# The handoff kind and role that answers each harness step (#108).
_ANSWERS = {
    "plan": ("plan", "builder"),
    "build": ("ready", "builder"),
    "fix": ("ready", "builder"),
    "review": ("verdict", "reviewer"),
}

# Handled outcomes that rejected a verdict: such a comment is no job's handoff.
_REJECTED_OUTCOMES = (
    "rejected-",
    "stale-",
    "superseded-",
    "duplicate-",
    "refused-",
    "failed-",
    "ticket-stuck",
    "ticket-abandoned",
)

_UPDATE_NO_HANDOFF_OUTCOMES = (
    "update-failed-",
    "update-failure-counted",
    "update-superseded",
    "update-unattributed",
    "stuck-update-failed-2",
)


def _retry_detail(job: Job) -> str | None:
    """The failed job's detail naming it as `retry_of`, so the retry can
    take over a worktree the first attempt kept (#105)."""
    try:
        context = json.loads(job.request.detail) if job.request.detail else {}
    except ValueError:
        return job.request.detail
    if not isinstance(context, dict):
        return job.request.detail
    context["retry_of"] = job.id
    return json.dumps(context, separators=(",", ":"), sort_keys=True)


def _retry_of(detail: str | None) -> str | None:
    """The failed job a T6 retry repeats (its detail's retry_of), if any."""
    try:
        value = json.loads(detail) if detail else None
    except ValueError:
        return None
    retry_of = value.get("retry_of") if isinstance(value, dict) else None
    return retry_of if isinstance(retry_of, str) else None


def _append_detail(detail: str, note: str) -> str:
    try:
        context = json.loads(detail)
    except ValueError:
        return f"{detail}; {note}"
    if not isinstance(context, dict):
        return f"{detail}; {note}"
    prior = context.get("detail")
    context["detail"] = f"{prior}; {note}" if isinstance(prior, str) else note
    return json.dumps(context, separators=(",", ":"), sort_keys=True)


def _detail_round_number(detail: str | None) -> int | None:
    """The round number a job's detail JSON carries ("round": "N/CAP")."""
    if not detail:
        return None
    try:
        context = json.loads(detail)
    except ValueError:
        return None
    return _round_number(context.get("round")) if isinstance(context, dict) else None


def _detail_round(detail: str | None) -> str | None:
    """The round field a job's detail JSON carries ("N/CAP")."""
    return _detail_field(detail, "round")


def _detail_field(detail: str | None, name: str) -> str | None:
    if not detail:
        return None
    try:
        context = json.loads(detail)
    except ValueError:
        return None
    value = context.get(name) if isinstance(context, dict) else None
    return value if isinstance(value, str) else None


_UNQUEUEABLE = tuple(harness for harness in KNOWN_HARNESSES if harness not in RECIPIENTS)
_PICK_KEYS = (
    "builder_model",
    "builder_effort",
    "reviewer_model",
    "reviewer_effort",
    "planner",
    "plan_model",
    "plan_effort",
)


def _detail_routing(
    detail: str | None,
) -> tuple[str, str, RouterPicks | None] | None:
    """The (builder, reviewer) a job's detail JSON was routed to (#206)."""
    if not detail:
        return None
    try:
        context = json.loads(detail)
    except ValueError:
        return None
    routing = context.get("routing") if isinstance(context, dict) else None
    if not isinstance(routing, dict):
        return None
    builder, reviewer = routing.get("builder"), routing.get("reviewer")
    if builder not in HARNESSES or reviewer not in HARNESSES:
        return None
    sample = parse_sample(routing.get("sample"))
    writers = _parse_writers(routing.get("writers"))
    if sample is None and not writers and not any(isinstance(routing.get(key), str) for key in _PICK_KEYS):
        return builder, reviewer, None

    def text(key: str) -> str | None:
        value = routing.get(key)
        return value if isinstance(value, str) else None

    planner = routing.get("planner")
    picks = RouterPicks(
        builder=Candidate(builder, text("builder_model"), text("builder_effort")),
        reviewer=Candidate(reviewer, text("reviewer_model"), text("reviewer_effort")),
        planner=(
            Candidate(planner, text("plan_model"), text("plan_effort"))
            if planner in HARNESSES
            else None
        ),
        sample=sample,
        writers=writers,
    )
    return builder, reviewer, picks


def _parse_writers(value: object) -> tuple[Candidate, ...]:
    """The earlier code writers a route stores once its builder was replaced."""
    if not isinstance(value, list):
        return ()
    return tuple(
        Candidate(
            item["harness"],
            item.get("model") if isinstance(item.get("model"), str) else None,
            item.get("effort") if isinstance(item.get("effort"), str) else None,
        )
        for item in value
        if isinstance(item, dict) and item.get("harness") in HARNESSES
    )


def _writers(candidates: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
    """Each code writer once, by harness and model, in first-seen order."""
    seen: dict[tuple[str, str | None], Candidate] = {}
    for writer in candidates:
        seen.setdefault((writer.harness, writer.model), writer)
    return tuple(seen.values())


def _stored_writers(row: sqlite3.Row) -> tuple[Candidate, ...]:
    routing = _detail_routing(row["detail"])
    return () if routing is None or routing[2] is None else routing[2].writers


def _writer_pairs(picks: RouterPicks | None) -> tuple[tuple[str, str | None], ...]:
    return () if picks is None else tuple((writer.harness, writer.model) for writer in picks.writers)


def step_lineage(
    connection: sqlite3.Connection, repo: str, ticket_id: str, actions: Collection[str]
) -> list[sqlite3.Row]:
    """The ticket's latest first attempt among actions, then the retries and
    failovers that descend from it, oldest first. The last one is the current
    step; an older step's late retry is not in it. A descendant cancelled
    before it started is left out."""
    rows = connection.execute(
        f"""
        SELECT id, rowid, action, state, detail, recipient, source_comment_id, created_at,
               generation, attempt, dedupe_key, claim_token_hash FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action IN ({", ".join("?" * len(actions))})
        ORDER BY created_at, rowid
        """,
        (repo.lower(), ticket_id, *actions),
    ).fetchall()
    first = max((at for at, row in enumerate(rows) if row["attempt"] == 1), default=None)
    if first is None:
        return []
    known = {rows[first]["id"]}
    lineage = [rows[first]]
    for row in rows[first + 1:]:
        kind, _, rest = str(row["dedupe_key"]).partition(":")
        if kind == "retry":
            parent = _retry_of(row["detail"])
        else:
            parent = rest.partition(":")[0] if kind in ("failover", "t6-retry") else ""
        if parent is None or parent in known:
            known.add(row["id"])
            if row["state"] != "cancelled" or row["claim_token_hash"] is not None:
                lineage.append(row)
    return lineage


def writer_conflicts(writers: Iterable[Candidate], harness: str, model: str | None) -> list[str]:
    """Why harness cannot review what writers wrote, empty when it can."""
    return [
        finding.message
        for writer in writers
        for finding in family_findings(writer.harness, writer.model, harness, model)
        if finding.severity == "error"
    ]


def writers_note(writers: Iterable[Candidate]) -> str:
    names = sorted({writer.harness for writer in writers})
    return f"; started writing this ticket, so cannot review it: {', '.join(names)}" if names else ""


def add_started_writers(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    routing: dict[str, Any],
    *,
    before: float | None = None,
) -> None:
    """Name in routing's writers every harness that started writing the ticket:
    each may have commits on the head. before leaves out jobs queued since."""
    rows = connection.execute(
        """
        SELECT id, recipient, state, detail, claim_token_hash FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action IN ('build', 'fix', 'update-from-main')
          AND (? IS NULL OR created_at < ?)
        ORDER BY rowid
        """,
        (repo.lower(), ticket_id, before, before),
    ).fetchall()
    stored = routing.get("writers")
    writers = list(stored) if isinstance(stored, list) else []
    known = {(writer.harness, writer.model) for writer in _parse_writers(stored)}
    for row in rows:
        harness = str(row["recipient"])
        # A cloud claim stores no token.
        if row["claim_token_hash"] is None and not (
            row["state"] in ("running", "done")
            or (
                job_venue(row["detail"]) == "cloud"
                and (row["state"] == "failed" or _cloud_run_started(connection, str(row["id"])))
            )
        ):
            continue
        route = _detail_routing(row["detail"])
        model = route[2].builder.model if route is not None and route[2] and route[0] == harness else None
        if harness == "cursor":
            seen = exposure.read(connection, str(row["id"]))
            model = model if seen is None or seen.model == exposure.UNKNOWN else seen.model
        if (harness, model) not in known:
            known.add((harness, model))
            writers.append({"harness": harness} if model is None else {"harness": harness, "model": model})
    if writers:
        routing["writers"] = writers


def _cloud_run_started(connection: sqlite3.Connection, job_id: str) -> bool:
    """Whether lib/cloud_dev.py recorded a launch: a stop leaves its row, a released claim deletes it."""
    return (
        connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'cloud_dev_runs'").fetchone() is not None
        and connection.execute("SELECT 1 FROM cloud_dev_runs WHERE job_id = ?", (job_id,)).fetchone() is not None
    )


def _routing_payload(
    ticket: TrackedTicket, *, planner: Candidate | None = None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "builder": ticket.factory.builder_harness,
        "reviewer": ticket.factory.reviewer_harness,
    }
    picks = ticket.router_picks
    sides: list[tuple[str, Candidate]] = []
    if picks is not None:
        sides.extend([("builder", picks.builder), ("reviewer", picks.reviewer)])
    resolved_planner = planner if planner is not None else (None if picks is None else picks.planner)
    if resolved_planner is not None:
        payload["planner"] = resolved_planner.harness
        sides.append(("plan", resolved_planner))
    for side, pick in sides:
        if pick.model is not None:
            payload[f"{side}_model"] = pick.model
        if pick.effort is not None:
            payload[f"{side}_effort"] = pick.effort
    if picks is not None and picks.sample is not None:
        payload["sample"] = sample_json(picks.sample)
    if picks is not None and picks.writers:
        payload["writers"] = [
            {key: value for key, value in (("harness", w.harness), ("model", w.model), ("effort", w.effort)) if value is not None}
            for w in picks.writers
        ]
    return payload


def _route(ticket: TrackedTicket, builder: str, reviewer: str) -> TrackedTicket:
    """ticket with factory.md's harnesses swapped for builder and reviewer.
    A model hint is kept only for a side whose harness stays factory.md's."""
    base = ticket.factory_md or ticket.factory
    return replace(
        ticket,
        factory_md=base,
        router_picks=None,
        factory=replace(
            base,
            builder_harness=builder,
            builder_model=base.builder_model if builder == base.builder_harness else None,
            reviewer_harness=reviewer,
            reviewer_model=(
                base.reviewer_model if reviewer == base.reviewer_harness else None
            ),
        ),
    )


def _route_picks(ticket: TrackedTicket, picks: RouterPicks) -> TrackedTicket:
    """ticket routed to routing.yml's picks: harness, model and effort per side."""
    builder, reviewer = picks.builder, picks.reviewer
    routed = _route(ticket, builder.harness, reviewer.harness)
    return replace(
        routed,
        router_picks=picks,
        factory=replace(
            routed.factory, builder_model=builder.model, reviewer_model=reviewer.model
        ),
    )


def _ticket_block(body: str) -> str | None:
    lines = body.splitlines()
    for index, line in enumerate(lines[:-1]):
        fence = lines[index + 1]
        if line == "### Ticket" and re.fullmatch(r"`{3,}", fence):
            rest = lines[index + 2 :]
            return "\n".join(rest[: rest.index(fence)]) if fence in rest else None
    return None


def _ticket_facts(ticket: TrackedTicket) -> TicketFacts:
    from lib.feeder import parse_intake

    brief = ticket.brief_comment
    block = None if brief is None else _ticket_block(brief.body)
    return TicketFacts(
        repo=ticket.repo,
        ticket=ticket.ticket_id,
        risk=ticket.risk,
        plan_first=block is not None and parse_intake(block, ()).plan_first is True,
        touches=() if block is None else tuple(sorted(parse_gate_lines(block, ticket.repo).touches)),
        ticket_type=None if brief is None else ticket_type_of(brief.body),
    )


_PLAN_MODE_FACT = re.compile(r"^- Plan mode: (?P<value>light|full)$")


def plan_mode_of(brief: str | None) -> Literal["light", "full"]:
    if brief is None:
        return "full"
    for line in brief.splitlines():
        if line.startswith("#"):
            break
        match = _PLAN_MODE_FACT.fullmatch(line)
        if match:
            return "light" if match.group("value") == "light" else "full"
    return "full"


def plan_slot_for(mode: str | None) -> Literal["plan", "plan:light"]:
    return "plan:light" if mode == "light" else "plan"


def _stored_plan_mode(
    detail: Mapping[str, object] | str | None,
) -> Literal["light", "full"] | None:
    if isinstance(detail, str):
        value = _detail_field(detail, "plan_mode")
    elif isinstance(detail, Mapping):
        raw = detail.get("plan_mode")
        value = raw if isinstance(raw, str) else None
    else:
        return None
    if value == "light":
        return "light"
    if value == "full":
        return "full"
    return None


def _is_planner_only_picks(picks: RouterPicks) -> bool:
    return (
        picks.sample is None
        and picks.builder.model is None
        and picks.builder.effort is None
        and picks.reviewer.model is None
        and picks.reviewer.effort is None
    )


def _routing_config(ticket: TrackedTicket) -> RoutingConfig | None:
    return ticket.routing_snapshot[0] if ticket.routing_snapshot is not None else central_routing()


def _planner_harness(ticket: TrackedTicket) -> str:
    if ticket.router_picks is not None and ticket.router_picks.planner is not None:
        return ticket.router_picks.planner.harness
    return ticket.factory.builder_harness


def _resolve_plan_routing(
    ticket: TrackedTicket,
    mode: Literal["light", "full"],
    refused: frozenset[str] = frozenset(),
) -> tuple[Literal["light", "full"], TrackedTicket, Candidate | None]:
    base = ticket.factory_md or ticket.factory
    central = _routing_config(ticket)
    on = _planner_harness(ticket)
    if mode == "light":
        planner = _plan_pick(
            central,
            base,
            refused,
            on=on,
            slot="plan:light",
            require_slot=True,
        )
        if planner is not None:
            if ticket.router_picks is not None:
                ticket = replace(
                    ticket, router_picks=replace(ticket.router_picks, planner=planner)
                )
            return "light", ticket, planner
        mode = "full"
    if ticket.router_picks is None:
        return "full", ticket, None
    planner = _plan_pick(central, base, refused, on=on, slot="plan")
    ticket = replace(ticket, router_picks=replace(ticket.router_picks, planner=planner))
    return "full", ticket, planner


def _disabled_harnesses(table: ShareTable | None, role: DrawRole) -> frozenset[str]:
    if table is None or not (
        table.has_share_override if role in ("build", "review") else table.has_role_shares(role)
    ):
        return frozenset()
    entries = table.entries_for(role)
    return frozenset(KNOWN_HARNESSES) - {entry.harness for entry in entries}


def _zero_shares(table: ShareTable | None, role: DrawRole) -> frozenset[str]:
    if table is None or not (
        table.has_share_override if role in ("build", "review") else table.has_role_shares(role)
    ):
        return frozenset()
    entries = table.entries_for(role)
    return frozenset(entry.harness for entry in entries if entry.share <= 0)


def _fallback_deprioritized(
    role: DrawRole,
    pool: Collection[Candidate],
    guards: Callable[[str], GuardFacts] | None,
    shares: Mapping[str, HarnessShares],
    *,
    skip_already: Collection[str] = (),
    excluded_family: str | None = None,
    excluded_families: Collection[str] = (),
) -> frozenset[str]:
    if guards is None:
        return frozenset()
    skipped: set[str] = set()
    checked = set(skip_already)
    for candidate in pool:
        if candidate.harness in checked:
            continue
        family = family_for(candidate.harness, candidate.model)[0]
        if (excluded_family is not None and family == excluded_family) or family in excluded_families:
            continue
        checked.add(candidate.harness)
        if _skip_reason(role, guards(candidate.harness), shares.get(candidate.harness)) is not None:
            skipped.add(candidate.harness)
    return frozenset(skipped)


def _router_picks(
    ticket: TrackedTicket,
    refused: frozenset[str],
    builder_only: str | None = None,
    reviewer_only: str | None = None,
    *,
    guards: Callable[[str], GuardFacts] | None = None,
    built_by: Candidate | None = None,
    writers: Iterable[Candidate] = (),
) -> RouterPicks | None:
    base = ticket.factory_md or ticket.factory
    named_override = builder_only is not None or reviewer_only is not None
    writer_families = {family_for(writer.harness, writer.model)[0] for writer in writers} - {None}
    central = _routing_config(ticket)
    live = None if ticket.routing_snapshot is None else ticket.routing_snapshot[1]
    if base.routing is None and (
        live is None or live.version is None
        or (named_override and (central is None or not central.saved_pools))
    ):
        return None
    brief = ticket.brief_comment
    build_role = build_role_for_ticket_type(None if brief is None else ticket_type_of(brief.body))
    facts = functools.cache(lambda: _ticket_facts(ticket))
    looked_up = None if guards is None else functools.cache(guards)

    def drawn(role: DrawRole, slot: str, only: str | None, **builder) -> Draw | None:
        if only is not None:
            return None
        pool, source = slot_pool(slot, routing=central, factory=base)
        if looked_up is None or live is None or central is None or source != "routing.yml":
            return None
        return draw(
            role,
            facts(),
            live,
            pool,
            looked_up,
            shares=central.shares,
            **builder,
        )

    def pick(
        role: str,
        only: str | None,
        base_harness: str,
        base_model: str | None,
        built_by: tuple[str, str | None] | None = None,
        drawn: Draw | None = None,
    ) -> tuple[Candidate, Draw | None]:
        blocked = set(_UNQUEUEABLE)
        if only is not None:
            blocked |= set(KNOWN_HARNESSES) - {only}
        zero_share: frozenset[str] = frozenset()
        deprioritized: frozenset[str] = frozenset()
        if only is None and central is not None:
            pool, source = slot_pool(role, routing=central, factory=base)
            draw_role: DrawRole = "review" if role == "review" else "build"
            if source == "routing.yml" and live is not None and live.has_share_override:
                blocked |= _disabled_harnesses(live, draw_role)
                zero_share = _zero_shares(live, draw_role)
                if looked_up is not None:
                    excluded_family = (
                        family_for(built_by[0], built_by[1])[0]
                        if role == "review" and built_by is not None
                        else None
                    )
                    pool_harnesses = {c.harness for c in pool} - (drawn.off if drawn is not None else frozenset())
                    draw_will_win = (
                        drawn is not None
                        and drawn.picked
                        and drawn.harness in pool_harnesses
                        and drawn.harness not in blocked
                        and drawn.harness not in refused
                        and (
                            excluded_family is None
                            or family_for(drawn.harness, drawn.model)[0] != excluded_family
                        )
                    )
                    if not draw_will_win:
                        skip_already = blocked | refused | (drawn.off if drawn is not None else frozenset())
                        if drawn is not None:
                            skip_already = skip_already | {drawn.harness}
                        deprioritized = _fallback_deprioritized(
                            draw_role,
                            pool,
                            looked_up,
                            central.shares,
                            skip_already=skip_already,
                            excluded_family=excluded_family,
                            excluded_families=writer_families if role == "review" else (),
                        )
        candidate_config = central
        if only is not None and central is not None and central.saved_pools:
            pool, source = slot_pool(role, routing=central, factory=base)
            if source == "routing.yml" and all(candidate.harness != only for candidate in pool):
                candidate_config = replace(central, saved_pools={})
        try:
            slot = resolve_slot(
                role,
                routing=candidate_config,
                factory=base,
                built_by=built_by,
                refused_harnesses=refused,
                unavailable_harnesses=blocked,
                drawn=drawn,
                zero_share_harnesses=zero_share,
                deprioritized_harnesses=deprioritized,
                excluded_families=writer_families if role == "review" else (),
            )
        except RoutingError:
            if only is None:
                raise
            return Candidate(only, base_model if only == base_harness else None), None
        return Candidate(slot.harness, slot.model, slot.effort), slot.draw

    if built_by is not None:
        builder_family, builder_hint = family_for(built_by.harness, built_by.model)
        if builder_family is None or (
            builder_hint is not None and builder_hint != builder_family
        ):
            raise RoutingError(
                "cannot enforce cross-family review: builder family unresolved for "
                f"{built_by.harness!r} ({built_by.model!r})"
            )
        builder, made, build_draw = built_by, None, None
    else:
        made = drawn("build", build_role, builder_only)
        builder, build_draw = pick(
            build_role, builder_only, base.builder_harness, base.builder_model, drawn=made
        )
        builder_family = family_for(builder.harness, builder.model)[0]
    reviewer, review_draw = pick(
        "review",
        reviewer_only,
        base.reviewer_harness,
        base.reviewer_model,
        built_by=(builder.harness, builder.model),
        drawn=drawn(
            "review",
            "review",
            reviewer_only,
            build=made,
            build_pool=slot_pool(build_role, routing=central, factory=base)[0],
            builder_family=builder_family,
        ),
    )
    plan_slot = plan_slot_for(plan_mode_of(None if brief is None else brief.body))
    if live is not None and live.has_role_shares("plan") and builder_only is None:
        def _plan_share_pick(slot: str, *, require_slot: bool = False) -> Candidate | None:
            pool, source = slot_pool(slot, routing=central, factory=base)
            if require_slot and source == "factory-fallback":
                return None
            if source != "routing.yml" or central is None:
                return _plan_pick(
                    central, base, refused, on=builder.harness, slot=slot, require_slot=require_slot
                )
            plan_draw = drawn("plan", slot, None)
            blocked = set(_UNQUEUEABLE) | _disabled_harnesses(live, "plan")
            zero_share = _zero_shares(live, "plan")
            deprioritized: frozenset[str] = frozenset()
            if looked_up is not None:
                pool_harnesses = {c.harness for c in pool} - (
                    plan_draw.off if plan_draw is not None else frozenset()
                )
                draw_will_win = (
                    plan_draw is not None
                    and plan_draw.picked
                    and plan_draw.harness in pool_harnesses
                    and plan_draw.harness not in blocked
                    and plan_draw.harness not in refused
                )
                if not draw_will_win:
                    skip_already = blocked | refused | (plan_draw.off if plan_draw is not None else frozenset())
                    if plan_draw is not None:
                        skip_already = skip_already | {plan_draw.harness}
                    deprioritized = _fallback_deprioritized(
                        "plan", pool, looked_up, central.shares, skip_already=skip_already
                    )
            try:
                resolved = resolve_slot(
                    slot,
                    routing=central,
                    factory=base,
                    refused_harnesses=refused,
                    unavailable_harnesses=blocked,
                    drawn=plan_draw,
                    zero_share_harnesses=zero_share,
                    deprioritized_harnesses=deprioritized,
                )
            except RoutingError:
                return None
            if require_slot and resolved.source == "factory-fallback":
                return None
            return Candidate(resolved.harness, resolved.model, resolved.effort)

        planner = _plan_share_pick(plan_slot, require_slot=plan_slot == "plan:light")
        if planner is None and plan_slot == "plan:light":
            planner = _plan_share_pick("plan")
    else:
        planner = _plan_pick(
            central,
            base,
            refused,
            on=builder.harness,
            slot=plan_slot,
            require_slot=plan_slot == "plan:light",
        )
        if planner is None and plan_slot == "plan:light":
            planner = _plan_pick(central, base, refused, on=builder.harness, slot="plan")
    return RouterPicks(
        builder,
        reviewer,
        planner,
        sample=None if build_draw is None and review_draw is None else Sample(build_draw, review_draw),
    )


def _neutral_off_draw(role: DrawRole, off: frozenset[str], *, versioned: bool) -> Draw:
    return Draw(
        role=role,
        harness="",
        seed="",
        draw=1.0,
        share=0.0,
        chance=0.0,
        picked=False,
        skipped_reason=None,
        shares_version=1 if versioned else "defaults",
        off=off,
    )


def _live_pick(pick: Candidate, pool: tuple[Candidate, ...], source: SlotSource) -> Candidate:
    if source != "routing.yml" or pick in pool:
        return pick
    return next((candidate for candidate in pool if candidate.harness == pick.harness), pick)


def _builder_pick(
    ticket: TrackedTicket,
    refused: frozenset[str],
    *,
    routing: RoutingConfig | None = None,
    off: frozenset[str] = frozenset(),
    unavailable: Collection[str] = (),
    zero_share: Collection[str] = (),
    deprioritized: Collection[str] = (),
    mix_active: bool = False,
) -> Candidate | None:
    base = ticket.factory_md or ticket.factory
    if base.routing is None and not mix_active:
        return None
    central = central_routing() if routing is None else routing
    brief = ticket.brief_comment
    build_role = build_role_for_ticket_type(None if brief is None else ticket_type_of(brief.body))
    drawn = _neutral_off_draw("build", off, versioned=True) if off else None
    try:
        slot = resolve_slot(
            build_role,
            routing=central,
            factory=base,
            refused_harnesses=refused,
            unavailable_harnesses=set(_UNQUEUEABLE) | set(unavailable),
            drawn=drawn,
            zero_share_harnesses=zero_share,
            deprioritized_harnesses=deprioritized,
        )
    except RoutingError:
        return None
    return Candidate(slot.harness, slot.model, slot.effort)


def _review_pick(
    ticket: TrackedTicket,
    refused: frozenset[str],
    built_by: Candidate,
    drawn: Draw | None = None,
    *,
    routing: RoutingConfig | None = None,
    off: frozenset[str] = frozenset(),
    unavailable: Collection[str] = (),
    zero_share: Collection[str] = (),
    deprioritized: Collection[str] = (),
    mix_active: bool = False,
    share_override: bool = False,
    excluded_families: Collection[str] = (),
) -> Candidate | None:
    base = ticket.factory_md or ticket.factory
    if base.routing is None and not mix_active:
        return None
    deprioritized_set = frozenset(deprioritized)
    effective_drawn = drawn
    if share_override:
        if effective_drawn is not None:
            # Live enablement replaces historical off sets when re-picking (f-2),
            # and a currently off/deprioritized harness must not keep a stale win (f-3).
            keep_picked = (
                effective_drawn.picked
                and effective_drawn.harness not in off
                and effective_drawn.harness not in deprioritized_set
            )
            effective_drawn = replace(effective_drawn, off=off, picked=keep_picked)
        elif off:
            effective_drawn = _neutral_off_draw("review", off, versioned=True)
    elif off:
        if effective_drawn is not None:
            effective_drawn = replace(effective_drawn, off=effective_drawn.off | off)
            if effective_drawn.harness in effective_drawn.off:
                effective_drawn = replace(effective_drawn, picked=False)
        else:
            effective_drawn = _neutral_off_draw("review", off, versioned=False)
    try:
        slot = resolve_slot(
            "review",
            routing=central_routing() if routing is None else routing,
            factory=base,
            built_by=(built_by.harness, built_by.model),
            refused_harnesses=refused,
            unavailable_harnesses=set(_UNQUEUEABLE) | set(unavailable),
            drawn=effective_drawn,
            zero_share_harnesses=zero_share,
            deprioritized_harnesses=deprioritized_set,
            excluded_families=excluded_families,
        )
    except RoutingError:
        return None
    return Candidate(slot.harness, slot.model, slot.effort)


def _plan_pick(
    central: RoutingConfig | None,
    base: FactoryConfig,
    refused: frozenset[str],
    *,
    on: str,
    slot: str = "plan",
    require_slot: bool = False,
) -> Candidate | None:
    try:
        resolved = resolve_slot(
            slot,
            routing=central,
            factory=base,
            refused_harnesses=refused,
            unavailable_harnesses=set(KNOWN_HARNESSES) - {on},
        )
    except RoutingError:
        return None
    if require_slot and resolved.source == "factory-fallback":
        return None
    return Candidate(resolved.harness, resolved.model, resolved.effort)


def fallback_candidate(
    *,
    action: str,
    recipient: str,
    routing_enabled: bool,
    ticket_type: str | None,
    plan_mode: str | None,
    builder: tuple[str, str | None] | None,
    reviewer: tuple[str, str | None] | None,
    refused: Collection[str],
    used: Collection[str],
    off_build: Collection[str],
    off_review: Collection[str],
    placeable: Callable[[str], bool],
    factory: FactoryConfig | None,
    central: RoutingConfig | None,
    off_plan: Collection[str] = (),
    writers: Collection[tuple[str, str | None]] = (),
    skipped: dict[str, str] | None = None,
) -> Candidate | None:
    """Return the first placeable candidate outside the opposing side's family,
    and for a review outside each earlier writer's family too.

    `skipped` maps each passed-over pool entry to its reason; the returned
    entry is recorded as `chosen`."""
    def skip(harness: str, reason: str) -> None:
        if skipped is not None:
            skipped.setdefault(harness, reason)

    if not routing_enabled or recipient == "grok":
        return None
    if action == "review":
        slot, opposing, off = "review", builder, off_review
    elif action == "plan":
        slot, opposing, off = plan_slot_for(plan_mode), reviewer, off_plan
    elif action in ("build", "fix"):
        slot, opposing, off = build_role_for_ticket_type(ticket_type), reviewer, off_build
    else:
        return None

    if opposing is None:
        return None
    excluded_family, _ = family_for(*opposing)
    if excluded_family is None:
        return None
    excluded = {excluded_family}
    if action == "review":
        excluded.update(family_for(*writer)[0] for writer in writers)

    pool, source = slot_pool(slot, routing=central, factory=factory)
    blocked = set(refused).union(used)
    if source == "routing.yml":
        blocked.update(off)
    for candidate in pool:
        harness = candidate.harness
        if harness in blocked:
            skip(harness, "routing-exclusion")
            continue
        family, hint = family_for(harness, candidate.model)
        if family is None or (hint is not None and hint != family):
            skip(harness, "unknown")
            continue
        if family in excluded:
            skip(harness, "writer-independence")
            continue
        if placeable(harness):
            if skipped is not None:
                skipped[harness] = "chosen"
            return candidate
        skip(harness, "placement")
    return None


def routing_after_failover(
    detail: Mapping[str, object], action: str, candidate: Candidate, source_id: str
) -> dict[str, object]:
    result = deepcopy(dict(detail))
    result["failover_of"] = source_id
    slots = {
        "review": (("reviewer", "reviewer"),),
        "build": (("builder", "builder"),),
        "fix": (("builder", "builder"),),
        "plan": (("builder", "builder"), ("planner", "plan")),
    }.get(action)
    if slots is None:
        return result
    if action == "review":
        result["reviewer_harness"] = candidate.harness
    routing = result.setdefault("routing", {})
    for harness_key, prefix in slots:
        routing[harness_key] = candidate.harness
        for option, value in (("model", candidate.model), ("effort", candidate.effort)):
            key = f"{prefix}_{option}"
            if value is None:
                routing.pop(key, None)
            else:
                routing[key] = value
    return result


def _route_go(
    ticket: TrackedTicket, fields: Mapping[str, str], refused: frozenset[str] = frozenset()
) -> TrackedTicket | None:
    base = ticket.factory_md or ticket.factory
    named = "builder" in fields or "reviewer" in fields
    if (
        not named
        and ticket.factory_md is not None
        and (base.routing is not None or ticket.router_picks is not None)
        and ticket.factory.builder_harness not in refused
        and ticket.factory.reviewer_harness not in refused
    ):
        return None if _family_errors(ticket.factory) else ticket
    picks = _router_picks(
        ticket,
        refused,
        builder_only=fields.get("builder", base.builder_harness) if named else None,
        reviewer_only=fields.get("reviewer", base.reviewer_harness) if named else None,
    )
    if picks is not None:
        routed = _route_picks(ticket, picks)
    elif not named:
        return replace(ticket, factory=base, factory_md=None, router_picks=None)
    else:
        routed = _route(
            ticket,
            fields.get("builder", base.builder_harness),
            fields.get("reviewer", base.reviewer_harness),
        )
    return None if _family_errors(routed.factory) else routed


def _family_errors(config: FactoryConfig) -> list[str]:
    return [
        finding.message
        for finding in family_findings(
            config.builder_harness,
            config.builder_model,
            config.reviewer_harness,
            config.reviewer_model,
        )
        if finding.severity == "error"
    ]


def _base_mismatch(ticket: TrackedTicket) -> str | None:
    base = ticket.factory.base_branch
    if ticket.pr_base is None or ticket.pr_base == base:
        return None
    return f"PR #{ticket.pr_number} targets {ticket.pr_base}; the ticket base is {base}"


def _stack_wait(ticket: TrackedTicket, head: str | None) -> str | None:
    stacked = ticket.stacked_on
    if stacked is None:
        return None
    base = ticket.pr_base or ticket.factory.base_branch
    if base == stacked.branch:
        return f"stacked on {stacked.branch}: waits for its retarget"
    if ticket.factory.ship == "handoff" and base != stacked.default_branch:
        return f"stacked child: on {base}, waits for a retarget to {stacked.default_branch}"
    if ticket.no_ci_base is not None:
        return f"stacked child: GitHub CI does not run on {base}, waits for a retarget to a CI base"
    ci = ticket.ci.get(head) if head is not None else None
    if ci is not None and ci.status == "not-run":
        return f"stacked child: CI not-run on {base}, waits for GitHub CI"
    return None


def _redrive_eligible(exc: BaseException, policy: str) -> bool:
    """Whether a failed ship gets its one re-drive (issue #47, issue #83)."""
    if not isinstance(exc, ShipError):
        return False
    if policy == "handoff":
        return exc.write_confirmed is False
    if policy == "merge":
        return exc.retryable is True
    return False


def _holds(ticket: TrackedTicket) -> bool:
    return ticket.factory.hold_applies


def ship_mode(policy: str) -> str:
    """after:<approver> repos fast-forward; every other repo squash-merges."""
    return "fast-forward" if policy.startswith("after:") else "squash"


def _handoff_fields(comment: Comment) -> dict[str, str]:
    try:
        return parse_comment(comment.body).as_dict()
    except HandoffError:
        return {}


def _comment_order(comment: Comment) -> tuple[float, int, int | str]:
    """(created_at, id) with numeric ids compared as integers, so 9 < 10."""
    if re.fullmatch(r"[0-9]+", comment.id):
        return comment.created_at, 0, int(comment.id)
    return comment.created_at, 1, comment.id


def _asks_questions(fields: Mapping[str, str], body: str) -> bool:
    return fields.get("state") == "waiting-max" or (
        fields.get("role") != "orchestrator" and _has_questions(body)
    )


def _has_questions(body: str) -> bool:
    """Whether a trusted questions comment asks anything.

    Fail closed: every questions comment counts unless it explicitly says
    there are none. Fenced code blocks (``` or ~~~, closed) are example text:
    a Questions heading inside one is ignored. Every Questions heading outside
    fences (any style: ``## Questions``, ``**Questions:**``, ``Questions: ...``)
    opens a section, and the comment has questions if any section does. In a
    section only the first content after the heading decides, whether that
    is the inline remainder or the next non-blank line: a none-marker
    ("None.", "N/A", "No questions") or no content at all means none; anything
    else, headings, bold labels and fenced blocks included, means questions.
    Headings never close a section, because a heading right under Questions
    can itself be a question or a label for one.
    Without a Questions heading, any line that is not a none-marker counts.
    """
    lines = body.splitlines()
    unfenced = _collapse_fences(lines)
    sections = [
        (heading.group("rest") or "", unfenced[index + 1 :])
        for index, line in enumerate(unfenced)
        if line is not None
        and (heading := _QUESTIONS_HEADING.fullmatch(line.strip())) is not None
    ]
    if sections:
        return any(_section_asks(rest, after) for rest, after in sections)
    return any(
        item and item not in _NO_QUESTIONS
        for item in map(_question_item, lines)
    )


def _section_asks(rest: str, after: list[str | None]) -> bool:
    """Whether a Questions section's first content is not a none-marker.

    A fenced block (None) is never a none-marker, so it counts as asking.
    """
    for content in [rest, *after]:
        if content is None:
            return True
        item = _question_item(content)
        if item:
            return item not in _NO_QUESTIONS
    return False


def _collapse_fences(lines: list[str]) -> list[str | None]:
    """The lines with each closed fenced code block replaced by one None.

    An opening fence with no closing fence is left as ordinary text, so an
    unclosed fence never hides anything (fail closed).
    """
    collapsed: list[str | None] = []
    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.match(lines[index])
        if opening is not None:
            fence = opening.group("fence")
            closing = re.compile(
                rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*"
            )
            end = next(
                (
                    later
                    for later in range(index + 1, len(lines))
                    if closing.fullmatch(lines[later])
                ),
                None,
            )
            if end is not None:
                collapsed.append(None)
                index = end + 1
                continue
        collapsed.append(lines[index])
        index += 1
    return collapsed


def _question_item(line: str) -> str:
    """A line reduced to its words: no heading, bold or list markup.

    Markup-only lines ("##", "**", "---") reduce to "" and count as blank.
    """
    text = re.sub(r"^#{1,6}(?=\s|$)|\s#+$", "", line.strip())
    text = _LIST_MARKER.sub("", text.strip("*: ")).strip("*: ")
    text = text.rstrip(".").strip().lower()
    return "" if re.fullmatch(r"[-*_#=\s]*", text) else text


def _comment_link(comment: Comment) -> str:
    return comment.url or f"comment:{comment.id}"


def _detail_project_bot(detail: str | None) -> str | None:
    if detail is None:
        return None
    try:
        parsed = json.loads(detail)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    project_bot = parsed.get("project_bot")
    return project_bot if isinstance(project_bot, str) else None


def _merge_only(detail: str | None) -> bool:
    try:
        parsed = json.loads(detail) if detail else None
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed.get("kind") == "merge-only"


def _is_patch_id(value: str) -> bool:
    return re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _is_full_sha(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _ship_state(policy: str) -> str:
    if policy == "merge":
        return "merged"
    if policy == "handoff":
        return "handed-off"
    return "waiting-external"


def _queue_state(policy: str) -> str:
    """Where an approved finish_line: merge ticket waits (#130)."""
    return "waiting-external" if policy.startswith("after:") else "merge-queue"


def _state_for_action(action: str) -> str:
    return {
        "plan": "planning",
        "build": "building",
        "review": "review",
        "fix": "fixing",
        "update-from-main": "updating",
        "clarify": "questions",
        "intake-clarify": "intake",
        "qa": "review",
    }[action]


def failed_checks(result: CIResult) -> tuple[FailedCheck, ...]:
    if result.failed:
        return result.failed
    return tuple(
        FailedCheck(name)
        for name in (result.log or "").removeprefix("failed: ").split(", ")
        if name
    )


def red_checks(ticket: TrackedTicket, head: str | None) -> tuple[str, ...]:
    result = ticket.ci.get(head) if head is not None else None
    if result is None or result.status != "failure":
        return ()
    return tuple(check.name for check in failed_checks(result))


def _post_to(pr_number: str | None) -> str:
    if pr_number is None:
        return "the linked PR issue comments (not reviews or inline comments)"
    return f"PR #{pr_number} issue comments (not reviews or inline comments)"


def verdict_blocking(comment: Comment, qa_failed: Iterable[str] = ()) -> frozenset[str]:
    from lib.evidence.findings import blocking_ids

    try:
        handoff = parse_comment(comment.body)
    except HandoffError:
        return frozenset(qa_failed)
    named = repeat_id(handoff)
    return frozenset(blocking_ids(handoff.body) | frozenset(qa_failed) | ({named} if named else set()))


VENUE_ACTION_ROLE: dict[str, venue_routing.VenueRole] = {
    "plan": "plan",
    "build": "build",
    "fix": "fix",
    "review": "review",
    "update-from-main": "build",
}
_CLOUD_DEV_RUNNERS: frozenset[str] = frozenset({"claude-cloud", "cursor-cloud"})


def prior_build_venue(
    connection: sqlite3.Connection, repo: str, ticket_id: str
) -> venue_routing.Venue | None:
    try:
        row = connection.execute(
            """
            SELECT detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = 'build' AND state != 'cancelled'
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            (repo.lower(), ticket_id),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return job_venue(row[0] if isinstance(row[0], str) else None)


def local_has_capacity_on(
    connection: sqlite3.Connection,
    devices: object,
    repo: str,
    harness: str,
    *,
    now: float,
    head: str | None = None,
    pins: Mapping[str, frozenset[str]] | None = None,
) -> bool:
    """Read-only local slot capacity check on an already-open connection.

    Never opens a second SQLite connection or starts BEGIN IMMEDIATE, so it is
    safe to call inside a caller's open write transaction.
    """
    pool = getattr(devices, "pool", None)
    if pool is not None:
        base_config = getattr(pool, "config", None)
        if base_config is None:
            return True
        if getattr(pool, "machines_path", None) is not None:
            live = live_settings.peek(connection)
            config = live.placement_config(base_config) if live is not None else base_config
        else:
            config = base_config
        if pins is None:
            pool_pins = pool.pins() if callable(getattr(pool, "pins", None)) else None
            pins = pool_pins or {}
        if head is None and callable(getattr(pool, "head", None)):
            head = pool.head()
    else:
        config = getattr(devices, "config", None)
        if config is None:
            return True
    try:
        used = slots_in_use(connection, config)
        blocked = placement_blocked(connection, now, config, head)
    except sqlite3.Error:
        return True
    allowed = None if pins is None else pins.get(repo.lower())
    return free_slots(config, harness, used, blocked, allowed=allowed) > 0


def _ticket_gate_lines(ticket: TrackedTicket) -> list[GateLines]:
    from lib.evidence.criteria import quoted_ticket

    sources: list[str] = []
    if ticket.brief_comment is not None and ticket.brief_comment.body:
        raw_brief = ticket.brief_comment.body
        try:
            body = parse_comment(raw_brief).body
        except HandoffError:
            body = raw_brief
        sources.append(body)
        quoted = quoted_ticket(body)
        if quoted and quoted != body:
            sources.append(quoted)
    for extra in (ticket.issue_body, getattr(ticket, "pr_body", None)):
        if extra:
            sources.append(extra)
    return [parse_gate_lines(text, ticket.repo) for text in sources]


def _ticket_touched_paths(ticket: TrackedTicket) -> tuple[str, ...]:
    paths: list[str] = []
    for lines in _ticket_gate_lines(ticket):
        for item in lines.touches:
            if item not in paths:
                paths.append(item)
    for changed in getattr(ticket, "changed_files", ()) or ():
        if isinstance(changed, str) and changed and changed not in paths:
            paths.append(changed)
    return tuple(paths)


def ticket_capabilities(ticket: TrackedTicket, *, action: str, kind: str | None = None) -> dict[str, int]:
    """Each host capability a build or fix of ticket needs, with its receipt's age limit in seconds."""
    if action not in ("build", "fix") or kind in ("merge-only", "rebase"):
        return {}
    rules = ticket.factory.capabilities
    gates = _ticket_gate_lines(ticket)
    declared = {name for lines in gates for name in lines.requires}
    diff_unread = ticket.pr_number is not None and ticket.capability_files is None
    touched = {path for lines in gates for path in lines.touches}.union(ticket.capability_files or ())
    matched = {
        name
        for name, rule in rules.items()
        if diff_unread or any(matches_at_or_under(rule.paths, path) for path in touched)
    }
    return {
        name: rules[name].max_age_seconds if name in rules else DEFAULT_CAPABILITY_MAX_AGE_SECONDS
        for name in sorted(declared | matched)
    }


def resolve_venue_payload(
    ticket: TrackedTicket,
    *,
    action: str,
    connection: sqlite3.Connection,
    kind: str | None = None,
    is_rebase: bool = False,
    local_has_capacity: bool | Callable[[], bool] = True,
    required_capabilities: Collection[str] = (),
) -> dict[str, object] | None:
    if action not in VENUE_ACTION_ROLE:
        return None
    settings = venue_routing.live_settings(connection)
    override = venue_routing.read_ticket_override(connection, ticket.repo, ticket.ticket_id)
    if settings.version is None and override == "auto":
        return None
    effective_action = (
        "rebase"
        if is_rebase or kind == "rebase"
        else ("merge-only" if kind == "merge-only" else action)
    )
    qa = ticket.factory.qa
    repo_cloud_ready = bool(qa is not None and any(r.name in _CLOUD_DEV_RUNNERS for r in qa.runners))
    prefer_cloud_paths = () if qa is None else tuple(qa.paths)
    prior_build = (
        prior_build_venue(connection, ticket.repo, ticket.ticket_id)
        if action == "fix" and effective_action == "fix"
        else None
    )
    has_cap = (
        (
            local_has_capacity()
            if settings.effective_policy(ticket.repo) == "local-first-cloud-overflow"
            else True
        )
        if callable(local_has_capacity)
        else local_has_capacity
    )
    decision = venue_routing.resolve_venue(
        venue_routing.VenueRequest(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            role=VENUE_ACTION_ROLE[action],
            action=effective_action,
            touched_paths=_ticket_touched_paths(ticket),
            repo_cloud_ready=repo_cloud_ready,
            cross_family_cloud_review_ready=False,
            local_has_capacity=has_cap,
            prefer_cloud_paths=prefer_cloud_paths,
            prior_build_venue=prior_build,
            required_capabilities=tuple(required_capabilities),
        ),
        settings,
        ticket_override=override,
    )
    return decision.to_job_detail()
