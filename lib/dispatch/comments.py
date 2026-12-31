"""Comment processing: process, per-comment dispatch, edited comments and handled bookkeeping."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from lib import attention, job_detail, ticket_memory
from lib.approve_rule import open_blocking
from lib.approver_commands import SlashQa, SlashQaWaive, parse_slash_go, parse_slash_qa, parse_slash_qa_waive
from lib.dispatch.bookkeeping import locked_write
from lib.dispatch.constants import (
    FINISHED_STATES,
    OK_UNREAD,
    ORCHESTRATOR,
    SHIP_ERROR_LIMIT,
    UNREGISTERED_REVIEW,
    WATCHED_STATES,
    WORKER_KINDS,
)
from lib.dispatch.decisions import Decision
from lib.dispatch.errors_text import safe_ship_error
from lib.dispatch.helpers import (
    ACTED_VERDICT_OUTCOMES,
    _REJECTED_OUTCOMES,
    _acted_verdict,
    _base_mismatch,
    _comment_order,
    _evidence_job_mismatch,
    _holds,
    _is_evidence_check_approve,
    _is_nonblocking_evidence_verdict,
    _matching_head,
    _redrive_eligible,
    _round_number,
    trusted_bots,
)
from lib.dispatch.types import (
    Comment,
    Registration,
    RetryableShipError,
    RetryableStateError,
    RouteError,
    TrackedTicket,
)
from lib.handoff import HandoffError, parse_comment
from lib.knowledge_claims import (
    ClaimId,
    ClaimRevision,
    KnowledgeClaim,
    claim_from_ticket_decision,
)
from lib.knowledge_store import KnowledgeStore
from lib.markdown_items import MARKDOWN
from lib.orch_yml import Approvals
from lib.project_identity import ProjectIdentityRegistry
from lib.queue import JobRequest
from lib.redact import redact
from lib.role_router import deferred_error, routing_paired
from lib.wait import is_locked

if TYPE_CHECKING:
    from lib.evidence.receipt import EvidenceReceipt
    from lib.handoff_check import ReceiptLookup

_RECOVERS_EDITED = {
    "ready": frozenset({"queued-review", "answered-review", "queued-ci-fix"}),
    "verdict": frozenset(
        {"answered-fix", "approve-ci-red-fix", "approve-ci-base-update", "held-base-update"}
    ),
}

_STRANDED_AT = 2
# The dashboard's lib.dashboard.LINE_LIMIT, the shortest cut of any surface.
_ALERT_CHARS = 300

_RESUMED_OUTCOMES = frozenset(
    {
        "resumed-plan",
        "resumed-build",
        "resumed-review",
        "resumed-fix",
        "resumed-update-from-main",
        "resumed-clarify",
        "resumed-qa",
        "resumed-ci-handoff",
    }
)

_ACCEPTED_MEMORY_OUTCOMES: dict[str, frozenset[str]] = {
    "ready": frozenset(
        {"queued-review", "answered-review", "queued-ci-fix", "stuck-ci-red-3", "stuck-base-update-failed-2"}
    ),
    "verdict": ACTED_VERDICT_OUTCOMES
    | frozenset(
        {
            "stuck-ci-red-3",
            "stuck-base-update-failed-2",
            "approve-ci-red",
            "approve-ci-red-fix",
            "approve-ci-base-update",
            "answered-fix",
            "waiting-max-repeat",
            "waiting-max-unsat",
            "evidence-check-revise-reported",
            "evidence-check-blocked",
            "evidence-check-approved",
        }
    ),
    "qa": frozenset({"qa-reported"}),
    "answers": _RESUMED_OUTCOMES | frozenset({"abandoned", "handed-off"}),
    "go": _RESUMED_OUTCOMES
    | frozenset(
        {
            "overruled-finding",
            "queued-fix",
            "queued-blocked-review",
            "queued-hold-changes",
            "queued-stranded-review",
        }
    ),
    "rebase": frozenset({"queued-rebase"}),
}

_QA_SCENARIO_ID = re.compile(r"^qa-[1-9][0-9]*$")
_QA_UNSUCCESSFUL_WORDS = frozenset({"Failed", "Drift", "Not run", "Unverified"})
_CLAIM_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_MAX_CLAIM_STATEMENT_LEN = 4096


@dataclass(frozen=True)
class AcceptedCommentSource:
    comment: Comment
    outcome: str
    head: str | None
    decisions: tuple[Decision, ...] = ()
    failed_checks: tuple[str, ...] = ()


def is_accepted_memory_outcome(kind: str | None, outcome: str) -> bool:
    if not kind or not outcome or outcome.startswith(_REJECTED_OUTCOMES):
        return False
    allowed = _ACCEPTED_MEMORY_OUTCOMES.get(kind)
    return allowed is not None and outcome in allowed


def _sanitize_claim_text(text: str, *, max_len: int | None = None) -> str:
    cleaned = _CLAIM_TEXT_CONTROL.sub(" ", text).strip()
    if max_len is None or len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


def _trusted_bots_for_author(
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals,
    author: str,
) -> frozenset[str]:
    bots = trusted_bots(trusted_logins, author)
    app_bot = approvals.app_bot(author)
    if app_bot is None:
        return bots
    return bots & {app_bot}


def _app_may_post_kind(approvals: Approvals, author: str, kind: str) -> bool:
    app_bot = approvals.app_bot(author)
    return app_bot in (None, ORCHESTRATOR) or kind in WORKER_KINDS


def _trusted_handoff(
    comment: Comment,
    fields: Mapping[str, str],
    expected_bot: str,
    *,
    role: str,
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals,
) -> bool:
    if (
        expected_bot == ORCHESTRATOR
        and role == "orchestrator"
        and fields.get("from") == "approver"
        and fields.get("role") == "approver"
        and approvals.may_approve_or_trusted(comment.author, trusted_logins.get("github", ()))
        and approvals.app_bot(comment.author) is None
    ):
        return True
    return (
        fields.get("from") == expected_bot
        and fields.get("role") == role
        and expected_bot in _trusted_bots_for_author(trusted_logins, approvals, comment.author)
        and _app_may_post_kind(approvals, comment.author, fields.get("kind", ""))
    )


def _approver_go_handoff(
    comment: Comment,
    fields: Mapping[str, str],
    approvals: Approvals,
) -> bool:
    identity = (fields.get("from"), fields.get("role"))
    return (
        identity in ((ORCHESTRATOR, "orchestrator"), ("approver", "approver"))
        and approvals.may_approve(comment.author)
        and approvals.app_bot(comment.author) is None
    )


def _is_trusted_memory_source(
    comment: Comment,
    kind: str,
    fields: Mapping[str, str] | None,
    *,
    outcome: str,
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals | None,
) -> bool:
    policy = approvals or Approvals()
    if fields is None:
        return (
            kind == "go"
            and policy.may_approve(comment.author)
            and policy.app_bot(comment.author) is None
        )
    if kind == "answers":
        if outcome == "handed-off" and not policy.may_approve(comment.author):
            return False
        return _trusted_handoff(
            comment,
            fields,
            ORCHESTRATOR,
            role="orchestrator",
            trusted_logins=trusted_logins,
            approvals=policy,
        )
    if kind in ("go", "rebase"):
        return _trusted_handoff(
            comment,
            fields,
            ORCHESTRATOR,
            role="orchestrator",
            trusted_logins=trusted_logins,
            approvals=policy,
        ) or _approver_go_handoff(comment, fields, policy)
    if kind == "qa":
        return (
            fields.get("from") == ORCHESTRATOR
            and fields.get("role", "qa") == "qa"
            and ORCHESTRATOR in _trusted_bots_for_author(trusted_logins, policy, comment.author)
            and _app_may_post_kind(policy, comment.author, kind)
        )
    sender = fields.get("from")
    if sender is None:
        return False
    expected_role = {"ready": "builder", "verdict": "reviewer"}.get(kind)
    if expected_role is None:
        return False
    return _trusted_handoff(
        comment,
        fields,
        sender,
        role=expected_role,
        trusted_logins=trusted_logins,
        approvals=policy,
    )


def _qa_unsuccessful_scenarios(body: str) -> tuple[str, ...]:
    tokens = MARKDOWN.parse(body)
    found: list[str] = []
    quoted = 0
    row: list[str] = []
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            quoted += 1
        elif token.type == "blockquote_close":
            quoted -= 1
        elif quoted:
            continue
        elif token.type == "tr_open":
            row = []
        elif token.type == "inline" and index > 0 and tokens[index - 1].type == "td_open":
            row.append(token.content.strip())
        elif token.type == "tr_close" and len(row) >= 2:
            scenario_id = row[0]
            if _QA_SCENARIO_ID.fullmatch(scenario_id) and any(
                cell in _QA_UNSUCCESSFUL_WORDS for cell in row[1:]
            ):
                found.append(scenario_id)
    return tuple(dict.fromkeys(found))


def _combined_known_receipts(
    accepted: Sequence[EvidenceReceipt],
    external: ReceiptLookup | None,
) -> ReceiptLookup | None:
    if not accepted:
        return external
    recent = tuple(reversed(accepted))
    if external is None:
        return recent
    if not isinstance(external, Mapping) and not callable(external):
        return recent + tuple(external)

    def lookup(object_key: str) -> EvidenceReceipt | None:
        for item in recent:
            if item.object_key == object_key:
                return item
        if isinstance(external, Mapping):
            return external.get(object_key)
        return external(object_key)

    return lookup


def _source_notes(
    source: AcceptedCommentSource,
    fields: Mapping[str, str] | None,
    body: str,
    *,
    known_receipts: ReceiptLookup | None = None,
) -> tuple[tuple[ticket_memory.Note, ...], tuple[EvidenceReceipt, ...]]:
    from lib.handoff_check import validate_handoff_delta

    notes: list[ticket_memory.Note] = []
    accepted_receipts: tuple[EvidenceReceipt, ...] = ()
    head = source.head or None
    if fields is not None:
        validation = validate_handoff_delta(
            source.comment.body,
            head=head,
            now=math.floor(source.comment.created_at),
            known_receipts=known_receipts,
        )
        if validation.ok and validation.delta is not None:
            delta = validation.delta
            if head is not None:
                accepted_receipts = delta.receipts
            referenced_receipts = {key for fix in delta.fixes for key in fix.receipts}
            for fix in delta.fixes:
                text = _sanitize_claim_text(
                    f"{fix.finding} ({fix.result}): {fix.change}",
                    max_len=_MAX_CLAIM_STATEMENT_LEN,
                )
                if not text:
                    continue
                if fix.result == "pass":
                    if head is not None:
                        notes.append(ticket_memory.Note("proof", text))
                else:
                    notes.append(ticket_memory.Note("failed-approach", text))
            if head is not None:
                for receipt in delta.receipts:
                    if receipt.object_key in referenced_receipts:
                        continue
                    text = _sanitize_claim_text(
                        f"{receipt.requirement_id}: {receipt.claim} ({receipt.observation})",
                        max_len=_MAX_CLAIM_STATEMENT_LEN,
                    )
                    if text:
                        notes.append(ticket_memory.Note("proof", text))
        if fields.get("kind") == "verdict" and fields.get("verdict") in ("REVISE", "BLOCKED"):
            blocking_ids = tuple(dict.fromkeys(open_blocking(body)))
            if blocking_ids:
                notes.append(
                    ticket_memory.Note(
                        "failed-approach",
                        _sanitize_claim_text(
                            f"Open blocking findings: {', '.join(blocking_ids)}",
                            max_len=_MAX_CLAIM_STATEMENT_LEN,
                        ),
                    )
                )
            elif fields.get("verdict") == "BLOCKED":
                check = fields.get("check")
                notes.append(
                    ticket_memory.Note(
                        "failed-approach",
                        f"Verdict BLOCKED ({check})" if check else "Verdict BLOCKED",
                    )
                )
        elif fields.get("kind") == "qa" and fields.get("result") in ("FAIL", "BLOCKED"):
            result = fields["result"]
            cause = fields.get("cause")
            runner = fields.get("runner")
            scope = fields.get("scope")
            scenarios = _qa_unsuccessful_scenarios(body)
            label = f"QA {result} ({cause})" if cause else f"QA {result}"
            details: list[str] = []
            if runner:
                details.append(f"runner={runner}")
            if scope:
                details.append(f"scope={scope}")
            if scenarios:
                details.append(f"scenarios={', '.join(scenarios)}")
            summary = f"{label}: {'; '.join(details)}" if details else label
            notes.append(
                ticket_memory.Note(
                    "failed-approach",
                    _sanitize_claim_text(summary, max_len=_MAX_CLAIM_STATEMENT_LEN),
                )
            )
    failed_checks = tuple(
        dict.fromkeys(
            cleaned
            for raw in source.failed_checks
            if (cleaned := " ".join(redact(raw).split()))
        )
    )
    if failed_checks:
        notes.append(
            ticket_memory.Note(
                "failed-approach",
                _sanitize_claim_text(
                    f"Failed checks: {', '.join(failed_checks)}",
                    max_len=_MAX_CLAIM_STATEMENT_LEN,
                ),
            )
        )
    return tuple(notes[: ticket_memory.MAX_NOTES]), accepted_receipts


def _normalized_question(question: str) -> str:
    return " ".join(question.split()).casefold()


def _decision_claim_key(
    project: str,
    repo_key: str,
    ticket_id: str,
    decision: Decision,
) -> str:
    identity = (project, repo_key, ticket_id, decision.answer_id)
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return f"ticket-memory.{digest[:16]}.{decision.position:03d}.decision"


def claims_from_accepted_sources(
    registry: ProjectIdentityRegistry,
    repo: str,
    ticket_id: str,
    sources: Iterable[AcceptedCommentSource],
    *,
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals | None = None,
    known_receipts: ReceiptLookup | None = None,
) -> tuple[KnowledgeClaim, ...]:
    binding = registry.resolve_binding(repo)
    ordered = sorted(sources, key=lambda source: _comment_order(source.comment))
    external_receipts: ReceiptLookup | None = (
        tuple(known_receipts)
        if known_receipts is not None and not isinstance(known_receipts, Mapping) and not callable(known_receipts)
        else known_receipts
    )
    seen_comments: set[str] = set()
    seen_decisions: set[tuple[str, int]] = set()
    prior_decisions: dict[str, list[ClaimId]] = {}
    accepted_receipts: list[EvidenceReceipt] = []
    claims: list[KnowledgeClaim] = []

    for source in ordered:
        comment = source.comment
        if comment.id in seen_comments:
            continue
        seen_comments.add(comment.id)
        if comment.edited_at is not None:
            continue
        fields: dict[str, str] | None
        try:
            handoff = parse_comment(comment.body)
            fields = handoff.as_dict()
            kind = fields.get("kind")
            body = handoff.body
        except HandoffError:
            if parse_slash_go(comment.body) is None:
                continue
            fields = None
            kind = "go"
            body = comment.body
        if not is_accepted_memory_outcome(kind, source.outcome):
            continue
        assert kind is not None
        if not _is_trusted_memory_source(
            comment,
            kind,
            fields,
            outcome=source.outcome,
            trusted_logins=trusted_logins,
            approvals=approvals,
        ):
            continue

        head = source.head or None
        notes, new_receipts = _source_notes(
            source,
            fields,
            body,
            known_receipts=_combined_known_receipts(accepted_receipts, external_receipts),
        )
        if new_receipts:
            accepted_receipts.extend(new_receipts)
        if notes:
            url = (
                comment.url.strip()
                if comment.url and comment.url.strip()
                else f"{binding.normalized_repo}#{ticket_id}:comment:{comment.id}"
            )
            accepted = ticket_memory.AcceptedHandoff(
                comment_id=comment.id,
                author=comment.author,
                url=url,
                accepted_at=datetime.fromtimestamp(comment.created_at, tz=timezone.utc),
                head=head,
            )
            claims.extend(
                ticket_memory.claims_from_handoff(
                    registry,
                    repo,
                    ticket_id,
                    accepted,
                    notes,
                )
            )

        revision = (
            ClaimRevision(version=1, git_sha=head, ref=binding.trusted_ref)
            if head is not None
            else None
        )
        for decision in sorted(source.decisions, key=lambda item: (item.position, item.answer_id)):
            decision_key = (decision.answer_id, decision.position)
            if decision_key in seen_decisions:
                continue
            seen_decisions.add(decision_key)
            question_key = _normalized_question(decision.question)
            clean_choice = _sanitize_claim_text(decision.choice, max_len=_MAX_CLAIM_STATEMENT_LEN)
            if not clean_choice:
                continue
            clean_question = _sanitize_claim_text(decision.question)
            bounded_decision = (
                decision
                if clean_choice == decision.choice and clean_question == decision.question
                else replace(decision, question=clean_question, choice=clean_choice)
            )
            claim = claim_from_ticket_decision(
                bounded_decision,
                registry=registry,
                repo=repo,
                ticket_id=ticket_id,
                claim_key=_decision_claim_key(
                    str(binding.project_id),
                    str(binding.repo_key),
                    ticket_id,
                    decision,
                ),
                revision=revision,
            )
            if question_key:
                prior = prior_decisions.setdefault(question_key, [])
                if prior:
                    claim = replace(claim, supersedes=tuple(prior))
                prior.append(claim.claim_id)
            claims.append(claim)

    return tuple(claims)


def rebuild_ticket_memory(
    store: KnowledgeStore,
    registry: ProjectIdentityRegistry,
    repo: str,
    ticket_id: str,
    sources: Iterable[AcceptedCommentSource],
    *,
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals | None = None,
    known_receipts: ReceiptLookup | None = None,
) -> int:
    claims = claims_from_accepted_sources(
        registry,
        repo,
        ticket_id,
        sources,
        trusted_logins=trusted_logins,
        approvals=approvals,
        known_receipts=known_receipts,
    )
    return ticket_memory.record(store, claims)


def _comment_kind_and_head(comment: Comment) -> tuple[str | None, str | None]:
    try:
        fields = parse_comment(comment.body).as_dict()
    except HandoffError:
        if parse_slash_go(comment.body) is not None:
            return "go", None
        return None, None
    return fields.get("kind"), fields.get("head") or None


def _load_ticket_decisions(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
) -> dict[str, tuple[Decision, ...]]:
    rows = connection.execute(
        """
        SELECT answer_id, position, question, options, choice, answerer, answered_at, url
        FROM decisions
        WHERE repo = ? AND ticket_id = ?
        ORDER BY answer_id, position
        """,
        (repo.lower(), ticket_id),
    ).fetchall()
    grouped: dict[str, list[Decision]] = {}
    for row in rows:
        try:
            parsed_options = json.loads(row["options"])
        except (TypeError, ValueError):
            parsed_options = ()
        options = (
            tuple(str(item) for item in parsed_options)
            if isinstance(parsed_options, list)
            else ()
        )
        answer_id = str(row["answer_id"])
        grouped.setdefault(answer_id, []).append(
            Decision(
                question=str(row["question"]),
                options=options,
                choice=str(row["choice"]),
                answerer=str(row["answerer"]),
                answered_at=float(row["answered_at"]),
                url=None if row["url"] is None else str(row["url"]),
                answer_id=answer_id,
                position=int(row["position"]),
            )
        )
    return {answer_id: tuple(items) for answer_id, items in grouped.items()}


def _ci_failed_checks_for(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
) -> dict[str, tuple[str, ...]]:
    rows = connection.execute(
        """
        SELECT id, source_comment_id, detail
        FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action = 'fix' AND detail IS NOT NULL
        ORDER BY created_at, rowid
        """,
        (repo.lower(), ticket_id),
    ).fetchall()
    grouped: dict[str, list[str]] = {}
    for row in rows:
        try:
            loaded = job_detail.load_row(connection, str(row["id"]), row["detail"])
        except (job_detail.JobDetailError, OSError, ValueError):
            continue
        detail = job_detail.as_object(loaded)
        if detail is None:
            continue
        evidence = detail.get("evidence")
        ci = evidence.get("ci") if isinstance(evidence, dict) else None
        checks = ci.get("failed_checks") if isinstance(ci, dict) else None
        if not isinstance(checks, list):
            continue
        names = [name for name in checks if isinstance(name, str) and name]
        if names:
            grouped.setdefault(str(row["source_comment_id"]), []).extend(names)
    return {
        comment_id: tuple(dict.fromkeys(names))
        for comment_id, names in grouped.items()
    }


def _accepted_sources(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
) -> tuple[AcceptedCommentSource, ...]:
    rows = connection.execute(
        """
        SELECT comment_id, outcome FROM handled_comments
        WHERE repo = ? AND ticket_id = ?
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchall()
    if not rows:
        return ()
    by_id = {comment.id: comment for comment in ticket.comments}
    accepted_rows: list[tuple[Comment, str, str | None]] = []
    for row in rows:
        comment = by_id.get(str(row["comment_id"]))
        if comment is None:
            continue
        kind, head = _comment_kind_and_head(comment)
        outcome = str(row["outcome"])
        if not is_accepted_memory_outcome(kind, outcome):
            continue
        accepted_rows.append((comment, outcome, head))
    if not accepted_rows:
        return ()
    decisions_by_answer = _load_ticket_decisions(connection, ticket.repo, ticket.ticket_id)
    failed_checks_by_comment = _ci_failed_checks_for(connection, ticket.repo, ticket.ticket_id)
    accepted_rows.sort(key=lambda item: _comment_order(item[0]))
    return tuple(
        AcceptedCommentSource(
            comment=comment,
            outcome=outcome,
            head=head,
            decisions=decisions_by_answer.get(comment.id, ()),
            failed_checks=failed_checks_by_comment.get(comment.id, ()),
        )
        for comment, outcome, head in accepted_rows
    )


def rebuild_from_state_db(
    state_path: Path | str,
    ticket: TrackedTicket,
    *,
    registry: ProjectIdentityRegistry,
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    approvals: Approvals | None = None,
    store: KnowledgeStore | None = None,
    known_receipts: ReceiptLookup | None = None,
) -> int:
    path = Path(state_path)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        sources = _accepted_sources(connection, ticket)
    finally:
        connection.close()
    target = KnowledgeStore(path) if store is None else store
    return rebuild_ticket_memory(
        target,
        registry,
        ticket.repo,
        ticket.ticket_id,
        sources,
        trusted_logins=trusted_logins,
        approvals=approvals,
        known_receipts=known_receipts,
    )


def _newest_within(named: Sequence[str], room: int) -> str:
    """The newest entries that fit in room, oldest first, then how many were left out."""
    for start in range(len(named)):
        text = ", ".join([*named[start:], *([f"{start} earlier"] if start else [])])
        if len(text) <= room:
            return text
    return f"{len(named)} earlier"


def _pending_job(connection: sqlite3.Connection, key: tuple[str, str]) -> bool:
    return (
        connection.execute(
            """
            SELECT 1 FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND recipient != 'grok'
              AND (state IN ('queued', 'running') OR (state = 'failed' AND failure_handled = 0))
            """,
            key,
        ).fetchone()
        is not None
    )


def _alert_raised_at(connection: sqlite3.Connection, key: tuple[str, str]) -> float | None:
    row = connection.execute(
        "SELECT raised_at FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
        (*key, UNREGISTERED_REVIEW),
    ).fetchone()
    return None if row is None else float(row["raised_at"])


class CommentsMixin:
    def process(self, ticket: TrackedTicket) -> None:
        if not routing_paired():
            self.record_poll_exception(ticket.repo, ticket.ticket_id, deferred_error())
            return
        if self.ownership.not_ours(ticket) or self._held_without_branch(ticket):
            return
        try:
            self._process(ticket)
            try:
                self._reconcile_unregistered_alert(
                    self._polled.get((ticket.repo.lower(), ticket.ticket_id), ticket)
                )
            except Exception as exc:
                self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        finally:
            try:
                self._drain_skipped_wakes(ticket)
            except Exception as exc:
                self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)

    def _held_without_branch(self, ticket: TrackedTicket) -> bool:
        """True while a Linear ticket has no branch to work on. Its comments stay
        unhandled, so a go is acted on once Linear gives a usable name. Only a trusted
        abandonment is acted on now."""
        fault = None if ticket.merged or ticket.closed else ticket.branch_fault
        key = (ticket.repo, ticket.ticket_id, attention.LINEAR_BRANCH_HELD)
        with self._connect() as connection:
            raised = connection.execute(
                "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (ticket.repo.lower(), *key[1:]),
            ).fetchone()
        if fault is None:
            if raised is not None:
                self.clear_attention(*key)
            return False
        if self._abandoned_while_held(ticket):
            return True
        if raised is None or raised["detail"] != fault[:SHIP_ERROR_LIMIT]:
            self.flag_attention(*key, fault)
        return True

    def _abandoned_while_held(self, ticket: TrackedTicket) -> bool:
        """A trusted abandonment starts nothing, so it is the one comment a hold lets
        through. One that is refused stays unhandled, like the others."""
        if self._finished_identity(ticket.repo, ticket.ticket_id):
            return self._is_abandoned(ticket.repo, ticket.ticket_id)
        for comment in sorted(ticket.comments, key=_comment_order):
            if comment.edited_at is not None or self._is_handled(ticket, comment.id):
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] != "answers" or fields.get("state") != "abandoned":
                continue
            outcome = self._t5_abandoned(ticket, comment, fields)
            if outcome == "abandoned":
                self._mark_handled(ticket, comment.id, outcome)
                return True
        return False

    def _process(self, ticket: TrackedTicket) -> None:
        self._silent_ci_waits.pop((ticket.repo.lower(), ticket.ticket_id), None)
        self._remember_links(ticket, ticket.comments)
        self._remember_no_ci_base(ticket)
        if self._reopen_emptied_pull(ticket):
            return
        if self._reopen_own_close(ticket):
            return
        try:
            ticket = self._routed(ticket)
        except RouteError as error:
            if self._closed_unfinished(ticket):
                self._abandon_closed(ticket)
            else:
                self._reject_route(ticket, error)
            return
        if not ticket.closed and self._closed_unfinished(ticket):
            self._abandon_closed(ticket)
            return
        self._retarget_off_queued_jobs(ticket)
        ticket, held = self._advance_stack(ticket)
        key = (ticket.repo.lower(), ticket.ticket_id)
        self._polled[key] = ticket
        self._reconcile_ci_silence(ticket)
        self._reconcile_main_fix_proof_unavailable(ticket)
        if held:
            if self._sync_base_mismatch(ticket) is not None:
                self._reconcile_mismatched_restart(ticket)
            return
        try:
            self._title_pull(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._follow_current_pull(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        if self._closed_unfinished(ticket):
            self._abandon_closed(ticket)
            return
        if self._sync_base_mismatch(ticket) is not None:
            self._reconcile_mismatched_restart(ticket)
            return
        try:
            self.review.apply_engine_grants(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        comments = sorted(ticket.comments, key=_comment_order)
        try:
            self._cancel_answered_jobs(ticket)
            self.ship.redrive_handoffs(ticket)
            self._resume_unannounced_review(ticket)
            self._process_comments(ticket, comments)
            self._reopen_on_reviews(self._polled.get(key, ticket))
            latest = self._polled.get(key, ticket)
            if _base_mismatch(latest) is not None:
                self._reconcile_mismatched_restart(latest)
                return
            self._requeue_unanswered_jobs(ticket)
            self._requeue_refused_reviews(ticket)
            self._review_after_green_rerun(ticket)
            self.ship.reconcile_handoff(self._polled.get(key, ticket))
            self.ship.ensure_handed_off_qa(self._polled.get(key, ticket))
        except BaseException as error:
            try:
                self.ship.settle_external_ships(ticket)
            except Exception as settle_error:
                error.add_note(
                    f"settle also raised {type(settle_error).__name__}: {settle_error}"
                )
            raise
        self.ship.settle_external_ships(ticket)
        self.followups.park(ticket)
        try:
            self.retry.resume_after_held_handoff(self._polled.get(key, ticket))
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self.plan.finish_auto_split(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._watch_ci_silence(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._charge_unannounced_red(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._request_fresh_ci(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._clear_recovered_base_red(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._watch_ci_stale(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self._review_unannounced_green(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self.review.drain_auto_extra(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        try:
            self.qa.follow(self._polled.get(key, ticket))
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)

    def _reconcile_unregistered_alert(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        flag = (*key, UNREGISTERED_REVIEW)
        stranded = self._stranded_verdicts(ticket)
        with self._connect() as connection:
            raised = _alert_raised_at(connection, key)
        if not stranded:
            if raised is not None:
                self.clear_attention(ticket.repo, ticket.ticket_id, UNREGISTERED_REVIEW)
            return
        head = (ticket.current_head or "")[:12]
        detail = (
            f"Safe recovery: an approver may post /go to start one fresh independent review at {head}. "
            "Leave every rejected verdict rejected; do not re-post, edit or replay one, or edit "
            f"orch.db by hand. {len(stranded)} unregistered verdicts, no job pending: "
        )
        named = [
            f"{comment.id}: {self._diagnose_unregistered(ticket, fields)}"
            for comment, fields in stranded
        ]
        detail += _newest_within(named, _ALERT_CHARS - len(detail))
        with self._connect() as connection:
            created = attention.raise_flag(connection, flag, detail, self.queue.now())
        if created and self.log is not None:
            self.log(f"needs attention: {ticket.repo}#{ticket.ticket_id} {UNREGISTERED_REVIEW}")

    def _stranded_verdicts(self, ticket: TrackedTicket) -> list[tuple[Comment, dict[str, str]]]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            rejected = {
                str(row["comment_id"])
                for row in connection.execute(
                    """
                    SELECT comment_id FROM handled_comments
                    WHERE repo = ? AND ticket_id = ? AND outcome = 'rejected-unregistered-verdict'
                    """,
                    key,
                )
            }
        if len(rejected) < _STRANDED_AT:
            return []
        if (
            ticket.current_head is None
            or self._review_context(ticket)[0] != "review"
            or self._is_stuck(ticket)
        ):
            return []
        with self._connect() as connection:
            if _pending_job(connection, key) or self.qa.awaits_report(connection, ticket):
                return []
        latest_handoff = self._latest_review_handoff(ticket)
        stranded = []
        for comment in sorted(ticket.comments, key=_comment_order):
            if comment.edited_at is not None:
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if (
                fields["kind"] != "verdict"
                or _matching_head(fields.get("head") or "", ticket.current_head) is None
                or not self._trusted_reviewer(ticket, comment, fields)
            ):
                continue
            if comment.id in rejected:
                stranded.append((comment, fields))
            elif not _is_evidence_check_approve(fields):
                outcome = self._handled_outcome(ticket, comment.id)
                if outcome is None or (
                    fields.get("verdict") == "APPROVE"
                    and comment.id == latest_handoff
                    and not outcome.startswith(_REJECTED_OUTCOMES)
                ):
                    return []
        return stranded if len(stranded) >= _STRANDED_AT else []

    def _resume_stranded_review(
        self, ticket: TrackedTicket, comment: Comment
    ) -> tuple[bool, str] | None:
        head = ticket.current_head
        state, completed_rounds = self._review_context(ticket)
        if head is None or state != "review":
            return None
        key = (ticket.repo.lower(), ticket.ticket_id)
        review_round = completed_rounds + 1
        dedupe_key = f"review-recover:{key[0]}#{key[1]}:{head}:r{review_round}"
        with self._connect() as connection:
            replayed = connection.execute(
                "SELECT 1 FROM jobs WHERE dedupe_key = ? AND source_comment_id = ?",
                (dedupe_key, comment.id),
            ).fetchone()
            alert = _alert_raised_at(connection, key)
        if replayed is None:
            if not self._stranded_verdicts(ticket):
                return None
            if review_round > self._effective_cap(ticket):
                return True, "rejected-stranded-review-cap"
            try:
                self._require_cross_family_review(ticket, comment.id)
            except RouteError as error:
                self._reject_route(ticket, error)
                return False, "stranded-review-route-rejected"
            ticket = self._fresh_issue(ticket)
            rebase = (
                self._rebase_scope(ticket, comment, head, review_round) if review_round > 1 else None
            )
            fresh = self._fresh_ticket(ticket) or ticket
            if fresh.merged or fresh.closed or fresh.current_head != head:
                return None

            def recover(connection: sqlite3.Connection) -> str | None:
                held = connection.execute(
                    "SELECT state, source_comment_id FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone()
                if held is not None:
                    if held["source_comment_id"] == comment.id:
                        return "queued-stranded-review"
                    if held["state"] in ("queued", "running"):
                        return "stranded-review-already-queued"
                    return "rejected-stranded-review-spent"
                handled = connection.execute(
                    "SELECT 1 FROM handled_comments WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                    (*key, comment.id),
                ).fetchone()
                # Another dispatcher that saw a newer head has cleared the alert this read relied on.
                if handled is not None or _alert_raised_at(connection, key) != alert:
                    return None
                current = connection.execute(
                    """
                    SELECT generation FROM ticket_state
                    WHERE repo = ? AND ticket_id = ?
                      AND workflow_state = 'review' AND review_round = ? AND stuck = 0
                    """,
                    (*key, completed_rounds),
                ).fetchone()
                if (
                    current is None
                    or _pending_job(connection, key)
                    or self.qa.awaits_report(connection, ticket)
                ):
                    return None
                self._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="review",
                        recipient=ticket.factory.reviewer_harness,
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=int(current["generation"]),
                        head=head,
                        detail=self._job_detail(
                            ticket,
                            action="review",
                            head=head,
                            round_number=review_round,
                            instruction=comment.url or f"comment:{comment.id}",
                            rebase=rebase,
                            connection=connection,
                        ),
                    ),
                    dedupe_key=dedupe_key,
                )
                return "queued-stranded-review"

            outcome = locked_write(
                self._connect, recover, site="_resume_stranded_review", ledger=self.lock_ledger
            )
            if outcome != "queued-stranded-review":
                return None if outcome is None else (True, outcome)
        self.qa.enqueue(ticket, comment, head=head, review_round=review_round)
        return True, "queued-stranded-review"

    def _reconcile_mismatched_restart(self, ticket: TrackedTicket) -> None:
        try:
            self._retire_unfinished_close(ticket)
        except Exception as exc:
            self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)

    def _remember_no_ci_base(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        base = ticket.no_ci_base
        with self._connect() as connection:
            if base is None:
                connection.execute("DELETE FROM no_ci_bases WHERE repo = ? AND ticket_id = ?", key)
            else:
                connection.execute(
                    "INSERT INTO no_ci_bases (repo, ticket_id, base) VALUES (?, ?, ?) "
                    "ON CONFLICT (repo, ticket_id) DO UPDATE SET base = excluded.base",
                    (*key, base),
                )

    def _process_comments(
        self,
        ticket: TrackedTicket,
        comments: list[Comment],
        *,
        only_ids: set[str] | None = None,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        if only_ids is None:
            self._remember_verdicts(ticket, comments)
            self._drop_ci_wait_without_comment(ticket, comments)
            self._settle_handled_check_wait(ticket)
        deferred: set[str] = set()
        for comment in comments:
            if only_ids is not None and comment.id not in only_ids:
                continue
            # A ready may re-read the ticket uncached (T2); later comments
            # then see the fresh head.
            ticket = self._polled.get(key, ticket)
            if _base_mismatch(ticket) is not None:
                return
            if self._is_handled(ticket, comment.id):
                continue
            if self._is_abandoned(ticket.repo, ticket.ticket_id):
                self._mark_handled(ticket, comment.id, "ticket-abandoned")
                continue
            fields: dict[str, str] | None
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                fields = None
            if self._after_finish(ticket, comment, fields):
                continue
            if (
                fields is not None
                and fields["kind"] != "brief"
                and comment.edited_at is not None
            ):
                self._reject_edited(ticket, comment)
                continue
            if fields is not None and fields["kind"] == "answers":
                settle = {
                    "abandoned": self._t5_abandoned,
                    "handed-off": self._t5_handed_off,
                }.get(fields.get("state", ""))
                if settle is not None:
                    outcome = settle(ticket, comment, fields)
                    if outcome.startswith("rejected-"):
                        self._wake_comment_problem(ticket, comment, "rejected", outcome)
                    self._mark_handled(ticket, comment.id, outcome)
                    continue
            hooked = self._run_hooks(ticket, comment, fields)
            if hooked is not None:
                handled, outcome = hooked
                if handled:
                    if outcome.startswith("rejected-"):
                        self._wake_comment_problem(
                            ticket, comment, "rejected", outcome
                        )
                    self._mark_handled(ticket, comment.id, outcome)
                continue
            if fields is None:
                if parse_slash_go(comment.body) is not None:
                    outcome = self._slash_go(ticket, comment)
                    self._mark_handled(ticket, comment.id, outcome)
                    if outcome == "resumed-ci-handoff" and deferred:
                        self._process_comments(ticket, comments, only_ids=deferred)
                        deferred.clear()
                elif (ruling := parse_slash_qa(comment.body)) is not None:
                    self._mark_handled(ticket, comment.id, self._slash_qa(ticket, comment, ruling))
                elif (waiver := parse_slash_qa_waive(comment.body)) is not None:
                    self._slash_qa_waive(ticket, comment, waiver)
                continue
            kind = fields["kind"]
            if kind == "ok" and _holds(ticket):
                outcome = self.holds.read_ok(ticket, comment)
                if outcome == OK_UNREAD:
                    continue
                if outcome.startswith("rejected-"):
                    self._wake_comment_problem(ticket, comment, "rejected", outcome)
                self.holds.note_ok(ticket, comment, outcome)
                self._mark_handled(ticket, comment.id, outcome)
                continue
            if kind == "qa":
                if ticket.factory.qa is not None:
                    self._mark_handled(ticket, comment.id, self.qa.record(ticket, comment, fields))
                continue
            if kind not in (
                "go",
                "plan",
                "ready",
                "verdict",
                "questions",
                "answers",
                "retry",
                "rebase",
            ):
                continue
            if kind != "retry" and self._is_stuck(ticket):
                self._ensure_stuck_wake(ticket.repo, ticket.ticket_id)
                ci_wait = self._stuck_on_ci_silence(ticket)
                if ci_wait and kind in ("ready", "verdict"):
                    deferred.add(comment.id)
                    continue
                if not (ci_wait and kind in ("questions", "answers")):
                    self._mark_handled(ticket, comment.id, "ticket-stuck")
                    continue
            if kind in ("ready", "verdict") and self._paused_ci_handoff(ticket):
                deferred.add(comment.id)
                continue
            try:
                if kind == "retry":
                    handled, outcome = self.retry.record(ticket, comment, fields)
                elif kind == "rebase":
                    handled, outcome = self._t_rebase(ticket, comment, fields)
                elif kind == "go":
                    handled, outcome = self._t1(ticket, comment, fields)
                elif kind == "plan":
                    handled, outcome = self.plan.record(ticket, comment, fields)
                elif kind == "ready":
                    handled, outcome = self._t2(ticket, comment, fields)
                elif kind == "verdict":
                    verdict = fields["verdict"]
                    if _is_evidence_check_approve(fields):
                        handled, outcome = self._t4_evidence(ticket, comment, fields)
                    elif (
                        fields.get("check") == "qa-evidence"
                        and ticket.factory.qa is not None
                        and ticket.factory.qa.gate == "report"
                    ):
                        if verdict == "REVISE":
                            handled, outcome = self._t3_evidence_report(ticket, comment, fields)
                        else:
                            handled, outcome = self._t_blocked_evidence_report(ticket, comment, fields)
                    elif (
                        fields.get("check") != "qa-evidence"
                        and self._is_evidence_job_handoff(ticket, comment.id)
                    ):
                        handled, outcome = True, "rejected-evidence-check-job"
                    elif verdict in ("REVISE", "APPROVE") and self._duplicate_verdict(
                        ticket, comment, fields, comments
                    ):
                        # One verdict per review job (#80): a repeat of a
                        # handled verdict starts no job, ship or wake.
                        self._mark_handled(ticket, comment.id, "duplicate-verdict")
                        continue
                    elif (
                        (state := self._review_context(ticket)[0])
                        in ("handed-off", *WATCHED_STATES)
                        and not (
                            state == "merge-queue"
                            and verdict == "REVISE"
                            and fields.get("check") == "qa-evidence"
                        )
                        and self.ship.intent(ticket, comment.id) is None
                    ):
                        # #108: a verdict with no re-entry behind it wakes nobody.
                        self._mark_handled(ticket, comment.id, "after-handoff")
                        continue
                    elif self._blocked_by_another(ticket, comment) and not (
                        verdict == "APPROVE" and self._blocked_evidence_check(ticket)
                    ):
                        handled, outcome = True, "verdict-while-blocked"
                    elif verdict == "REVISE":
                        handled, outcome = self._t3(ticket, comment, fields)
                    elif verdict == "APPROVE":
                        handled, outcome = self._t4(ticket, comment, fields)
                    else:
                        handled, outcome = self._t_blocked(ticket, comment, fields)
                elif kind == "questions":
                    handled, outcome = self._t5_questions(ticket, comment, fields)
                else:
                    handled, outcome = self._t5_answers(ticket, comment, fields)
            except Exception as exc:
                if isinstance(exc, RetryableShipError):
                    self.ship.discard_pending_intent(
                        ticket,
                        comment.id,
                    )
                    raise
                if isinstance(exc, RetryableStateError):
                    raise
                if is_locked(exc):
                    raise RetryableStateError(kind) from exc
                if kind not in ("verdict", "questions", "answers"):
                    raise
                if isinstance(exc, (KeyError, AttributeError, TypeError, AssertionError)):
                    raise
                self._ship_raised(ticket, comment, exc)
                self._mark_handled(
                    ticket,
                    comment.id,
                    f"failed-{kind}-{type(exc).__name__}",
                )
                continue
            if handled:
                if outcome.startswith("rejected-"):
                    self._wake_comment_problem(ticket, comment, "rejected", outcome)
                elif kind == "verdict" and outcome.startswith("stale-"):
                    self._wake_comment_problem(ticket, comment, "stale", outcome)
                elif kind == "verdict" and outcome.startswith("superseded-"):
                    self._wake_comment_problem(ticket, comment, "rejected", outcome)
                if outcome in _RECOVERS_EDITED.get(kind, ()) or (
                    kind == "verdict" and _acted_verdict(outcome)
                ):
                    self.clear_attention(ticket.repo, ticket.ticket_id, "edited-comment")
                self._mark_handled(ticket, comment.id, outcome)
                if outcome == "resumed-ci-handoff" and deferred:
                    self._process_comments(ticket, comments, only_ids=deferred)
                    deferred.clear()

    def _ship_raised(self, ticket: TrackedTicket, comment: Comment, exc: Exception) -> None:
        """comment's pending ship intent failed with exc: mark it failed,
        eligible for one re-drive where the policy allows it."""
        error = safe_ship_error(exc)
        eligible = _redrive_eligible(exc, ticket.factory.ship)
        attention = None if eligible else f"{ticket.factory.ship} ship failed: {error}"
        if not self.ship.mark_intent_failed(
            ticket, comment.id, error, redrive=eligible, ship_failed_detail=attention
        ):
            return
        self.ship.wake_failed(ticket, comment, f"ship raised {error}")

    def _slash_go(self, ticket: TrackedTicket, comment: Comment) -> str:
        if comment.edited_at is not None:
            self._reject_edited(ticket, comment)
            return "rejected-edited"
        if not self.approvals.may_approve(comment.author):
            if not self._trusted_bots(comment):
                return "ignored-slash-go-author"
            self._wake_comment_problem(
                ticket, comment, "go-not-from-approver", "go-not-from-approver"
            )
            return "go-not-from-approver"
        if self._is_stuck(ticket):
            self._ensure_stuck_wake(ticket.repo, ticket.ticket_id)
            return "ticket-stuck"
        resumed = (
            self._overrule_stop(ticket, comment)
            or self._resume_for_max(ticket, comment)
            or self._resume_after_blocked(ticket, comment)
            or self._resume_after_cap(ticket, comment)
            or self._resume_paused(ticket, comment)
            or self._resume_stranded_review(ticket, comment)
        )
        if resumed is not None and resumed[1].startswith("rejected-"):
            self._wake_comment_problem(ticket, comment, "rejected", resumed[1])
        return "slash-go-no-target" if resumed is None else resumed[1]

    def _slash_qa(self, ticket: TrackedTicket, comment: Comment, command: SlashQa) -> str:
        if comment.edited_at is not None:
            return "rejected-edited"
        if not self.approvals.may_approve(comment.author):
            return "qa-ruling-not-from-approver"
        return self.qa.ruling(ticket, comment, command)

    def _slash_qa_waive(self, ticket: TrackedTicket, comment: Comment, command: SlashQaWaive) -> None:
        if comment.edited_at is not None:
            self._reject_edited(ticket, comment, skip_allowed=False)
            return
        if self.approvals.may_approve(comment.author):
            outcome = self.qa.waive(ticket, comment, command)
        else:
            outcome = "rejected-qa-waive-author"
        if outcome.startswith("rejected-"):
            self._wake_comment_problem(ticket, comment, "rejected", outcome, skip_allowed=False)
        self._mark_handled(ticket, comment.id, outcome)

    def _after_finish(
        self, ticket: TrackedTicket, comment: Comment, fields: Mapping[str, str] | None
    ) -> bool:
        if (
            self._review_context(ticket)[0] not in FINISHED_STATES
            or self.ship.intent(ticket, comment.id) is not None
            or (fields is not None and fields["kind"] == "qa" and ticket.factory.qa is not None)
        ):
            return False
        self._mark_handled(ticket, comment.id, "after-merge")
        return True

    def _reject_edited(self, ticket: TrackedTicket, comment: Comment, *, skip_allowed: bool = True) -> None:
        """#18: an orch:v1 comment edited before it was handled is refused."""
        if self._trusted_bots(comment):
            self.flag_attention(
                ticket.repo,
                ticket.ticket_id,
                "edited-comment",
                f"orch:v1 comment {comment.id} was edited before it was handled; "
                "post a new comment instead",
            )
        self._wake_comment_problem(
            ticket, comment, "rejected", "rejected-edited", skip_allowed=skip_allowed
        )
        self._mark_handled(ticket, comment.id, "rejected-edited")

    def _duplicate_verdict(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        comments: Sequence[Comment],
    ) -> bool:
        head = fields.get("head") or ""
        for earlier in comments:
            if earlier.id == comment.id:
                return False
            if earlier.author.lower() != comment.author.lower():
                continue
            try:
                other = parse_comment(earlier.body).as_dict()
            except HandoffError:
                continue
            if (
                other.get("kind") == "verdict"
                and other.get("from") == fields.get("from")
                and other.get("role") == fields.get("role")
                and other.get("verdict") == fields.get("verdict")
                and other.get("check") == fields.get("check")
                and other.get("round") == fields.get("round")
                and _matching_head(other.get("head") or "", head) is not None
                and _acted_verdict(self._handled_outcome(ticket, earlier.id))
                and not self._released_by_overrule(ticket, earlier.id)
            ):
                return True
        return False

    def _released_by_overrule(self, ticket: TrackedTicket, verdict_id: str) -> bool:
        with self._connect() as connection:
            return (
                connection.execute(
                    """
                    SELECT 1 FROM decisions
                    JOIN review_events
                      ON review_events.repo = decisions.repo
                     AND review_events.ticket_id = decisions.ticket_id
                     AND review_events.comment_id = decisions.answer_id
                    WHERE decisions.repo = ? AND decisions.ticket_id = ?
                      AND decisions.question_id = ?
                      AND review_events.outcome = 'overruled-finding'
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, verdict_id),
                ).fetchone()
                is not None
            )

    def _handled_outcome(self, ticket: TrackedTicket, comment_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT outcome FROM handled_comments
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            ).fetchone()
        return None if row is None else str(row["outcome"])

    def _predates(self, ticket: TrackedTicket, comment: Comment, queued_at: float) -> bool:
        if comment.predates(queued_at):
            return True
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM handled_times
                WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND handled_at < ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id, queued_at),
            ).fetchone()
        return row is not None

    def _handled_no_later_than(
        self, ticket: TrackedTicket, comment_id: str, source_id: str | None
    ) -> bool:
        if source_id is None:
            return False
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM handled_times AS item
                JOIN handled_times AS source
                  ON source.repo = item.repo AND source.ticket_id = item.ticket_id
                WHERE item.repo = ? AND item.ticket_id = ?
                  AND item.comment_id = ? AND source.comment_id = ?
                  AND item.handled_at <= source.handled_at
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id, source_id),
            ).fetchone()
        return row is not None

    def _drop_ci_wait_without_comment(
        self, ticket: TrackedTicket, comments: list[Comment]
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT comment_id FROM ci_waits WHERE repo = ? AND ticket_id = ?", key
            ).fetchone()
            if row is not None and row["comment_id"] not in {comment.id for comment in comments}:
                connection.execute("DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ?", key)

    def _is_handled(self, ticket: TrackedTicket, comment_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM handled_comments
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            ).fetchone()
        return row is not None

    def _mark_handled(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        outcome: str,
    ) -> None:
        with self._connect() as connection:
            inserted = (
                connection.execute(
                    """
                    INSERT OR IGNORE INTO handled_comments (
                        repo, ticket_id, comment_id, outcome
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, comment_id, outcome),
                ).rowcount
                == 1
            )
            connection.execute(
                "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            )
            self._record_handled_time(connection, ticket, comment_id, self.queue.now())
            sent = self._write_attention_outbox(connection)
        self._settle_attention(sent)
        if inserted:
            self._ingest_accepted_comment(ticket, comment_id, outcome)

    def _memory_registry(self, ticket: TrackedTicket) -> ProjectIdentityRegistry | None:
        project = self.wake_routes.get(ticket.repo.lower())
        if project is None:
            return None
        return ProjectIdentityRegistry.from_orch_projects([project])

    def _ingest_accepted_comment(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        outcome: str,
    ) -> None:
        comment = next((item for item in ticket.comments if item.id == comment_id), None)
        if comment is None:
            return
        kind, _ = _comment_kind_and_head(comment)
        if not is_accepted_memory_outcome(kind, outcome):
            return
        try:
            registry = self._memory_registry(ticket)
            if registry is None:
                return
            if self.lock_ledger.spent():
                self.lock_ledger.missed("memory_ingest")
                return
            with self._connect() as connection:
                sources = _accepted_sources(connection, ticket)
            if not sources:
                return
            store = KnowledgeStore(self.state_path, connect=self._connect)
            rebuild_ticket_memory(
                store,
                registry,
                ticket.repo,
                ticket.ticket_id,
                sources,
                trusted_logins=self.trusted_logins,
                approvals=self.approvals,
            )
        except Exception as exc:
            if is_locked(exc):
                self.lock_ledger.missed("memory_ingest")
            if self.log is not None:
                self.log(
                    f"memory ingest: {ticket.repo}#{ticket.ticket_id} "
                    f"comment {comment_id} failed: {type(exc).__name__}: {redact(str(exc))}"
                )

    def _record_handled_time(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment_id: str,
        handled_at: float,
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO handled_times VALUES (?, ?, ?, ?)",
            (ticket.repo.lower(), ticket.ticket_id, comment_id, handled_at),
        )

    def _rehandle(self, ticket: TrackedTicket, comment_id: str, outcome: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE handled_comments SET outcome = ?
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (outcome, ticket.repo.lower(), ticket.ticket_id, comment_id),
            )

    def _remember_verdicts(self, ticket: TrackedTicket, comments: Sequence[Comment]) -> None:
        rows = []
        for comment in comments:
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if (
                fields.get("kind") != "verdict"
                or _is_evidence_check_approve(fields)
                or _is_nonblocking_evidence_verdict(ticket, fields)
                or not self._trusted_reviewer(ticket, comment, fields)
            ):
                continue
            if fields.get("check") == "qa-evidence":
                registration, job = self._registering_job(ticket, comment, "verdict")
                if registration is Registration.UNREGISTERED or _evidence_job_mismatch(job, fields):
                    continue
            elif self._is_evidence_job_handoff(ticket, comment.id):
                continue
            head = fields.get("head") or ""
            rows.append(
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment.id,
                    head,
                    _round_number(fields.get("round")),
                    comment.created_at,
                    ticket.changed_lines
                    if _matching_head(head, ticket.current_head) is not None
                    else None,
                    fields.get("verdict"),
                )
            )
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO verdict_heads (
                    repo, ticket_id, comment_id, head, review_round, posted_at, changed_lines,
                    verdict
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (repo, ticket_id, comment_id) DO UPDATE
                SET posted_at = COALESCE(verdict_heads.posted_at, excluded.posted_at),
                    changed_lines = CASE
                        WHEN verdict_heads.head = excluded.head
                        THEN COALESCE(verdict_heads.changed_lines, excluded.changed_lines)
                        ELSE verdict_heads.changed_lines
                    END,
                    verdict = COALESCE(verdict_heads.verdict, excluded.verdict)
                """,
                rows,
            )

    def _remember_links(self, ticket: TrackedTicket, comments: Sequence[Comment]) -> None:
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT OR IGNORE INTO comment_links (
                    repo, ticket_id, comment_id, link
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        ticket.repo.lower(),
                        ticket.ticket_id,
                        comment.id,
                        comment.url or ticket.ticket_url,
                    )
                    for comment in comments
                ],
            )
