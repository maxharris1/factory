"""Pure shared types, constants, and query helpers used across dispatcher mixins.

Keeps cross-cutting rule helpers out of mixin modules so mixins and sub-rule
packages (`caps/`, `verdict/`) have zero cross-mixin runtime imports.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Literal

from lib import job_detail
from lib.dispatch.helpers import (
    _detail_field,
    _detail_round_number,
    _matching_head,
    _scope,
)
from lib.dispatch.retry import _newest_harness_job
from lib.dispatch.types import TrackedTicket
from lib.feeder_gates import path_matches
from lib.job_detail import as_object, load_row
from lib.update_check import RetargetDelta

# --- Rebase & retarget helpers (re-exported by lib/dispatch/rebase.py) --------

LEAVES_MERGE_QUEUE = frozenset({"merge-queue", "waiting-external"})
APPROVAL = ("approved_head", "approved_at", "approve_comment_id")


@dataclass(frozen=True)
class RebaseStep:
    from_state: str
    from_head: str
    round: int
    approved_head: str | None = None
    approved_at: float | None = None
    approve_comment_id: str | None = None
    onto_from: str | None = None
    parent_head: str | None = None
    handoff_approved_head: str | None = None
    handoff_approve_comment_id: str | None = None
    handoff_review_round: int | None = None
    port: bool | None = None

    @property
    def review_round(self) -> int:
        return self.round if self.from_state == "capped" else self.round + 1

    def block(self) -> dict[str, object]:
        return {name: value for name, value in asdict(self).items() if value is not None}

    def approval(self) -> dict[str, object]:
        return {name: getattr(self, name) for name in APPROVAL if getattr(self, name) is not None}


def answers_rebase_review(connection: sqlite3.Connection, ticket: TrackedTicket, round_number: int) -> bool:
    rows = connection.execute(
        """
        SELECT head, detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
        ORDER BY rowid DESC
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchall()
    row = next((row for row in rows if _detail_field(row["detail"], "source") != "qa-evidence"), None)
    return (
        row is not None
        and _detail_round_number(row["detail"]) == round_number
        and _detail_field(row["detail"], "source") == "rebase"
        and _matching_head(str(row["head"] or ""), ticket.current_head) is not None
    )


def parent_overlap(delta: RetargetDelta, shared: tuple[str, ...]) -> tuple[str, ...]:
    patterns = [
        pattern
        for pattern in shared
        if any(path_matches((pattern,), path) for path in delta.parent_files)
    ]
    return tuple(
        sorted(
            path
            for path in delta.child_files
            if path in delta.parent_files or path_matches(patterns, path)
        )
    )


def newest_rebase(connection: sqlite3.Connection, key: tuple[str, str]) -> RebaseStep | None:
    job = _newest_harness_job(connection, key)
    if job is None or job.request.action != "fix":
        return None
    detail = as_object(job.request.detail) or {}
    if detail.get("kind") != "rebase":
        return None
    return RebaseStep(**detail["rebase"])


def reviews_port(connection: sqlite3.Connection, key: tuple[str, str], round_number: int) -> bool:
    """Whether round_number is the first review round after the ticket's newest port recovery."""
    row = connection.execute(
        """
        SELECT id, detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND dedupe_key LIKE 't-port:%'
        ORDER BY rowid DESC LIMIT 1
        """,
        key,
    ).fetchone()
    if row is None:
        return False
    detail = as_object(load_row(connection, row["id"], row["detail"])) or {}
    return RebaseStep(**detail["rebase"]).review_round == round_number


def carries(delta: RetargetDelta | None, shared: tuple[str, ...]) -> bool:
    return (
        delta is not None
        and delta.own_patch_before is not None
        and delta.own_patch_before == delta.own_patch_after
        and not parent_overlap(delta, shared)
    )


# --- Stop & review-round helpers (re-exported by verdict/repeat.py & shipped.py) ---

Stop = Literal["repeat", "capped", "stalled", "unsat"]


@dataclass(frozen=True)
class StopOption:
    name: str
    consequence: str


def _starts_with_option(words: str, name: str) -> bool:
    return words.lower().startswith(name.lower()) and (
        len(words) == len(name) or not words[len(name)].isalnum()
    )


def _format_choice(name: str, words: str) -> str:
    if not words:
        return name
    if _starts_with_option(words, name):
        return f"{name}{words[len(name):]}"
    return f"{name}: {words}"


_SPLIT = StopOption("Split", "Close this PR and file smaller tickets. No more rounds run here.")
OVERRULE = StopOption(
    "Overrule the finding",
    "An approver's /go that names this option records the decision and queues one review of the current head "
    "at this round. No fix is queued and no round is spent. "
    "Later briefs quote the decision, so the reviewer does not block on it again.",
)
_CAPPED_OPTIONS = (
    StopOption("Another round", "An approver's /go adds one round and queues the fix."),
    OVERRULE,
    _SPLIT,
)
STOP_OPTIONS: dict[Stop, tuple[StopOption, ...]] = {
    "repeat": (
        StopOption(
            "Another round",
            "An approver's /go resumes the paused fix on this finding. At the review cap it also adds one round.",
        ),
        OVERRULE,
        _SPLIT,
    ),
    "capped": _CAPPED_OPTIONS,
    "stalled": _CAPPED_OPTIONS,
    "unsat": (
        StopOption(
            "Change the criterion",
            "An answers, a planning go or an approver's /go with the new wording "
            "resumes the review at the same round against it. "
            "No round is spent.",
        ),
        StopOption(
            "Fix round",
            "An approver's go with state=building sends the builder a fix round. The round counts.",
        ),
        _SPLIT,
    ),
}

ACCEPTED_REVISE_OUTCOMES = (
    "queued-review-fix",
    "answered-fix",
    "capped-review",
    "waiting-max-repeat",
    "waiting-max-unsat",
)


@dataclass(frozen=True)
class StopRecord:
    verdict_id: str
    stop: Literal["capped", "stalled", "repeat"]
    finding_ids: frozenset[str]
    released_by: Literal["approver", "engine"] | None
    complete: bool = True


def _held_row(connection: sqlite3.Connection, ticket: TrackedTicket) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT review_events.outcome, review_events.comment_id, review_events.stop FROM ticket_state
        JOIN review_events
          ON review_events.repo = ticket_state.repo
         AND review_events.ticket_id = ticket_state.ticket_id
        WHERE ticket_state.repo = ? AND ticket_state.ticket_id = ?
          AND (
            (ticket_state.workflow_state = 'waiting-max'
             AND review_events.comment_id = ticket_state.paused_question_id
             AND review_events.outcome IN ('waiting-max-repeat', 'waiting-max-unsat'))
            OR (ticket_state.workflow_state = 'capped'
                AND review_events.outcome = 'capped-review')
          )
        ORDER BY review_events.rowid DESC LIMIT 1
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()


def _held_kind(row: sqlite3.Row) -> Stop:
    held: dict[str, Stop] = {"waiting-max-repeat": "repeat", "waiting-max-unsat": "unsat"}
    return held.get(str(row["outcome"])) or ("stalled" if row["stop"] == "stalled" else "capped")


def _stopped_rule(wake: str) -> str:
    return str(json.loads(wake)["detail"]).split(", ", 1)[0].removeprefix("repeat-block: ")


def _repeat_finding(connection: sqlite3.Connection, ticket: TrackedTicket, verdict_id: str) -> frozenset[str]:
    wake = connection.execute(
        "SELECT id, detail FROM jobs WHERE dedupe_key = ?",
        (f"t3-repeat:{_scope(ticket.repo, ticket.ticket_id)}:{verdict_id}",),
    ).fetchone()
    if wake is not None:
        return frozenset({_stopped_rule(str(job_detail.load_row(connection, wake["id"], wake["detail"])))})
    ruled = connection.execute(
        """
        SELECT finding_ids FROM engine_decisions
        WHERE lower(repo) = ? AND ticket_id = ? AND site = 'repeat' AND subject = ?
        """,
        (ticket.repo.lower(), ticket.ticket_id, verdict_id),
    ).fetchone()
    return frozenset() if ruled is None else frozenset(json.loads(ruled["finding_ids"]))


def _approved_round(shipped: tuple[str, int | None] | None, review_round: int) -> int:
    """The round a handed-off ticket has completed (#108): its shipped
    APPROVE's round, never below review_round, since rounds a reopen ran
    after that APPROVE count too (#1197); one past review_round when that
    APPROVE names none."""
    if shipped is not None and shipped[1] is not None:
        return max(shipped[1], review_round)
    return review_round + 1
